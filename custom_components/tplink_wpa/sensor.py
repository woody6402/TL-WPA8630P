from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import UnitOfDataRate
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send

from .const import DOMAIN
from .device import create_device
from .TL_WPA4220 import TL_WPA4220

_LOGGER = logging.getLogger(__name__)

SIGNAL_WPA4220_UPDATED = "tplink_wpa_updated_{ip}"
SCAN_INTERVAL = timedelta(minutes=2)

PLC_DEGRADED_THRESHOLD = 100  # Mbit/s


class _SessionRetryRequested(Exception):
    """Restart a poll with a fresh login session after an early failure."""


# Global lock: the WPA8631P (and likely other models) only accept one active
# session at a time. Without this, two configured devices logging in
# simultaneously invalidate each other's session, causing empty responses
# and JSONDecodeError. All polling is serialized through this lock.
_DEVICE_POLL_LOCK: asyncio.Lock | None = None

def _get_poll_lock() -> asyncio.Lock:
    global _DEVICE_POLL_LOCK
    if _DEVICE_POLL_LOCK is None:
        _DEVICE_POLL_LOCK = asyncio.Lock()
    return _DEVICE_POLL_LOCK


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities):
    """Set up sensors for TP-Link WPA powerline device."""
    options = config_entry.options or {}
    ip = options.get("ip_address") or config_entry.data["ip_address"]
    pwd = options.get("password") or config_entry.data["password"]
    username = options.get("username") or config_entry.data.get("username") or "admin"

    shared = {"status": None, "top_n": int((config_entry.options or {}).get("top_n", 12))}

    main = TPLinkStatusSensor(hass, "status", ip, pwd, config_entry, shared, username=username)

    entities = [
        main,
        WifiClientsTotalSensor(hass, "wifi_clients_total", ip, config_entry, shared),
        WifiClients24Sensor(hass, "wifi_clients_24", ip, config_entry, shared),
        WifiClients5Sensor(hass, "wifi_clients_5", ip, config_entry, shared),
        WifiClientsWithIpSensor(hass, "wifi_clients_with_ip", ip, config_entry, shared),
        PlcPeersCountSensor(hass, "plc_peers", ip, config_entry, shared),
        PlcMaxRxRateSensor(hass, "plc_max_rx", ip, config_entry, shared),
        PlcMaxTxRateSensor(hass, "plc_max_tx", ip, config_entry, shared),
        PlcMinRxRateSensor(hass, "plc_min_rx", ip, config_entry, shared),
        PlcMinTxRateSensor(hass, "plc_min_tx", ip, config_entry, shared),
        PlcDegradedBinary(
            hass,
            "plc_degraded",
            ip,
            config_entry,
            shared,
        ),
        WifiSsid24Sensor(hass, "wifi_ssid_24", ip, config_entry, shared),
        WifiSsid5Sensor(hass, "wifi_ssid_5", ip, config_entry, shared),
        WifiChannel24Sensor(hass, "wifi_channel_24", ip, config_entry, shared),
        WifiChannel5Sensor(hass, "wifi_channel_5", ip, config_entry, shared),
        Wifi24EnabledBinary(hass, "wifi_24_enabled", ip, config_entry, shared),
        Wifi5EnabledBinary(hass, "wifi_5_enabled", ip, config_entry, shared),
    ]

    async_add_entities(entities, update_before_add=True)

class TPLinkStatusSensor(SensorEntity):
    """Sensor to retrieve the full status of the device."""

    _attr_should_poll = True
    _attr_icon = "mdi:access-point"

    def __init__(self, hass, translation_key, ip, password, config_entry, shared, username="admin"):
        self._ip = ip
        self._attr_translation_key = translation_key
        self._attr_has_entity_name = True
        self._state = None
        self._attributes = {}
        self._hass = hass
        self._password = password
        self._username = username
        self._config_entry = config_entry
        self._shared = shared
        self._login_failures = 0
        self._empty_poll_failures = 0
        self._request_failures = {
            "firmware": 0,
            "wlan": 0,
            "wifi_clients": 0,
            "plc": 0,
        }
        self._last_failed_poll = None
        self._last_failed_poll_error = None
        self._last_failed_requests = []


    @property
    def state(self):
        return self._state

    @property
    def extra_state_attributes(self):
        return self._attributes

    @property
    def unique_id(self):
        return f"tplink_wpa_{self._ip}"

    @property
    def device_info(self):
        return {
            "identifiers": {("tplink_wpa", self._ip)},
            "name": "TP-Link WPA",
            "manufacturer": "TP-Link",
            "model": "WPA",
            "configuration_url": f"http://{self._ip}/",
        }

    async def async_update(self):
        _LOGGER.debug("Polling TP-Link device %s", self._ip)
        async with _get_poll_lock():
            _LOGGER.debug("Poll lock acquired for TP-Link device %s", self._ip)
            retry_requested = await self._do_update(retry_session=True)
            if retry_requested:
                _LOGGER.debug(
                    "Restarting TP-Link poll for %s with a fresh session in 1 second",
                    self._ip,
                )
                await asyncio.sleep(1)
                await self._do_update(retry_session=False)

    def _record_failed_poll(self, errors, successful_requests):
        """Track failures without treating a partial response as offline."""
        self._last_failed_poll = datetime.now().isoformat()
        self._last_failed_requests = errors
        self._last_failed_poll_error = "; ".join(
            f"{error['request']}: {error['error']}" for error in errors
        )

        if successful_requests == 0:
            self._empty_poll_failures += 1
        else:
            self._empty_poll_failures = 0

        if self._empty_poll_failures >= 2:
            self._state = "error"
            _LOGGER.error(
                "TP-Link device %s returned no data for %s consecutive polls: %s",
                self._ip,
                self._empty_poll_failures,
                self._last_failed_poll_error,
            )
            return

        _LOGGER.warning(
            "TP-Link device %s poll was incomplete; %s data request(s) "
            "succeeded: %s",
            self._ip,
            successful_requests,
            self._last_failed_poll_error,
        )

    def _record_login_failure(self, error):
        """Mark the device offline only after two failed logins."""
        self._login_failures += 1
        self._record_failed_poll(
            [
                {
                    "key": "login",
                    "request": "login",
                    "error": str(error),
                    "consecutive_failures": self._login_failures,
                    "invalidated": False,
                }
            ],
            0,
        )
        if self._login_failures >= 2:
            self._state = "error"

    def _add_diagnostics(self, attributes):
        """Add poll health details to the status sensor attributes."""
        attributes["login_consecutive_failures"] = self._login_failures
        attributes["empty_poll_consecutive_failures"] = self._empty_poll_failures
        attributes["request_failure_counts"] = dict(self._request_failures)
        attributes["invalid_data_sets"] = [
            key for key, count in self._request_failures.items() if count >= 2
        ]
        if self._last_failed_poll:
            attributes["last_failed_poll"] = self._last_failed_poll
            attributes["last_failed_poll_error"] = self._last_failed_poll_error
            attributes["last_failed_requests"] = self._last_failed_requests

    async def _do_update(self, retry_session):
        device = None
        login_succeeded = False

        rebooting = (
            self._hass.data
            .get(DOMAIN, {})
            .get("rebooting", {})
            .get(self._ip)
        )

        if rebooting:
            now = datetime.now()

            self._state = "rebooting"
            self._attributes["rebooting"] = True
            self._attributes["rebooting_since"] = (
                rebooting["since"].isoformat()
            )

            if now < rebooting["probe_after"]:
                return

        try:
            device = create_device(self._ip)

            _LOGGER.debug(
                "Logging in to the device... %s",
                self._ip,
            )

            await self._hass.async_add_executor_job(
                device.login,
                self._password,
                self._username,
            )
            login_succeeded = True
            self._login_failures = 0
            _LOGGER.debug("Login succeeded for TP-Link device %s", self._ip)

            async def _fetch_all():
                errors = []

                async def _fetch(
                    key,
                    name,
                    request,
                    expected_type,
                    allow_empty=True,
                    retry_once=False,
                ):
                    attempts = 2 if retry_once else 1
                    for attempt in range(1, attempts + 1):
                        if attempt == 1:
                            _LOGGER.debug(
                                "Fetching %s from TP-Link device %s",
                                name,
                                self._ip,
                            )
                        else:
                            _LOGGER.debug(
                                "Retrying %s from TP-Link device %s (attempt %s/%s)",
                                name,
                                self._ip,
                                attempt,
                                attempts,
                            )
                        try:
                            result = await self._hass.async_add_executor_job(request)
                            if not isinstance(result, expected_type) or (
                                not allow_empty and not result
                            ):
                                expected = expected_type.__name__
                                raise TL_WPA4220.TpError(
                                    f"Invalid {name} response: expected "
                                    f"{'non-empty ' if not allow_empty else ''}"
                                    f"{expected}, got {type(result).__name__}",
                                    "invalid-response",
                                )
                            if attempt > 1:
                                _LOGGER.debug(
                                    "%s retry succeeded on TP-Link device %s",
                                    name,
                                    self._ip,
                                )
                            return result
                        except Exception as err:
                            if attempt < attempts:
                                _LOGGER.debug(
                                    "%s request failed on TP-Link device %s; "
                                    "retrying immediately: %s",
                                    name,
                                    self._ip,
                                    err,
                                )
                                continue

                            errors.append(
                                {"key": key, "request": name, "error": str(err)}
                            )
                            _LOGGER.debug(
                                "%s request failed on TP-Link device %s; "
                                "continuing with the remaining requests: %s",
                                name,
                                self._ip,
                                err,
                            )
                            return None

                f = await _fetch(
                    "firmware",
                    "firmware info",
                    device.get_firmware_info,
                    dict,
                    allow_empty=False,
                )
                # A failed firmware request has consistently indicated that
                # this device session will reject the remaining endpoints.
                # Start a fresh session instead of making three futile calls.
                if f is None:
                    return f, None, None, None, errors, True

                w = await _fetch(
                    "wlan",
                    "WLAN status",
                    device.get_wlan_status,
                    dict,
                    allow_empty=False,
                )
                wc = await _fetch(
                    "wifi_clients",
                    "Wi-Fi clients",
                    device.get_wifi_clients,
                    list,
                )
                # Keep PLC last. Some firmware rejects the first PLC request in
                # an otherwise valid session, so retry it once immediately.
                p = await _fetch(
                    "plc",
                    "PLC status",
                    device.get_plc_device_status,
                    list,
                    retry_once=True,
                )
                return f, p, w, wc, errors, False

            (
                fw_data,
                plc_list,
                wls_data,
                wic_list,
                fetch_errors,
                firmware_failed,
            ) = (
                await asyncio.wait_for(
                    _fetch_all(),
                    timeout=60,
                )
            )

            if firmware_failed:
                firmware_error = next(
                    error["error"]
                    for error in fetch_errors
                    if error["key"] == "firmware"
                )
                raise _SessionRetryRequested(firmware_error)

            now_str = datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S"
            )

            if isinstance(wls_data, dict):
                wls_data["wireless_2g_pwd"] = (
                    f"hidden ({now_str})"
                )
                wls_data["wireless_5g_pwd"] = (
                    f"hidden ({now_str})"
                )

        except _SessionRetryRequested as e:

            if retry_session:
                _LOGGER.debug(
                    "Firmware request failed for TP-Link device %s; "
                    "requesting a fresh poll session: %s",
                    self._ip,
                    e,
                )
                return True

            self._record_failed_poll(
                [
                    {
                        "key": "poll",
                        "request": "poll",
                        "error": f"Firmware request failed after session retry: {e}",
                        "consecutive_failures": 0,
                        "invalidated": False,
                    }
                ],
                0,
            )
            self._attributes["last_error"] = str(e)
            self._add_diagnostics(self._attributes)
            if self._state == "error":
                self._attributes["error"] = str(e)

        except TL_WPA4220.TpError as e:

            if rebooting:
                _LOGGER.debug(
                    "Device %s still rebooting: %s",
                    self._ip,
                    e,
                )
                return

            if retry_session:
                _LOGGER.debug(
                    "Login failed for TP-Link device %s; "
                    "requesting a fresh poll session: %s",
                    self._ip,
                    e,
                )
                return True

            self._record_login_failure(e)
            self._attributes["last_error"] = str(e)
            self._add_diagnostics(self._attributes)
            if self._state == "error":
                self._attributes["error"] = str(e)

        except Exception as e:

            if rebooting:
                _LOGGER.debug(
                    "Device %s still rebooting: %s",
                    self._ip,
                    e,
                )
                return

            if not login_succeeded and retry_session:
                _LOGGER.debug(
                    "Login failed for TP-Link device %s; "
                    "requesting a fresh poll session: %s",
                    self._ip,
                    e,
                )
                return True

            if not login_succeeded:
                self._record_login_failure(e)
            else:
                self._record_failed_poll(
                    [
                        {
                            "key": "poll",
                            "request": "poll",
                            "error": str(e),
                            "consecutive_failures": 0,
                            "invalidated": False,
                        }
                    ],
                    0,
                )
            self._attributes["last_error"] = str(e)
            self._add_diagnostics(self._attributes)
            if self._state == "error":
                self._attributes["error"] = str(e)

        else:

            if rebooting:
                self._hass.data.get(
                    DOMAIN,
                    {},
                ).get(
                    "rebooting",
                    {},
                ).pop(
                    self._ip,
                    None,
                )

            previous_status = self._shared.get("status") or {}
            results = {
                "firmware": ("FirmwareInfo", fw_data),
                "wlan": ("WlanStatus", wls_data),
                "wifi_clients": ("WifiClients", wic_list),
                "plc": ("PlcDeviceStatus", plc_list),
            }
            errors_by_key = {error["key"]: error for error in fetch_errors}
            status = {}
            failed_requests = []
            successful_requests = 0

            for key, (status_key, value) in results.items():
                if key not in errors_by_key:
                    self._request_failures[key] = 0
                    status[status_key] = value
                    successful_requests += 1
                    continue

                self._request_failures[key] += 1
                error = errors_by_key[key]
                error["consecutive_failures"] = self._request_failures[key]
                error["invalidated"] = self._request_failures[key] >= 2
                failed_requests.append(error)
                status[status_key] = (
                    None
                    if error["invalidated"]
                    else previous_status.get(status_key)
                )

            self._attributes = status
            self._attributes["rebooting"] = False
            if fetch_errors:
                self._record_failed_poll(failed_requests, successful_requests)
                self._attributes["last_error"] = self._last_failed_poll_error
                self._attributes["failed_requests"] = failed_requests
                if previous_status.get("last_success"):
                    self._attributes["last_success"] = previous_status[
                        "last_success"
                    ]

                # A device is reachable when login succeeded and at least one
                # endpoint answered.  A transient failure of another endpoint
                # must not make the overall status sensor report ``error``.
                if successful_requests:
                    self._state = "connected"
            else:
                self._empty_poll_failures = 0
                self._state = "connected"
                self._attributes["last_success"] = datetime.now().isoformat()
            self._add_diagnostics(self._attributes)
            if self._state == "error":
                self._attributes["error"] = self._last_failed_poll_error

            # Use cached values for the registry update when one endpoint
            # failed, so a partial poll cannot erase known device metadata.
            fw_data = status["FirmwareInfo"]
            wls_data = status["WlanStatus"]

            self._shared["status"] = status

            async_dispatcher_send(
                self._hass,
                SIGNAL_WPA4220_UPDATED.format(
                    ip=self._ip
                ),
            )

            try:

                def _norm(mac):
                    if not mac:
                        return None
                    return (
                        mac.strip()
                        .lower()
                        .replace("-", ":")
                    )

                mac_24 = _norm(
                    (wls_data or {}).get(
                        "wireless_2g_macaddr"
                    )
                )

                mac_5 = _norm(
                    (wls_data or {}).get(
                        "wireless_5g_macaddr"
                    )
                )

                conn_set = {
                    ("mac", m)
                    for m in (mac_24, mac_5)
                    if m
                }

                device_registry = dr.async_get(
                    self._hass
                )

                dev = (
                    device_registry.async_get_or_create(
                        config_entry_id=self._config_entry.entry_id,
                        identifiers={
                            ("tplink_wpa", self._ip)
                        },
                        manufacturer="TP-Link",
                        name="TP-Link WPA",
                        connections=(
                            conn_set
                            if conn_set
                            else None
                        ),
                    )
                )

                device_registry.async_update_device(
                    device_id=dev.id,
                    model=(
                        (fw_data or {}).get("model")
                        or "WPA"
                    ),
                    sw_version=(
                        fw_data or {}
                    ).get(
                        "firmware_version"
                    ),
                    hw_version=(
                        fw_data or {}
                    ).get(
                        "hardware_version"
                    ),
                )

            except Exception as reg_err:
                _LOGGER.debug(
                    "Device registry update skipped/failed: %s",
                    reg_err,
                )

        finally:
            try:
                if device and device.logged_in():
                    _LOGGER.debug("Logging out from TP-Link device %s", self._ip)
                    await self._hass.async_add_executor_job(
                        device.logout
                    )
            except TL_WPA4220.TpError as logout_error:
                if logout_error.error_code == "decode-error":
                    _LOGGER.debug(
                        "TP-Link device %s returned no valid response to logout; "
                        "local session was cleared",
                        self._ip,
                    )
                else:
                    _LOGGER.warning(
                        "Logout error for TP-Link device %s: %s",
                        self._ip,
                        logout_error,
                    )
            except Exception as logout_error:
                _LOGGER.warning(
                    "Logout error for TP-Link device %s: %s",
                    self._ip,
                    logout_error,
                )





class _DerivedBinaryBase(BinarySensorEntity):
    _attr_should_poll = False

    def __init__(self, hass, name, ip, config_entry, shared):
        self._hass = hass
        self._attr_translation_key = name
        self._attr_has_entity_name = True
        self._ip = ip
        self._config_entry = config_entry
        self._shared = shared
        self._is_on = None
        self._unsub = None


    @property
    def unique_id(self):
        return f"{self._config_entry.entry_id}_{self._ip}_{self.__class__.__name__.lower()}"

    @property
    def device_info(self):
        return {
            "identifiers": {("tplink_wpa", self._ip)},
            "name": "TP-Link WPA",
            "manufacturer": "TP-Link",
            "model": "WPA",
        }

    @property
    def is_on(self):
        return self._is_on

    @callback
    def _handle_push(self) -> None:
        self.schedule_update_ha_state(True)

    async def async_added_to_hass(self) -> None:
        self._unsub = async_dispatcher_connect(
            self.hass,
            SIGNAL_WPA4220_UPDATED.format(ip=self._ip),
            self._handle_push,
        )
        self.async_on_remove(self._unsub)
        self.async_schedule_update_ha_state(True)

    async def async_update(self):
        status = self._shared.get("status") or {}
        self._compute_on(status)

    def _compute_on(self, status: dict):
        raise NotImplementedError


class _DerivedBase(SensorEntity):
    _attr_should_poll = False

    def __init__(self, hass, name, ip, config_entry, shared):
        self._hass = hass
        self._attr_translation_key = name
        self._attr_has_entity_name = True
        self._ip = ip
        self._config_entry = config_entry
        self._shared = shared
        self._state = None
        self._unsub = None
        self._attrs = {}


    @property
    def unique_id(self):
        return f"{self._config_entry.entry_id}_{self._ip}_{self.__class__.__name__.lower()}"

    @property
    def device_info(self):
        return {
            "identifiers": {("tplink_wpa", self._ip)},
            "name": "TP-Link WPA",
            "manufacturer": "TP-Link",
            "model": "WPA",
        }

    @property
    def extra_state_attributes(self):
        return self._attrs

    @property
    def native_value(self):
        return self._state

    @callback
    def _handle_push(self) -> None:
        self.schedule_update_ha_state(True)

    async def async_update(self):
        status = self._shared.get("status") or {}
        self._compute_state(status)

    async def async_added_to_hass(self) -> None:
        self._unsub = async_dispatcher_connect(
            self.hass,
            SIGNAL_WPA4220_UPDATED.format(ip=self._ip),
            self._handle_push,
        )
        self.async_on_remove(self._unsub)
        self.async_schedule_update_ha_state(True)

    # ---- Helpers ----
    @staticmethod
    def _as_list(maybe):
        if isinstance(maybe, list):
            return maybe
        if isinstance(maybe, dict):
            return [maybe]
        return []

    @staticmethod
    def _unique_sorted(seq):
        return sorted({x for x in seq if x})

    @staticmethod
    def _norm_mac(mac: str | None) -> str | None:
        if not mac:
            return None
        return mac.strip().lower().replace("-", ":")

    @staticmethod
    def _to_int(v):
        if isinstance(v, (int, float)):
            return int(v)
        try:
            return int(str(v).strip())
        except Exception:
            return 0

    @staticmethod
    def _band_str(c) -> str:
        return str((c or {}).get("type", "")).strip().lower()

    def _is_band(self, client: dict, band: str | None) -> bool:
        t = self._band_str(client)
        if band is None:
            return True
        if band == "2.4":
            return "2.4" in t
        if band == "5":
            return ("5" in t) and ("ghz" in t or " 5g" in t or t.endswith("5g"))
        return False

    def _clients_for(self, status: dict, band: str | None):
        clients = status.get("WifiClients")
        clients = clients if isinstance(clients, list) else []
        return [c for c in clients if isinstance(c, dict) and self._is_band(c, band)]

    def _take_top_n(self, items, n: int):
        if not isinstance(items, list) or not isinstance(n, int) or n <= 0:
            return []
        return items[:n]

    def _drop_key_from_dicts(self, items, key: str):
        if not isinstance(items, list):
            return []
        out = []
        for d in items:
            if isinstance(d, dict):
                out.append({k: v for k, v in d.items() if k != key})
        return out

    def _enrich_clients(self, clients: list[dict], top_n: int = 12):
        names, macs, enriched = [], [], []
        for c in clients:
            mac = self._norm_mac(c.get("mac"))
            name = (c.get("devName") or c.get("name") or mac)
            rx = self._to_int(c.get("rxpkts"))
            tx = self._to_int(c.get("txpkts"))
            enriched.append(
                {
                    "name": name,
                    "mac": mac,
                    "ip": c.get("ip"),
                    "band": c.get("type"),
                    "pkts": f"({rx/1000:.1f}k, {tx/1000:.1f}k)",
                    "total_pkts": rx + tx,
                }
            )
            if mac:
                if isinstance(name, str) and name.strip():
                    names.append(name.strip())
                macs.append(mac)

        names_sorted = sorted(set(names))
        macs_sorted_unique = self._unique_sorted(macs)

        top_all = sorted(enriched, key=lambda x: x["total_pkts"], reverse=True)
        top_n_list = self._take_top_n(top_all, top_n)
        top_sorted = self._drop_key_from_dicts(top_n_list, "total_pkts")

        return names_sorted, macs_sorted_unique, top_sorted

    def _count_set_attr(self, attr_key: str, values_iterable):
        vals = self._unique_sorted(values_iterable)
        self._attrs[attr_key] = vals
        self._state = len(vals)

    def _compute_state(self, status: dict):
        raise NotImplementedError


class WifiClientsTotalSensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:account-multiple"

    def _compute_state(self, status):
        if status.get("WifiClients") is None:
            self._state = None
            self._attrs.clear()
            return

        clients = self._clients_for(status, None)
        self._state = len(clients)

        n = int(self._shared.get("top_n", 12))
        names, macs, topN = self._enrich_clients(clients, top_n=n)
        self._attrs.update(
            {
                "wifi_client_names": names,
                f"wifi_top{n}_by_packets": topN,
            }
        )


class WifiClients24Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi"

    def _compute_state(self, status):
        if status.get("WifiClients") is None:
            self._state = None
            self._attrs.clear()
            return

        clients = self._clients_for(status, "2.4")
        self._state = len(clients)

        n = int(self._shared.get("top_n", 12))
        names, macs, topN = self._enrich_clients(clients, top_n=n)
        self._attrs.update(
            {
                "wifi_24_client_names": names,
                f"wifi_24_top{n}_by_packets": self._drop_key_from_dicts(topN, "band"),
            }
        )


class WifiClients5Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi"

    def _compute_state(self, status):
        if status.get("WifiClients") is None:
            self._state = None
            self._attrs.clear()
            return

        clients = self._clients_for(status, "5")
        self._state = len(clients)

        n = int(self._shared.get("top_n", 12))
        names, macs, topN = self._enrich_clients(clients, top_n=n)
        self._attrs.update(
            {
                "wifi_5_client_names": names,
                f"wifi_5_top{n}_by_packets": self._drop_key_from_dicts(topN, "band"),
            }
        )


class WifiClientsWithIpSensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:lan-connect"

    def _compute_state(self, status):
        clients = status.get("WifiClients")
        if clients is None:
            self._state = None
            return

        clients = clients if isinstance(clients, list) else []

        def has_ip(c):
            ip = (c or {}).get("ip")
            return isinstance(ip, str) and ip.lower() != "unknown" and len(ip) > 0

        self._state = sum(1 for c in clients if isinstance(c, dict) and has_ip(c))


class PlcPeersCountSensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:power-plug"

    def _compute_state(self, status):
        plc = status.get("PlcDeviceStatus")
        if plc is None:
            self._state = None
            self._attrs.pop("plc_peers_macs", None)
            return

        plc_items = self._as_list(plc)
        macs = (self._norm_mac((d or {}).get("device_mac")) for d in plc_items)
        self._count_set_attr("plc_peers_macs", macs)


class PlcMaxRxRateSensor(_DerivedBase):
    @property
    def native_unit_of_measurement(self):
        return UnitOfDataRate.MEGABITS_PER_SECOND

    @property
    def icon(self):
        return "mdi:power-plug"

    def _compute_state(self, status):
        plc = status.get("PlcDeviceStatus")
        plc = [plc] if isinstance(plc, dict) else (plc if isinstance(plc, list) else [])
        rx_vals = []
        for d in plc:
            v = (d or {}).get("rx_rate")
            if isinstance(v, (int, float)):
                rx_vals.append(int(v))
            elif isinstance(v, str):
                m = re.search(r"\d+", v)
                if m:
                    rx_vals.append(int(m.group(0)))
        self._state = max(rx_vals) if rx_vals else None


class PlcMaxTxRateSensor(_DerivedBase):
    @property
    def native_unit_of_measurement(self):
        return UnitOfDataRate.MEGABITS_PER_SECOND

    @property
    def icon(self):
        return "mdi:power-plug"

    def _compute_state(self, status):
        plc = status.get("PlcDeviceStatus")
        plc = [plc] if isinstance(plc, dict) else (plc if isinstance(plc, list) else [])
        tx_vals = []
        for d in plc:
            v = (d or {}).get("tx_rate")
            if isinstance(v, (int, float)):
                tx_vals.append(int(v))
            elif isinstance(v, str):
                m = re.search(r"\d+", v)
                if m:
                    tx_vals.append(int(m.group(0)))
        self._state = max(tx_vals) if tx_vals else None


class PlcMinRxRateSensor(_DerivedBase):
    @property
    def native_unit_of_measurement(self):
        return UnitOfDataRate.MEGABITS_PER_SECOND

    @property
    def icon(self):
        return "mdi:power-plug"

    def _compute_state(self, status):
        plc = status.get("PlcDeviceStatus")
        plc = [plc] if isinstance(plc, dict) else (plc if isinstance(plc, list) else [])
        vals = []
        for d in plc:
            v = (d or {}).get("rx_rate")
            if isinstance(v, (int, float)):
                vals.append(int(v))
            elif isinstance(v, str):
                m = re.search(r"\d+", v)
                if m:
                    vals.append(int(m.group(0)))
        self._state = min(vals) if vals else None


class PlcMinTxRateSensor(_DerivedBase):
    @property
    def native_unit_of_measurement(self):
        return UnitOfDataRate.MEGABITS_PER_SECOND

    @property
    def icon(self):
        return "mdi:power-plug"

    def _compute_state(self, status):
        plc = status.get("PlcDeviceStatus")
        plc = [plc] if isinstance(plc, dict) else (plc if isinstance(plc, list) else [])
        vals = []
        for d in plc:
            v = (d or {}).get("tx_rate")
            if isinstance(v, (int, float)):
                vals.append(int(v))
            elif isinstance(v, str):
                m = re.search(r"\d+", v)
                if m:
                    vals.append(int(m.group(0)))
        self._state = min(vals) if vals else None


class PlcDegradedBinary(_DerivedBinaryBase):
    @property
    def device_class(self):
        return BinarySensorDeviceClass.PROBLEM

    def _compute_on(self, status):
        plc = status.get("PlcDeviceStatus")
        if plc is None:
            self._is_on = None
            return

        plc = [plc] if isinstance(plc, dict) else (plc if isinstance(plc, list) else [])
        worst = None
        for d in plc:
            for key in ("rx_rate", "tx_rate"):
                v = (d or {}).get(key)
                if isinstance(v, (int, float)):
                    val = int(v)
                elif isinstance(v, str):
                    m = re.search(r"\d+", v)
                    val = int(m.group(0)) if m else None
                else:
                    val = None
                if val is not None:
                    worst = val if worst is None else min(worst, val)
        self._is_on = worst is not None and worst < PLC_DEGRADED_THRESHOLD


class WifiSsid24Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi"

    def _compute_state(self, status):
        wls = status.get("WlanStatus") or {}
        self._state = wls.get("wireless_2g_ssid")


class WifiSsid5Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi"

    def _compute_state(self, status):
        wls = status.get("WlanStatus") or {}
        self._state = wls.get("wireless_5g_ssid")


class WifiChannel24Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi-settings"

    def _compute_state(self, status):
        wls = status.get("WlanStatus") or {}
        self._state = wls.get("wireless_2g_channel")


class WifiChannel5Sensor(_DerivedBase):
    @property
    def icon(self):
        return "mdi:wifi-settings"

    def _compute_state(self, status):
        wls = status.get("WlanStatus") or {}
        self._state = wls.get("wireless_5g_channel")


class Wifi24EnabledBinary(_DerivedBinaryBase):
    @property
    def device_class(self):
        return BinarySensorDeviceClass.CONNECTIVITY

    def _compute_on(self, status):
        wls = status.get("WlanStatus")
        if wls is None:
            self._is_on = None
            return

        self._is_on = str(wls.get("wireless_2g_enable", "")).lower() == "on"


class Wifi5EnabledBinary(_DerivedBinaryBase):
    @property
    def device_class(self):
        return BinarySensorDeviceClass.CONNECTIVITY

    def _compute_on(self, status):
        wls = status.get("WlanStatus")
        if wls is None:
            self._is_on = None
            return

        self._is_on = str(wls.get("wireless_5g_enable", "")).lower() == "on"

