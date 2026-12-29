"""Commands from Home Assistant reach the hub, and the hub's answers and
events reach the entities (R40). Against tests_ha/hub.py.

A command the hub refuses, or neither answers nor carries out, fails with
the reason (R75, quality scale `action-exceptions`)."""
import asyncio
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, script
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events, async_fire_time_changed

from . import hub as sim_hub

A = sim_hub.AGT.lower()
STAIRS_L1 = f"switch.sl_sw_nd3_{A}_2711_l1"
STAIRS_L2 = f"switch.sl_sw_nd3_{A}_2711_l2"
CURTAIN = f"cover.sl_p_{A}_2714_p1"
REMOTE = f"remote.tv_remote_{A}_2715"
CLICKER = f"event.sl_sc_bb_v2_{A}_2716_bn"
ACCESSORY_BUTTON = f"event.sl_mc_nd1_{A}_2717_b1"
SCENE = "scene.lifesmart_movie_night_e_000001"
GROUP_SWITCH = "switch.lifesmart_all_lamps_p_000002"
GROUP_LIGHT = "light.lifesmart_bulbs_p_000003"


async def _call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


def _state(hass, entity_id):
    return hass.states.get(entity_id).state


# --- switches ------------------------------------------------------------------------

def _reads(sim, me, idx):
    return [a for o, a, kind in sim.received
            if o == "ep" and kind == sim_hub.GET and a.get("me") == me and a.get("idx") == idx]


async def test_turning_a_channel_on_and_off(hass, sim, loaded):
    reads_at_start = len(_reads(sim, "2711", "L2"))
    await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert _state(hass, STAIRS_L2) == "on"
    await _call(hass, "switch", "turn_off", STAIRS_L2)
    assert _state(hass, STAIRS_L2) == "off"
    # LI §3.3.3: tag m, type 0x81 on / 0x80 off. (The read at start-up is
    # the same `ep` without `tag`.)
    assert sim.sent("ep", me="2711", idx="L2", tag="m") == [
        {"tag": "m", "me": "2711", "idx": "L2", "type": 0x81, "val": 1},
        {"tag": "m", "me": "2711", "idx": "L2", "type": 0x80, "val": 0},
    ]
    # The hub's NOTIFY confirmed both; nothing was read back.
    assert len(_reads(sim, "2711", "L2")) == reads_at_start


async def test_a_switch_without_a_confirming_event_reads_the_channel(hass, sim, loaded):
    """No NOTIFY within 1.5 s: the state is read back with `ep`."""
    sim.push_after_set = False
    reads_before = len(sim.sent("ep", me="2711", idx="L2"))
    await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert _state(hass, STAIRS_L2) == "on"
    gets = [a for o, a, t in sim.received if o == "ep" and t == sim_hub.GET and a.get("idx") == "L2"]
    assert len(gets) >= 1
    assert len(sim.sent("ep", me="2711", idx="L2")) > reads_before


def _sets(sim, me, idx):
    return sim.sent("ep", me=me, idx=idx, tag="m")


async def test_a_refused_command_fails_and_reads_the_real_state(hass, sim, loaded):
    sim.device("2711")["data"]["L2"]["v"] = 1     # on already, and the event got lost
    sim.overrides["ep"] = [{"code": 10004, "msg": "refused"}]
    reads = len(_reads(sim, "2711", "L2"))
    with pytest.raises(HomeAssistantError, match=f"rejected the command to turn off {STAIRS_L2}: .*10004"):
        await _call(hass, "switch", "turn_off", STAIRS_L2)
    assert len(_reads(sim, "2711", "L2")) == reads + 1
    assert _state(hass, STAIRS_L2) == "on"


async def test_a_command_the_hub_does_not_answer(hass, sim, loaded):
    """Neither the command nor the read that follows gets an answer."""
    sim.overrides["ep"] = [TimeoutError(), TimeoutError()]
    reads = len(_reads(sim, "2711", "L2"))
    with pytest.raises(HomeAssistantError, match=f"did not answer the command to turn on {STAIRS_L2}"):
        await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert len(_reads(sim, "2711", "L2")) == reads + 1
    assert _state(hass, STAIRS_L2) == "off"


async def test_a_command_that_got_lost(hass, sim, loaded):
    """The hub answers again when the channel is read, and it is still off.
    Read twice, because a busy hub may need a moment."""
    sim.overrides["ep"] = [TimeoutError()]
    reads = len(_reads(sim, "2711", "L2"))
    with pytest.raises(HomeAssistantError, match="did not answer the command to turn on"):
        await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert len(_reads(sim, "2711", "L2")) == reads + 2
    assert _state(hass, STAIRS_L2) == "off"
    assert len(_sets(sim, "2711", "L2")) == 1     # not sent again on its own


@pytest.mark.parametrize("pushed", [True, False])
async def test_a_command_carried_out_whose_answer_got_lost(hass, sim, loaded, pushed):
    """Not a failure: the hub's event shows that it was done, or the channel
    does when it is read."""
    sim.lost_replies = ["ep"]
    sim.push_after_set = pushed
    reads = len(_reads(sim, "2711", "L2"))
    await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert _state(hass, STAIRS_L2) == "on"
    assert len(_reads(sim, "2711", "L2")) == reads + (0 if pushed else 1)
    assert len(_sets(sim, "2711", "L2")) == 1


async def test_a_device_slower_than_the_wait(hass, sim, loaded):
    """The hub accepted the command and the device follows later, like the
    last of twenty switched at once: not a failure."""
    carry_out = sim.answer

    def accept_only(api, obj, args, pkg_type):
        if obj == "ep" and pkg_type == sim_hub.SET:
            return {"code": 0, "msg": {}}
        return carry_out(api, obj, args, pkg_type)
    sim.answer = accept_only
    await _call(hass, "switch", "turn_on", STAIRS_L2)
    assert _state(hass, STAIRS_L2) == "off"
    sim.push(body={"chg": [{"me": "2711", "L2": {"v": 1}}]})
    await hass.async_block_till_done()
    assert _state(hass, STAIRS_L2) == "on"


async def test_everyone_waiting_for_a_failed_command_is_told(hass, sim, loaded):
    sim.overrides["ep"] = [{"code": 10004}] * 10
    results = await asyncio.gather(
        *(_call(hass, "switch", "turn_on", STAIRS_L2) for _ in range(3)), return_exceptions=True
    )
    assert [isinstance(result, HomeAssistantError) for result in results] == [True] * 3
    assert len(_sets(sim, "2711", "L2")) == 2     # the first, and the last for the rest


async def test_reloading_while_commands_wait(hass, sim, loaded):
    """Both presses end, with a reason. The second one used to wait for ever
    and kept its automation running."""
    sim.overrides["ep"] = [TimeoutError()] * 40
    presses = [
        hass.async_create_task(_call(hass, "switch", service, STAIRS_L2))
        for service in ("turn_on", "turn_off")
    ]
    await asyncio.sleep(0)
    assert await hass.config_entries.async_reload(loaded.entry_id)
    done, waiting = await asyncio.wait(presses, timeout=5)
    assert not waiting
    for press in done:
        assert isinstance(press.exception(), HomeAssistantError)
        assert "removed or reloaded before the hub confirmed" in str(press.exception())


async def test_a_poll_does_not_disturb_a_command_under_way(hass, sim, loaded):
    """The device list may have been read before the command was carried out."""
    sim.push_after_set = False                    # so the command has to wait
    snapshot = {d["me"]: d for d in sim_hub.default_devices()}
    snapshot["2711"]["data"]["L2"]["v"] = 1
    press = hass.async_create_task(_call(hass, "switch", "turn_off", STAIRS_L2))
    await asyncio.sleep(0)
    loaded.runtime_data.coordinator.async_set_updated_data(snapshot)
    assert _state(hass, STAIRS_L2) == "off"
    await press
    loaded.runtime_data.coordinator.async_set_updated_data(snapshot)
    assert _state(hass, STAIRS_L2) == "on"


async def test_a_script_stops_at_a_failed_command_unless_it_may_go_on(hass, sim, loaded):
    """What the README tells people about `continue_on_error`."""
    async def run(**option):
        sim.overrides["ep"] = [{"code": 10004}]
        steps = await script.async_validate_actions_config(hass, cv.SCRIPT_SCHEMA([
            {"action": "switch.turn_on", "target": {"entity_id": STAIRS_L2}, **option},
            {"event": "the_step_after"},
        ]))
        await script.Script(hass, steps, "a script", "test").async_run(context=Context())
        await hass.async_block_till_done()
    events = async_capture_events(hass, "the_step_after")
    with pytest.raises(HomeAssistantError, match="rejected the command to turn on"):
        await run()
    assert events == []
    await run(continue_on_error=True)
    assert len(events) == 1


async def test_one_failed_switch_does_not_keep_the_others_from_switching(hass, sim, loaded):
    """Home Assistant sends to all of them, then reports the failure."""
    front = f"switch.sl_sw_rc_{A}_2712_l1"
    carry_out = sim.answer

    def refuse_one(api, obj, args, pkg_type):
        if obj == "ep" and pkg_type == sim_hub.SET and args["idx"] == "L2":
            return {"code": 10004}
        return carry_out(api, obj, args, pkg_type)
    sim.answer = refuse_one
    with pytest.raises(HomeAssistantError, match=STAIRS_L2):
        await _call(hass, "switch", "turn_on", [STAIRS_L2, front])
    await hass.async_block_till_done()
    assert (_state(hass, STAIRS_L2), _state(hass, front)) == ("off", "on")


async def test_a_switched_channel_reported_by_the_hub(hass, sim, loaded):
    """Someone pressed the wall switch: the hub sends a NOTIFY (LI §4)."""
    sim.push(body={"chg": [{"me": "2711", "L1": {"v": 0}}]})
    await hass.async_block_till_done()
    assert _state(hass, STAIRS_L1) == "off"
    # The other form a NOTIFY may take, one channel under `msg`.
    sim.push(body={"msg": {"me": "2711", "idx": "L1", "data": {"v": 1}}})
    await hass.async_block_till_done()
    assert _state(hass, STAIRS_L1) == "on"
    sim.push(body={"msg": {"me": "2711", "idx": "L1", "val": 0}})
    await hass.async_block_till_done()
    assert _state(hass, STAIRS_L1) == "off"


async def test_quick_successive_commands_end_in_the_last_one(hass, sim, loaded):
    await asyncio.gather(
        _call(hass, "switch", "turn_on", STAIRS_L2),
        _call(hass, "switch", "turn_off", STAIRS_L2),
        _call(hass, "switch", "turn_on", STAIRS_L2),
    )
    assert _state(hass, STAIRS_L2) == "on"
    sets = [a["val"] for o, a, t in sim.received if o == "ep" and t == sim_hub.SET]
    assert sets[-1] == 1 and len(sets) <= 3


# --- group scenes as switch / light (LI §5.2) ------------------------------------------

@pytest.mark.parametrize(("domain", "entity_id", "scene_id"), [
    ("switch", GROUP_SWITCH, "AI_GROUP_000002"),
    ("light", GROUP_LIGHT, "AI_GROUP_000003"),
])
async def test_group_scenes(hass, sim, loaded, domain, entity_id, scene_id):
    assert _state(hass, entity_id) == "unknown"
    await _call(hass, domain, "turn_on", entity_id)
    assert _state(hass, entity_id) == "on"
    await _call(hass, domain, "turn_off", entity_id)
    assert _state(hass, entity_id) == "off"
    assert sim.sent("doscene", id=scene_id) == [
        {"id": scene_id, "args": {"type": 0x81}},
        {"id": scene_id, "args": {"type": 0x80}},
    ]
    sim.overrides["doscene"] = [{"code": 3}]
    with pytest.raises(HomeAssistantError):
        await _call(hass, domain, "turn_on", entity_id)
    assert _state(hass, entity_id) == "off"
    sim.overrides["doscene"] = [TimeoutError()]
    with pytest.raises(HomeAssistantError):
        await _call(hass, domain, "turn_on", entity_id)


# --- scenes --------------------------------------------------------------------------

async def test_a_scene(hass, sim, loaded):
    await _call(hass, "scene", "turn_on", SCENE)
    assert sim.sent("doscene", id="AI_SCENE_000001") == [
        {"id": "AI_SCENE_000001", "args": {"type": 128}},
    ]


# A command that fails, for everything but switches: (what the hub does, what
# the message says).
FAILURES = [({"code": 3}, "rejected"), (TimeoutError(), "did not answer")]


@pytest.mark.parametrize(("reply", "reason"), FAILURES)
async def test_a_scene_that_fails(hass, sim, loaded, reply, reason):
    sim.overrides["doscene"] = [reply]
    with pytest.raises(HomeAssistantError, match=f"{reason} the command to run {SCENE}"):
        await _call(hass, "scene", "turn_on", SCENE)
    assert len(sim.sent("doscene")) == 1          # never sent twice: it would run twice


async def test_a_command_the_socket_cannot_send(hass, sim, loaded):
    sim.send_errors["doscene"] = OSError("network down")
    with pytest.raises(HomeAssistantError, match=f"Could not send the command to run {SCENE} to the hub: network down"):
        await _call(hass, "scene", "turn_on", SCENE)


# --- curtain (D1: the state channel is not verified on hardware) ------------------------

async def test_the_curtain(hass, sim, loaded):
    await _call(hass, "cover", "open_cover", CURTAIN)
    await _call(hass, "cover", "close_cover", CURTAIN)
    await _call(hass, "cover", "stop_cover", CURTAIN)
    assert sim.sent("ep", me="2714", tag="m") == [
        {"tag": "m", "me": "2714", "idx": idx, "type": 0x81, "val": val}
        for idx, val in (("P2", 1), ("P3", 0), ("P4", 0))
    ]
    sim.push(body={"chg": [{"me": "2714", "P1": {"v": 50}}]})
    await hass.async_block_till_done()
    assert _state(hass, CURTAIN) == "open"
    sim.push(body={"chg": [{"me": "2714", "P1": {"v": 0}}]})
    await hass.async_block_till_done()
    assert _state(hass, CURTAIN) == "closed"


@pytest.mark.parametrize(("reply", "reason"), FAILURES)
@pytest.mark.parametrize("action", ["open", "close", "stop"])
async def test_a_curtain_command_that_fails(hass, sim, loaded, action, reply, reason):
    sim.overrides["ep"] = [reply]
    with pytest.raises(HomeAssistantError, match=f"{reason} the command to {action} {CURTAIN}"):
        await _call(hass, "cover", f"{action}_cover", CURTAIN)


# --- buttons (events) -----------------------------------------------------------------

@pytest.mark.parametrize(("entity_id", "me", "idx", "value", "event_type"), [
    (CLICKER, "2716", "BN", 1, "single_press"),
    (CLICKER, "2716", "BN", 2, "multi_press"),
    (CLICKER, "2716", "BN", 255, "long_press_start"),
    (ACCESSORY_BUTTON, "2717", "B1", 1, "press_start"),
    (ACCESSORY_BUTTON, "2717", "B1", 0, "press_end"),
])
async def test_button_events(hass, sim, loaded, entity_id, me, idx, value, event_type):
    sim.push(body={"chg": [{"me": me, idx: {"v": value}}]})
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.attributes["event_type"] == event_type
    if event_type == "multi_press":
        assert state.attributes["press_count"] == 2


async def test_a_button_value_with_no_meaning_fires_nothing(hass, sim, loaded):
    sim.push(body={"chg": [{"me": "2716", "BN": {"v": 0}}]})  # V2 sends no release
    await hass.async_block_till_done()
    assert _state(hass, CLICKER) == "unknown"


async def test_a_button_state_from_the_poll_is_not_a_press(hass, sim, loaded):
    sim.device("2716")["data"]["BN"]["v"] = 1
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()
    assert _state(hass, CLICKER) == "unknown"


# --- IR remote (SL_P_IR) ----------------------------------------------------------------

async def test_the_remote(hass, sim, loaded):
    state = hass.states.get(REMOTE)
    assert state.attributes["all_commands"] == ["power", "vol_up"]
    await _call(hass, "remote", "send_command", REMOTE, command=["power", "AI_IR_2715_1::vol_up"])
    assert sim.sent("spotremote", cmd="sendkey") == [
        {"id": "AI_IR_2715_1", "cmd": "sendkey", "key": "power"},
        {"id": "AI_IR_2715_1", "cmd": "sendkey", "key": "vol_up"},
    ]


async def test_the_remote_is_on_and_stays_on(hass, sim, loaded):
    """A SPOT has no on / off. Home Assistant offers both all the same, and
    `homeassistant.turn_off` for an area reaches the remotes in it: that used
    to end in an error, and the automation with it."""
    state = hass.states.get(REMOTE)
    assert state.state == "on"
    assert state.attributes["supported_features"] == 0
    assert "activity_list" not in state.attributes
    received = len(sim.received)
    for service in ("turn_off", "turn_on", "toggle"):
        await _call(hass, "remote", service, REMOTE)
        assert _state(hass, REMOTE) == "on"
    assert len(sim.received) == received
    assert await async_setup_component(hass, "homeassistant", {})
    await _call(hass, "homeassistant", "turn_off", [REMOTE, STAIRS_L1])
    assert _state(hass, STAIRS_L1) == "off"


async def test_a_key_learned_since_setup_is_found(hass, sim, loaded):
    sim.remote_keys["AI_IR_2715_1"]["mute"] = "k3"
    await _call(hass, "remote", "send_command", REMOTE, command=["mute"])
    assert sim.sent("spotremote", cmd="sendkey", key="mute")
    sim.remotes.append({"id": "AI_IR_2715_2", "name": "Fan"})
    sim.remote_keys["AI_IR_2715_2"] = {"speed": "k9"}
    await _call(hass, "remote", "send_command", REMOTE, command=["AI_IR_2715_2::speed"])
    assert sim.sent("spotremote", cmd="sendkey", id="AI_IR_2715_2")


async def test_unknown_keys_and_lost_packets(hass, sim, loaded):
    await _call(hass, "remote", "send_command", REMOTE, command=["no_such_key", "AI_IR_2715_1::nope"])
    assert not sim.sent("spotremote", cmd="sendkey")
    # A key whose request is lost is tried three times in all.
    sim.overrides["spotremote:sendkey"] = [TimeoutError(), TimeoutError(), TimeoutError()]
    await _call(hass, "remote", "send_command", REMOTE, command=["power"])
    assert len(sim.sent("spotremote", cmd="sendkey", key="power")) == 3
    sim.overrides["spotremote:sendkey"] = [TimeoutError(), TimeoutError(), TimeoutError()]
    await _call(hass, "remote", "send_command", REMOTE, command=["AI_IR_2715_1::power"])
    assert len(sim.sent("spotremote", cmd="sendkey", key="power")) == 6


# --- reboot button (D5: reload two minutes later) ------------------------------------------

async def test_reboot_reloads_two_minutes_later(hass, sim, loaded):
    await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    assert sim.sent("config", cfg="reboot")
    apis_before = len(sim.apis)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert len(sim.apis) == apis_before + 1
    assert loaded.state is ConfigEntryState.LOADED


async def test_reboot_with_no_answer(hass, sim, loaded):
    """It is probably restarting already, so this is not a failure."""
    sim.overrides["config:reboot"] = [TimeoutError()]
    await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    apis_before = len(sim.apis)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert len(sim.apis) == apis_before + 1


@pytest.mark.parametrize(("reply", "send_error", "message"), [
    ({"code": 7}, None, "rejected cfg:reboot"),
    (None, OSError("network down"), "Could not send cfg:reboot"),
])
async def test_a_reboot_that_did_not_happen(hass, sim, loaded, reply, send_error, message):
    if reply is not None:
        sim.overrides["config:reboot"] = [reply]
    if send_error is not None:
        sim.send_errors["config:reboot"] = send_error
    with pytest.raises(HomeAssistantError, match=message):
        await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    apis_before = len(sim.apis)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert len(sim.apis) == apis_before           # nothing to reload for


async def test_pressing_twice_reloads_once(hass, sim, loaded):
    await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    apis_before = len(sim.apis)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert len(sim.apis) == apis_before + 1


async def test_unloading_cancels_the_pending_reload(hass, sim, loaded):
    await _call(hass, "button", "press", "button.lifesmart_hub_reboot")
    assert await hass.config_entries.async_unload(loaded.entry_id)
    apis_before = len(sim.apis)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert len(sim.apis) == apis_before
    assert loaded.state is ConfigEntryState.NOT_LOADED
