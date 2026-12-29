"""Platform for LifeSmart hub-level button entities.

Currently exposes a single Reboot button per integration entry, mapped to
`cfg:reboot` (LI §3.3.10). Hub-level, mounted on the synthetic hub device so
it groups under the same UI card as the firmware/OS/model sensors.
"""
import logging
from typing import Any, Callable, Dict, List, Optional, override

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .availability import HubAvailability
from .commands import HubDidNotAnswer, async_command
from .device_info import hub_key_slug
from .entity import LifeSmartHubEntity
from .models import LifeSmartConfigEntry

_LOGGER = logging.getLogger(__name__)

# No limit on parallel action calls (HA quality scale `parallel-updates`): each
# request is one UDP datagram matched to its reply by id, and the hub answers
# in about 10 ms. A limit of 1 would make "turn off 19 switches" wait for each
# switch's confirmation in turn.
PARALLEL_UPDATES = 0

# D5 (R25): after a reboot the hub may have new firmware or devices, so the
# entry is reloaded. Two minutes covers a normal restart; if the hub is still
# down, setup raises ConfigEntryNotReady and HA retries on its own.
REBOOT_RELOAD_DELAY_SECONDS = 120


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LifeSmartConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up LifeSmart hub-level buttons."""
    runtime = config_entry.runtime_data
    api = runtime.api
    hub_key = runtime.hub_key
    hub_info = runtime.hub_info
    title = config_entry.title or "LifeSmart Hub"

    buttons: List[ButtonEntity] = [
        LifeSmartHubRebootButton(
            api=api, hub_key=hub_key, hub_info=hub_info, title=title,
            entry_id=config_entry.entry_id,
            availability=runtime.availability,
        ),
    ]
    async_add_entities(buttons)


class LifeSmartHubRebootButton(LifeSmartHubEntity, ButtonEntity):
    """Restart the hub via LI §3.3.10 cfg:reboot.

    The hub ACKs the command and then restarts immediately — no spec-level
    confirmation. HA's default RESTART device_class shows a confirmation
    prompt in the UI, which is the only safeguard.
    """

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        api: Any,
        hub_key: str,
        hub_info: Dict[str, Any],
        title: str,
        entry_id: str,
        availability: Optional[HubAvailability] = None,
    ) -> None:
        # R19: one hub DeviceInfo for the registry call, the hub sensors and
        # this button (device_info.py, through LifeSmartHubEntity).
        super().__init__(hub_key, title, hub_info, availability)
        self._api = api
        self._entry_id = entry_id
        self._cancel_reload: Optional[Callable[[], None]] = None

        self._attr_name = "Reboot"
        # D21 (R25): hub ID, or the host for older entries (same slug as before).
        self._attr_unique_id = f"hub_reboot_{hub_key_slug(hub_key)}"
        # Hand-written entity_id per CLAUDE.md "Hub-level entity 組織慣例".
        self.entity_id = "button.lifesmart_hub_reboot"

    @override
    def _cleanup(self) -> None:
        # An unload before the timer fires must not reload the entry again.
        if self._cancel_reload is not None:
            self._cancel_reload()
            self._cancel_reload = None

    @override
    async def async_press(self) -> None:
        """Send cfg:reboot. Hub will ack then restart immediately.

        Raises, without a reload, if the hub refuses or the command cannot be
        sent.
        """
        _LOGGER.info("Sending cfg:reboot to LifeSmart hub")
        try:
            await async_command(self._api.reboot_hub(), "cfg:reboot")
            _LOGGER.info("Hub acknowledged reboot — connection will drop shortly")
        except HubDidNotAnswer:
            # It may restart before it answers.
            _LOGGER.info("cfg:reboot got no reply; the hub is probably restarting")
        self._schedule_reload()

    @callback
    def _schedule_reload(self) -> None:
        if self._cancel_reload is not None:
            self._cancel_reload()
        self._cancel_reload = async_call_later(
            self.hass, REBOOT_RELOAD_DELAY_SECONDS, self._reload
        )

    @callback
    def _reload(self, _now: Any) -> None:
        self._cancel_reload = None
        _LOGGER.info("Reloading LifeSmart after the hub reboot")
        self.hass.config_entries.async_schedule_reload(self._entry_id)
