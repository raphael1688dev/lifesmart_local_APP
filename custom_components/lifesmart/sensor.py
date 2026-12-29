"""Platform for LifeSmart sensor integration."""
import logging
from typing import Any, Dict, List, Optional, override
import asyncio
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfTemperature,
)
from .const import CMD_GET, HUB_MODEL_NAMES
from .coordinator import LifeSmartCoordinator, LifeSmartHubCoordinator
from .availability import HubAvailability
from .device_info import hub_key_slug
from .entity import LifeSmartDeviceEntity, LifeSmartHubEntity
from . import generate_entity_id
from .models import LifeSmartConfigEntry
_LOGGER = logging.getLogger(__name__)

# Read-only platform fed by push and the shared coordinator: nothing to limit
# (HA quality scale `parallel-updates`).
PARALLEL_UPDATES = 0

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LifeSmartConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    _LOGGER.debug("Setting up LifeSmart sensors")

    runtime = config_entry.runtime_data
    api = runtime.api
    coordinator = runtime.coordinator
    # D22: hub device registry ID — sub-devices hang off it via via_device_id.
    hub_device_id = runtime.hub_device_id
    availability = runtime.availability
    # R41: the device list is the one setup read. Platforms used to read it
    # again when it was empty (a hub with nothing paired); a failed read then
    # cost the hub sensors, or failed the whole switch / cover / remote
    # platform, and a successful one only sent five more requests.
    devices = runtime.devices

    sensors: List[SensorEntity] = []
    if isinstance(devices, list):
        for device in devices:
            try:
                if device.get("devtype") == "SL_NATURE":
                    if "data" in device and "T" in device["data"]:
                        _LOGGER.debug("Found temperature sensor in %s", device.get('name'))
                        sensors.append(
                            LifeSmartTemperatureSensor(
                                api=api,
                                device=device,
                                idx="T",
                                coordinator=coordinator,
                                hub_device_id=hub_device_id,
                                availability=availability,
                            )
                        )
                elif device.get("devtype") == "SL_P" and "data" in device and "P8" in device["data"]:
                    _LOGGER.debug("Found battery sensor in %s", device.get('name'))
                    sensors.append(
                        LifeSmartBatterySensor(
                            api=api,
                            device=device,
                            idx="P8",
                            coordinator=coordinator,
                            hub_device_id=hub_device_id,
                            availability=availability,
                        )
                    )
                elif (
                    isinstance(device.get("devtype"), str)
                    and device["devtype"].startswith(("SL_SW_ND", "SL_MC_ND", "SL_SC_BB"))
                    and "data" in device
                    and "V" in device["data"]
                ):
                    # §6.3.2 Stellar/Starry/Polar Switch (SL_SW_ND*)
                    # §6.3.5 Stellar/Starry/Polar Multi-control Accessory (SL_MC_ND*)
                    # §6.3.6 / §6.3.7 CUBE Clicker (SL_SC_BB / SL_SC_BB_V2, R25)
                    # V idx = battery level, range 0-100 %, read-only
                    _LOGGER.debug("Found switch battery sensor in %s", device.get('name'))
                    sensors.append(
                        LifeSmartBatterySensor(
                            api=api,
                            device=device,
                            idx="V",
                            coordinator=coordinator,
                            hub_device_id=hub_device_id,
                            availability=availability,
                        )
                    )

                # Universal: signal strength (LI §6.1 common attribute `lDbm`).
                # Independent `if` — coexists with the elif chain above so a
                # device can have e.g. both a Temperature sensor and a Signal sensor.
                if "lDbm" in device:
                    _LOGGER.debug("Found signal sensor in %s", device.get('name'))
                    sensors.append(
                        LifeSmartSignalSensor(
                            api=api,
                            device=device,
                            coordinator=coordinator,
                            hub_device_id=hub_device_id,
                            availability=availability,
                        )
                    )
            except KeyError as e:
                _LOGGER.error("Missing required device data: %s", e)
                continue
            except ValueError as e:
                _LOGGER.error("Invalid device data format: %s", e)
                continue

    # Phase 1 / R9: hub-level diagnostic sensors driven by cfg:getver; D4
    # (R25) the hub coordinator re-reads it daily, plus cfg:timezone.
    hub_coordinator = runtime.hub_coordinator
    hub_info = runtime.hub_info
    hub_key = runtime.hub_key
    for field in ("ver", "osver", "mgatype", "timezone"):
        sensors.append(LifeSmartHubInfoSensor(
            hub_info=hub_info, hub_key=hub_key, field=field,
            config_entry_title=config_entry.title or "LifeSmart Hub",
            hub_coordinator=hub_coordinator, availability=availability,
        ))

    _LOGGER.debug("Adding %s sensors", len(sensors))
    async_add_entities(sensors)

class LifeSmartBaseSensor(LifeSmartDeviceEntity, SensorEntity):
    """Base for sub-device sensors.

    Values arrive by push (NOTIFY) and, as a fallback, from the shared
    LifeSmartCoordinator's `eps` snapshot (D15: one request per cycle instead
    of one per entity). Lifecycle and availability are in entity.py (R32).
    """

    def __init__(
        self,
        api: Any,
        device: Dict[str, Any],
        idx: Optional[str] = None,
        coordinator: Optional[LifeSmartCoordinator] = None,
        hub_device_id: Optional[str] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        try:
            super().__init__(
                api, device, idx,
                hub_device_id=hub_device_id, coordinator=coordinator,
                availability=availability, default_name="LifeSmart Sensor",
            )
        except KeyError as e:
            _LOGGER.error("Missing required device info field: %s", e)
            raise

    @override
    async def _async_initial_refresh(self) -> None:
        """One read when added, rather than waiting for the coordinator."""
        await self._async_update()

    async def _async_update(self, *_: Any) -> None:
        """Abstract method to be implemented by child classes."""
        raise NotImplementedError

    @callback
    @override
    def _handle_state_value(self, val: Any) -> None:
        if not isinstance(val, (int, float)):
            return
        self._attr_native_value = val
        self._async_write_if_added()

class LifeSmartTemperatureSensor(LifeSmartBaseSensor):
    _attr_name: str
    _attr_unique_id: str
    _attr_native_value: Optional[float]
    _attr_native_unit_of_measurement: str

    def __init__(
        self,
        api: Any,
        device: Dict[str, Any],
        idx: str,
        coordinator: Optional[LifeSmartCoordinator] = None,
        hub_device_id: Optional[str] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        super().__init__(
            api, device, idx, coordinator=coordinator,
            hub_device_id=hub_device_id, availability=availability,
        )
        try:
            # HA 2026.5 naming: _attr_name = function only;
            # device name is provided by DeviceInfo (base class).
            self._attr_name = "Temperature"
            # Include agt (R10) — `me` collides across hubs on system devices.
            self._attr_unique_id = f"temp_{device.get('agt', '')}_{device['me']}"
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_state_class = SensorStateClass.MEASUREMENT

            # R41: a value that is not a number leaves the sensor unknown;
            # float() used to raise here and the sensor was not created.
            raw_v = device.get("data", {}).get(idx, {}).get("v")
            self._attr_native_value = (
                float(raw_v) / 10.0
                if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool)
                else None
            )

            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
            device_type = device.get('devtype')
            hub_id = device.get('agt', '')
            device_id = device['me']
            self.entity_id = f"sensor.{generate_entity_id(device_type, hub_id, device_id, idx)}"

        except KeyError as e:
            _LOGGER.error("Missing required temperature sensor field: %s", e)
            raise

    @callback
    @override
    def _handle_state_value(self, val: Any) -> None:
        if not isinstance(val, (int, float)):
            return
        self._attr_native_value = float(val) / 10.0
        self._async_write_if_added()

    @override
    def _update_from_device(self, device: Dict[str, Any]) -> bool:
        """D15: the value from the coordinator's `eps` snapshot."""
        raw = device.get("data", {}).get(self._idx, {}).get("v")
        if not isinstance(raw, (int, float)):
            return False
        self._attr_native_value = float(raw) / 10.0
        return True

    @override
    async def _async_update(self, *_: Any) -> None:
        """One-shot init fetch. Periodic refresh now handled by coordinator."""
        args: Dict[str, Any] = {
            "me": self._device["me"],
            "idx": self._idx
        }
        try:
            response: Dict[str, Any] = await self._api.send_command("ep", args, CMD_GET)
            if response.get("code") == 0 and "msg" in response:
                temp_value = response["msg"]["data"][self._idx]["v"]
                self._attr_native_value = float(temp_value) / 10.0
                self.async_write_ha_state()
        except (asyncio.TimeoutError, OSError, KeyError, ValueError, TypeError) as e:
            # R41: debug, not error. The value from discovery stays and the
            # 15-minute poll refreshes it; there is nothing for the user to do.
            _LOGGER.debug(
                "Could not read %s at start (%s: %s); keeping the value from discovery",
                self.entity_id, type(e).__name__, e,
            )


class LifeSmartBatterySensor(LifeSmartBaseSensor):
    _attr_name: str
    _attr_unique_id: str
    _attr_native_value: Optional[int]
    _attr_native_unit_of_measurement: str

    def __init__(
        self,
        api: Any,
        device: Dict[str, Any],
        idx: str,
        coordinator: Optional[LifeSmartCoordinator] = None,
        hub_device_id: Optional[str] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        super().__init__(
            api, device, idx, coordinator=coordinator,
            hub_device_id=hub_device_id, availability=availability,
        )
        try:
            # HA 2026.5 naming: _attr_name = function only;
            # device name is provided by DeviceInfo (base class).
            self._attr_name = "Battery"
            # Include agt (R10) — `me` collides across hubs on system devices.
            self._attr_unique_id = f"battery_{device.get('agt', '')}_{device['me']}"
            self._attr_device_class = SensorDeviceClass.BATTERY
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = PERCENTAGE
            # R41: only a number; anything else was stored as the state of a
            # numeric sensor, which Home Assistant refuses.
            raw = device.get("data", {}).get(idx, {}).get("v")
            self._attr_native_value = (
                int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
            )
            device_type = device.get('devtype')
            hub_id = device.get('agt', '')
            device_id = device['me']
            self.entity_id = f"sensor.{generate_entity_id(device_type, hub_id, device_id, idx)}"
        except KeyError as e:
            _LOGGER.error("Missing required battery sensor field: %s", e)
            raise

    @override
    def _update_from_device(self, device: Dict[str, Any]) -> bool:
        """D15: the value from the coordinator's `eps` snapshot."""
        raw = device.get("data", {}).get(self._idx, {}).get("v")
        if not isinstance(raw, (int, float)):
            return False
        self._attr_native_value = int(raw)
        return True

    @override
    async def _async_update(self, *_: Any) -> None:
        """One-shot init fetch. Periodic refresh now handled by coordinator."""
        args: Dict[str, Any] = {
            "me": self._device["me"],
            "idx": self._idx
        }
        try:
            response: Dict[str, Any] = await self._api.send_command("ep", args, CMD_GET)
            if response.get("code") == 0 and "msg" in response:
                battery_level = response["msg"]["data"][self._idx]["v"]
                self._attr_native_value = int(battery_level)
                self.async_write_ha_state()
        except (asyncio.TimeoutError, OSError, KeyError, ValueError, TypeError) as e:
            # R41: debug, not error. The value from discovery stays and the
            # 15-minute poll refreshes it; there is nothing for the user to do.
            _LOGGER.debug(
                "Could not read %s at start (%s: %s); keeping the value from discovery",
                self.entity_id, type(e).__name__, e,
            )

    @callback
    @override
    def _handle_state_value(self, val: Any) -> None:
        if not isinstance(val, (int, float)):
            return
        self._attr_native_value = int(val)
        self._async_write_if_added()


class LifeSmartSignalSensor(LifeSmartBaseSensor):
    """RF signal strength of the sub-device (LI §6.1 common attribute `lDbm`).

    lDbm is reported at the device level (not under `data[idx]`), already in dBm,
    available for both battery-powered and mains-powered devices. No state listener
    is registered (idx=None): the value is read once when the entity is added and
    then taken from the coordinator's 15 min `eps` snapshot.

    R36 (quality scale `entity-disabled-by-default`): disabled by default. It
    changes every 15 minutes on every device and few people look at it; who
    wants it enables it on the device page. Home Assistant applies this only
    when the entity is first registered, so sensors that already exist stay
    enabled.
    """

    _attr_entity_registry_enabled_default = False

    _attr_name: str
    _attr_unique_id: str
    _attr_native_value: Optional[int]
    _attr_native_unit_of_measurement: str

    def __init__(
        self,
        api: Any,
        device: Dict[str, Any],
        coordinator: Optional[LifeSmartCoordinator] = None,
        hub_device_id: Optional[str] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        super().__init__(
            api, device, idx=None, coordinator=coordinator,
            hub_device_id=hub_device_id, availability=availability,
        )
        try:
            # HA 2026.5 naming: function only; device name from DeviceInfo.
            self._attr_name = "Signal strength"
            # Include agt (R10) — `me` collides across hubs on system devices.
            self._attr_unique_id = f"signal_{device.get('agt', '')}_{device['me']}"
            self._attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            raw = device.get("lDbm")
            self._attr_native_value = int(raw) if isinstance(raw, (int, float)) else None
            device_type = device.get('devtype')
            hub_id = device.get('agt', '')
            device_id = device['me']
            # Virtual idx "signal" only feeds entity_id slug, not state listener.
            self.entity_id = (
                f"sensor.{generate_entity_id(device_type, hub_id, device_id, 'signal')}"
            )
        except KeyError as e:
            _LOGGER.error("Missing required signal sensor field: %s", e)
            raise

    @override
    def _update_from_device(self, device: Dict[str, Any]) -> bool:
        """D15: `lDbm` from the coordinator's `eps` snapshot."""
        raw = device.get("lDbm")
        if not isinstance(raw, (int, float)):
            return False
        self._attr_native_value = int(raw)
        return True

    @override
    async def _async_update(self, *_: Any) -> None:
        """One-shot init fetch. Periodic refresh now handled by coordinator."""
        args: Dict[str, Any] = {"me": self._device["me"]}
        try:
            response: Dict[str, Any] = await self._api.send_command("ep", args, CMD_GET)
            if response.get("code") == 0 and isinstance(response.get("msg"), dict):
                raw = response["msg"].get("lDbm")
                if isinstance(raw, (int, float)):
                    self._attr_native_value = int(raw)
                    self.async_write_ha_state()
        except (asyncio.TimeoutError, OSError, KeyError, ValueError, TypeError) as e:
            # R41: debug, not error. The value from discovery stays and the
            # 15-minute poll refreshes it; there is nothing for the user to do.
            _LOGGER.debug(
                "Could not read %s at start (%s: %s); keeping the value from discovery",
                self.entity_id, type(e).__name__, e,
            )


class LifeSmartHubInfoSensor(LifeSmartHubEntity, SensorEntity):
    """Hub-level sensor driven by cfg:getver / cfg:timezone (LI §3.3.10).

    Four instances per integration entry — ver / osver / mgatype / timezone.
    Mounted on the synthetic hub device so they group with the reboot
    button. No API calls of their own: D4 (R25) the hub coordinator re-reads
    the values daily and these follow it.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    # Field-specific labels and unique_id slugs.
    _FIELD_META = {
        "ver":      ("Firmware version", "firmware"),
        "osver":    ("OS version",       "os"),
        "mgatype":  ("Model",            "model"),
        "timezone": ("Time zone",        "timezone"),
    }

    def __init__(
        self,
        hub_info: Dict[str, Any],
        hub_key: str,
        field: str,
        config_entry_title: str,
        hub_coordinator: Optional[LifeSmartHubCoordinator] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        # R19: one hub DeviceInfo for the registry call, these sensors and
        # the reboot button (device_info.py, through LifeSmartHubEntity).
        super().__init__(hub_key, config_entry_title, hub_info, availability)
        self._field = field
        self._hub_coordinator = hub_coordinator
        label, slug = self._FIELD_META[field]

        self._attr_name = label
        # D21 (R25): hub_key is the hub ID; for older entries still the host,
        # whose slug gives the pre-R25 `hub_firmware_192_168_1_50`.
        self._attr_unique_id = f"hub_{slug}_{hub_key_slug(hub_key)}"
        # Hub-level entity_id is hand-written per CLAUDE.md convention.
        self.entity_id = f"sensor.lifesmart_hub_{slug}"
        self._apply(hub_info)

    def _apply(self, hub_info: Dict[str, Any]) -> None:
        raw = hub_info.get(self._field)
        if self._field == "mgatype" and isinstance(raw, str):
            self._attr_native_value = HUB_MODEL_NAMES.get(raw, raw)
        elif self._field == "timezone":
            # LI §3.3.10: [-12, 12], east positive; `summer` = DST.
            self._attr_native_value = f"UTC{raw:+d}" if isinstance(raw, int) else None
            summer = hub_info.get("summer")
            self._attr_extra_state_attributes = (
                {"daylight_saving": summer} if isinstance(summer, bool) else {}
            )
        else:
            self._attr_native_value = raw

    @override
    def _subscribe(self) -> None:
        if self._hub_coordinator is not None:
            self._unsubs.append(
                self._hub_coordinator.async_add_listener(self._handle_coordinator_update)
            )

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._hub_coordinator is None or self._hub_coordinator.data is None:
            return
        self._apply(self._hub_coordinator.data)
        self._async_write_if_added()
