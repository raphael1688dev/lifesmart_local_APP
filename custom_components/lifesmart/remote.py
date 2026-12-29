"""LifeSmart Remote Platform"""
import asyncio
import logging
import re
from collections.abc import Callable, Iterable
from typing import Any, Dict, List, Optional, override

from homeassistant.components import remote
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .availability import HubAvailability
from .coordinator import LifeSmartCoordinator
from .entity import LifeSmartDeviceEntity
from .models import LifeSmartConfigEntry, LifeSmartData

_LOGGER = logging.getLogger(__name__)

# No limit on parallel action calls (HA quality scale `parallel-updates`): each
# request is one UDP datagram matched to its reply by id, and the hub answers
# in about 10 ms. A limit of 1 would make "turn off 19 switches" wait for each
# switch's confirmation in turn.
PARALLEL_UPDATES = 0

SUPPORTED_REMOTE_TYPES = ["SL_P_IR"]

def _normalize_devtype(devtype: Any) -> str:
    if not isinstance(devtype, str):
        return ""
    return re.sub(r"\s+", "", devtype).upper()

def _parse_remotes(
    remote_list: Any, device_id: str,
) -> "tuple[Dict[str, Dict[str, Any]], Dict[str, str]]":
    """The remotes of one IR device, and key -> remote id, from what
    `get_remote_list` returns. A remote whose keys are not known (yet) is
    left out.
    """
    details: Dict[str, Dict[str, Any]] = {}
    all_keys: Dict[str, str] = {}
    if not isinstance(remote_list, list):
        return details, all_keys
    for remote_data in remote_list:
        remote_info = remote_data.get("remote") if isinstance(remote_data, dict) else None
        keys = remote_data.get("keys") if isinstance(remote_data, dict) else None
        if not isinstance(remote_info, dict) or not isinstance(keys, dict):
            continue
        remote_id = remote_info.get("id")
        if not isinstance(remote_id, str) or device_id not in remote_id:
            continue
        details[remote_id] = {
            "name": remote_info.get("name", ""),
            "category": remote_info.get("category", ""),
            "brand": remote_info.get("brand", ""),
            "keys": keys,
        }
        for key in keys:
            if isinstance(key, str):
                all_keys[key] = remote_id
    return details, all_keys


def _slugify(text: Any) -> str:
    base = (text or "").strip().lower()
    base = re.sub(r"[^a-z0-9]+", "_", base)
    base = re.sub(r"_+", "_", base).strip("_")
    return base or "remote"

class HubRemotes:
    """The IR remotes a hub has, shared by its SPOT entities.

    They take one request for the list and one per remote, so they are read
    in the background once the entities exist. A hub that did not answer one
    of those requests at start used to leave Home Assistant without the
    remote entities until the integration was reloaded by hand. What is
    missing now is read again after the next poll the hub answers.
    """

    def __init__(self, runtime: LifeSmartData) -> None:
        self._runtime = runtime
        self._lock = asyncio.Lock()
        self._listeners: List[Callable[[], None]] = []
        self._warned = False
        # As api.get_remote_list returns them.
        self.entries: List[Dict[str, Any]] = []
        # Everything the hub has is in `entries`, with its keys.
        self.complete = False

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call `listener` after each read. Returns the unsubscribe."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def async_read(self) -> None:
        """Read the remotes from the hub. Raises if the list gets no answer.

        What is already known stays when the hub refuses the list, and the
        keys of a remote stay when only those could not be read.
        """
        async with self._lock:
            found = await self._runtime.api.get_remote_list()
            if found is None:
                return
            known = {item["remote"]["id"]: item["keys"] for item in self.entries}
            for item in found:
                if item["keys"] is None:
                    item["keys"] = known.get(item["remote"]["id"])
            self.entries = found
            self.complete = all(item["keys"] is not None for item in found)
            # R30: lets lifesmart.send_keys route a remote_id to the hub that has it.
            self._runtime.remote_ids = {item["remote"]["id"] for item in found}
        for listener in list(self._listeners):
            listener()

    async def async_load(self) -> None:
        """The background read: a failure waits for the next one."""
        if self._lock.locked():
            return
        problem = "it refused, or did not send every remote's keys"
        try:
            await self.async_read()
        except OSError as err:  # no answer (TimeoutError), or not sent
            problem = repr(err)
        if not self.complete and not self._warned:
            self._warned = True
            _LOGGER.warning(
                "Could not read all IR remotes from the hub at %s (%s); trying again "
                "after each 15 minute poll", self._runtime.host, problem,
            )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LifeSmartConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up LifeSmart Remote devices."""
    _LOGGER.info("Setting up LifeSmart remotes")
    runtime = config_entry.runtime_data
    # R41: the device list is the one setup read. Platforms used to read it
    # again when it was empty (a hub with nothing paired); a failed read then
    # cost the hub sensors, or failed the whole switch / cover / remote
    # platform, and a successful one only sent five more requests.
    ir_devices: Dict[str, Dict[str, Any]] = {}
    for device in runtime.devices:
        if _normalize_devtype(device.get("devtype")) in SUPPORTED_REMOTE_TYPES:
            ir_devices.setdefault(device["me"], device)

    registry = er.async_get(hass)
    hub_remotes = HubRemotes(runtime)
    remotes: List[LifeSmartRemote] = []

    for device_id, device in ir_devices.items():
        agt = device.get('agt', '')
        # R10-b (2026-05-24): include agt in entity_id so two hubs with
        # identically-named remotes (and identical me on system devices)
        # don't collide. The block below auto-renames legacy entity_ids
        # in the registry to the new agt-bearing form.
        base_slug = _slugify(device.get('name') or 'remote')
        # R16: run the WHOLE object id through _slugify, not just the
        # name — `agt` can carry '-' (base64-ish) which HA rejects in
        # entity_ids from 2027.2. Without this the rename below would
        # fight _migrate_entity_ids every boot (it restores the bad id).
        desired_object_id = _slugify(f"{base_slug}_{agt}_{device_id}")
        desired_entity_id = f"remote.{desired_object_id}"
        unique_id = f"remote_{agt}_{device_id}"
        existing_entity_id = registry.async_get_entity_id("remote", DOMAIN, unique_id)
        if existing_entity_id and existing_entity_id != desired_entity_id and registry.async_get(desired_entity_id) is None:
            registry.async_update_entity(existing_entity_id, new_entity_id=desired_entity_id)

        remotes.append(
            LifeSmartRemote(
                api=runtime.api,
                device=device,
                remotes=hub_remotes,
                name=device.get("name", "Remote"),
                # D22: hub device registry ID — sub-devices hang off it via via_device_id.
                hub_device_id=runtime.hub_device_id,
                coordinator=runtime.coordinator,
                availability=runtime.availability,
            )
        )

    async_add_entities(remotes)
    if not remotes:
        return  # no IR device: nothing to ask the hub for

    @callback
    def _load() -> None:
        if not hub_remotes.complete and runtime.coordinator.last_update_success:
            config_entry.async_create_background_task(
                hass, hub_remotes.async_load(), f"{DOMAIN} IR remotes"
            )

    config_entry.async_on_unload(runtime.coordinator.async_add_listener(_load))
    _load()


class LifeSmartRemote(LifeSmartDeviceEntity, remote.RemoteEntity):
    """LifeSmart Remote Entity."""
    # R18: HA 2026.5 naming. The remote IS the device, so the entity has no
    # name of its own and HA shows the device name. Before R18 `_attr_name`
    # (and a `name` property override) duplicated the device name.
    _attr_name = None
    # A SPOT cannot be switched on or off: it can always send. Without a
    # value Home Assistant showed the remote as "unknown".
    _attr_is_on = True

    def __init__(
        self,
        api: Any,
        device: Dict[str, Any],
        remotes: HubRemotes,
        name: str,
        hub_device_id: Optional[str] = None,
        coordinator: Optional[LifeSmartCoordinator] = None,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        """Initialize the remote.

        R32: lifecycle and availability are in entity.py. The coordinator is
        only the fallback for the device's `stat`.
        """
        # `name` is kept as the slug / log fallback only (R18) — see class note.
        self._device_name = device.get("name") or name or "Remote"
        super().__init__(
            api, device, None,
            hub_device_id=hub_device_id, coordinator=coordinator,
            availability=availability, device_name=self._device_name,
        )

        self._remotes = remotes
        self._remote_details: Dict[str, Dict[str, Any]] = {}
        self._all_keys: Dict[str, str] = {}
        device_id = device["me"]
        agt = device.get("agt", "")
        # Include agt (R10) — `me` collides across hubs on system devices.
        self._attr_unique_id = f"remote_{agt}_{device_id}"
        base = _slugify(device.get("name") or name or "remote")
        # R10-b: entity_id also needs agt for the same reason as unique_id.
        # R16: slugify the whole object id so a '-' in agt can't leak in.
        self.entity_id = f"remote.{_slugify(f'{base}_{agt}_{device_id}')}"

        _LOGGER.debug("Initializing LifeSmart remote: %s", self._device_name)

    @override
    def _subscribe(self) -> None:
        super()._subscribe()
        self._unsubs.append(self._remotes.async_add_listener(self._handle_remotes))
        self._take_remotes()

    def _take_remotes(self) -> None:
        self._remote_details, self._all_keys = _parse_remotes(
            self._remotes.entries, self._device["me"]
        )

    @callback
    def _handle_remotes(self) -> None:
        """The hub's remotes were read; the attributes list them (R41)."""
        self._take_remotes()
        self._async_write_if_added()

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Nothing to do, see `_attr_is_on`.

        Home Assistant offers on and off for every remote, and
        `homeassistant.turn_off` for an area includes the remotes in it. An
        error here would end the automation that did that.
        """

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Nothing to do, see `async_turn_on`."""

    @property
    @override
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return the state attributes."""
        attributes = {
            "agt": self._device.get("agt"),
            "me": self._device.get("me"),
            "devtype": self._device.get("devtype"),
            "remotes": self._remote_details,
            "all_commands": list(self._all_keys.keys())
        }

        return attributes

    @override
    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        """Send commands remote_id to a device."""      
        if not self._remote_details:
            try:
                await self._remotes.async_read()
            except (asyncio.TimeoutError, OSError, KeyError, ValueError, TypeError):
                return

        for cmd in command:
            if "::" in cmd:
                remote_id, key = cmd.split("::", 1)
                if remote_id not in self._remote_details:
                    await self._remotes.async_read()
                if remote_id in self._remote_details and key in self._remote_details[remote_id]["keys"]:
                    for _attempt in range(3):
                        try:
                            await self._api.send_remote_key(remote_id, key)
                            break
                        except asyncio.TimeoutError:
                            # Tried up to three times. R32: a failed send no longer
                            # makes the remote unavailable; that follows the hub
                            # (availability.py) and the device's `stat`.
                            continue
                        except (OSError, KeyError, ValueError, TypeError) as ex:
                            _LOGGER.error("Unexpected error sending command %s to remote %s: %s", key, remote_id, type(ex).__name__)
                            break
            else:
                if cmd not in self._all_keys:
                    await self._remotes.async_read()
                owner = self._all_keys.get(cmd)
                if owner:
                    for _attempt in range(3):
                        try:
                            await self._api.send_remote_key(owner, cmd)
                            break
                        except asyncio.TimeoutError:
                            # Tried up to three times. R32: a failed send no longer
                            # makes the remote unavailable; that follows the hub
                            # (availability.py) and the device's `stat`.
                            continue
                        except (OSError, KeyError, ValueError, TypeError) as ex:
                            _LOGGER.error("Error sending command %s to remote %s: %s", cmd, owner, type(ex).__name__)
                            break
