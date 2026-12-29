# Local LifeSmart for Home Assistant

Control [LifeSmart](https://ilifesmart.com) devices through your LifeSmart hub over the local network. The integration talks to the hub's local interface (OpenDev) over UDP. It needs no cloud account at runtime.

## Features

- Local control and real-time state push from the hub (NOTIFY events), with a slow fallback poll.
- Hubs on your network are found automatically, and a hub that gets a new IP address is followed to it.
- Switches, curtain motors, IR remotes, temperature, battery, signal-strength and connectivity sensors.
- Button events from multi-control accessories and CUBE clickers.
- Hub-level firmware/OS/model/time-zone sensors, a reboot button, the hub's scenes, and its group scenes as switches and lights.
- Actions to set the hub's time zone, rename devices on the hub, upgrade the hub firmware, or factory-reset the hub.
- Devices paired to or removed from the hub show up in Home Assistant without a manual reload.
- Sub-devices are grouped under the hub device on the device page.
- UI setup, reconfiguration without removing the integration, diagnostics download, and Repairs notices.
- Translations: English, 繁體中文, 简体中文.

## Requirements

- Home Assistant **2026.12.0** or newer.
- A LifeSmart hub (Smart Station, NatureMini family, or DEFED) on the same LAN as Home Assistant.
- The hub's **local interface (OpenDev) enabled**, with the **model** and **token** LifeSmart assigned to you. See [Configuration](#configuration).
- UDP traffic allowed between Home Assistant and the hub. The hub listens on port 12348.
- Home Assistant's clock synced with NTP. Every request is signed with a timestamp.

<!-- ha-marketplace:exclude-start -->
## Installation

### HACS (recommended)

1. In HACS, open the menu and choose **Custom repositories**.
2. Add `https://github.com/raphael1688dev/lifesmart_local_APP` with category **Integration**.
3. Install **Local LifeSmart** and restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and search for **Local LifeSmart**.

### Manual

1. Copy `custom_components/lifesmart/` into your Home Assistant `custom_components/` directory.
2. Restart Home Assistant.
3. Add the integration as in step 4 above.

<!-- ha-marketplace:exclude-end -->
## Configuration

**Found automatically:** Home Assistant searches the local network for LifeSmart hubs when it starts and every 15 minutes (the hub's own search protocol, Local Interfaces spec §2). A hub that is not set up yet appears under **Settings → Devices & services → Discovered**; open it and enter the token. The address is filled in.

To add a hub by hand, choose **Add integration → Local LifeSmart**. The setup form asks for three values.

| Field | What to enter |
|---|---|
| IP Address | The hub's LAN address. A hostname also works. |
| OpenDev Model | The OpenDev **model** string LifeSmart assigned to you, for example `OD_XXX_XXX`. This is not the model printed on the hub. The form pre-fills `OD_ALI_TECH`; replace it if your assigned model is different. |
| Token | The OpenDev **token** from the LifeSmart app. The form accepts 16–64 letters and digits. |

The spec describes the model and token as a pair issued by LifeSmart (Local Interfaces spec §3.2). In practice the two hubs this was tested on — a Smart Station and a DEFED hub, firmware 1.0.94p10 — accept any model and check only the token. Enter the model you were given anyway; other firmware may differ. Before the hub answers, the same pair has to be entered in the LifeSmart app: **Smart → + → Smart Template Management → Add Template → Common Templates → OpenDev**, then fill in name, model, token and encrypt key (spec §1.1). If the hub still does not answer, restart it once; the spec asks for that when OpenDev is enabled by scanning a QR code (§1.2).

**Changing settings later:** open the integration's menu and choose **Reconfigure** to change the IP, model or token. Home Assistant reloads the integration afterwards.

**If the hub's address changes:** each hub is recognised by its own id, not by its address. When the search finds a set-up hub at a new address, the integration takes the new address and reloads, within 15 minutes. Adding the same hub again under another address does the same instead of creating a second copy, and **Reconfigure** refuses an address that belongs to a different hub.

**If the token changes:** when the hub starts rejecting the stored token, Home Assistant shows "Reauthentication required" on the integration and asks for the new token. The address and model stay as they are.

## Use cases

- Keep LifeSmart switches and curtains working in Home Assistant when the internet or LifeSmart's cloud is down. Everything goes over your LAN.
- Use LifeSmart wall switches, multi-control accessories and CUBE Clickers as triggers for anything else in Home Assistant, not only LifeSmart devices.
- Get told before a battery-powered switch runs flat, or when a device drops off the hub, through the battery, signal and connectivity sensors.
- Run the scenes you already built in the LifeSmart app from Home Assistant automations.

## Supported devices

### Sub-devices

| Platform | Device types | What you get |
|---|---|---|
| `switch` | `SL_SW_ND1/2/3` Stellar/Starry/Polar, `SL_SW_NS1/2/3` Moonstone, `SL_SW_IF1/2/3` and `SL_SW_RC` Traditional, `SL_NATURE` Nature Mini, `SL_MC_ND1/2/3` multi-control accessory | One switch per channel `L1`/`L2`/`L3` |
| `event` | `SL_MC_ND1/2/3` (buttons `B1`–`B3`), `SL_SC_BB` CUBE Clicker (button `B`) | Button events: press and release |
| `event` | `SL_SC_BB_V2` CUBE Clicker, new version (button `BN`) | Button events: single press, double press, press and hold |
| `cover` | `SL_P` MINS curtain motor controller | Open / close / stop |
| `remote` | `SL_P_IR` SPOT (mini), 922 RF version | One remote entity per SPOT, carrying every IR remote configured on it. It is always shown as on; turning it on or off does nothing. |
| `sensor` | `SL_NATURE` | Temperature from channel `T` (raw value ÷ 10 = °C) |
| `sensor` | `SL_SW_ND*`, `SL_MC_ND*`, `SL_SC_BB*` (channel `V`); `SL_P` (channel `P8`) | Battery, only when the device actually reports the channel |
| `sensor` | Every sub-device that reports `lDbm` | Signal strength in dBm (diagnostic). **Disabled by default** from `20261111r7`: enable it on the device page if you want it. Sensors that already existed stay enabled. |
| `binary_sensor` | Every sub-device that reports `stat` | Connectivity (diagnostic) |

`SL_NATURE` temperature is not in the spec. The firmware sends it anyway, so it is supported.

### Hub

| Entity | Notes |
|---|---|
| `sensor.lifesmart_hub_firmware`, `sensor.lifesmart_hub_os`, `sensor.lifesmart_hub_model` | Read from `cfg:getver` at startup and once a day. |
| `sensor.lifesmart_hub_timezone` | The hub's time zone as `UTC+8`, with a `daylight_saving` attribute. Read at startup and once a day. |
| `button.lifesmart_hub_reboot` | Restarts the hub. Home Assistant asks for confirmation first. The integration reloads two minutes later. |
| `scene.lifesmart_<name>_<id>` | One scene per hub scene of type `scene` or `groupirc`. Activating it runs the scene on the hub. |
| `switch.lifesmart_<name>_<id>` | One switch per hub group scene of type `groupsw`. Turns the group on or off. |
| `light.lifesmart_<name>_<id>` | One light per hub group scene of type `grouphw` or `grouprgbw`. Turns the group on or off. |

### Entity IDs

Sub-device entity IDs follow `<platform>.<devtype>_<agt>_<me>_<channel>`, all lowercase. `agt` is the hub ID and `me` the device ID, so two hubs never collide. Remotes use `remote.<name>_<agt>_<me>`. Characters outside `a-z`, `0-9` and `_` become `_`.

## How data is updated

- **Push.** The hub sends a message to Home Assistant whenever a device changes, so switches, curtains, buttons and connectivity update at once. The integration renews this subscription every 90 seconds; the hub drops it after 300 seconds without renewal.
- **Fallback poll.** Every 15 minutes the integration asks the hub for the full device list, in one request, in case a push message was lost. Switches, curtains, sensors and connectivity follow it. After the hub has missed a renewal the list is read as soon as it answers again, so what changed in the meantime is not left waiting for the next poll.
- **Hub information.** Firmware, OS, model and time zone are read at startup and once a day.
- **Unavailable.** Entities show *Unavailable* instead of their last value in two cases. When the hub misses two renewals in a row (about three minutes at most), all of that hub's entities are unavailable until it answers again, which is noticed within 90 seconds; each change is written to the log once. When the hub reports one device as offline, that device's entities are unavailable, except its Connectivity sensor, which shows *Disconnected*.
- **Read once.** The device list, IR remotes and scenes are read when the integration starts. If the IR remotes cannot be read then, that is tried again after each poll. A device paired or removed later triggers a reload; a new scene or IR remote needs a reload from the integration's menu.

## When a command fails

When the hub refuses a command, does not answer it, or cannot be reached, the action fails and Home Assistant shows the reason. This goes for switches, curtains, scenes, group scenes, the reboot button and the `lifesmart` actions. Two cases are told apart from a failure: a switch command the hub does not answer succeeds if the switch turns out to have changed, and after a reboot or factory reset no answer is needed, because the hub may restart before it sends one.

An automation or script stops at an action that fails. Add `continue_on_error: true` to a step to go on with the next one anyway:

```yaml
actions:
  - action: switch.turn_off
    target:
      entity_id: switch.sl_sw_nd3_xxxx_7d01_l1
    continue_on_error: true
  - action: notify.persistent_notification
    data:
      message: "This runs even if the switch did not react."
```

`remote.send_command` does not report failures yet.

## Examples

Tell me when a switch battery is low:

```yaml
automation:
  - alias: "LifeSmart switch battery low"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.sl_sw_nd3_xxxx_7d01_v
        below: 20
    actions:
      - action: notify.persistent_notification
        data:
          message: "The hallway switch battery is at {{ trigger.to_state.state }}%."
```

Toggle a light on a double press of a CUBE Clicker (new version). Button events have not been tested on a real device yet:

```yaml
automation:
  - alias: "Clicker double press"
    triggers:
      - trigger: state
        entity_id: event.sl_sc_bb_v2_xxxx_2722_bn
    conditions:
      - condition: state
        entity_id: event.sl_sc_bb_v2_xxxx_2722_bn
        attribute: event_type
        state: multi_press
    actions:
      - action: light.toggle
        target:
          entity_id: light.living_room
```

Replace the entity IDs with your own; see [Entity IDs](#entity-ids).

## Sending IR commands

Use `remote.send_command` on the remote entity with one or more key names. The entity's `all_commands` attribute lists the available keys. When two IR remotes on the same SPOT share a key name, address one directly as `<remote_id>::<key>`; the IDs are in the `remotes` attribute.

```yaml
action: remote.send_command
target:
  entity_id: remote.living_room_spot_xxxx_2a01
data:
  command:
    - power
    - vol_up
```

The integration also offers `lifesmart.send_keys`, which takes a hub `remote_id` and one key or a list of keys. With several hubs the key goes to the hub that has that remote; pass `config_entry_id` to pick the hub yourself. The action fails if no hub is loaded or no hub accepts the key.

## Hub actions

Each action takes the hub's integration entry (`config_entry_id`), so several hubs stay apart.

| Action | What it does |
|---|---|
| `lifesmart.set_hub_timezone` | Sets the hub's time zone (`timezone`, whole hours from -12 to 12, east positive) and `daylight_saving`. |
| `lifesmart.rename_device` | Sets the name the hub stores for one of its devices (`device_id`), or for the hub itself when no device is given. The integration reloads afterwards so a renamed device shows its new name. A renamed hub looks the same in Home Assistant, because the hub device there is named after the integration entry; the new name shows in the LifeSmart app. |
| `lifesmart.upgrade_hub_firmware` | Downloads the latest official firmware from LifeSmart's server to the hub. It takes effect after the hub restarts; set `reboot` to restart as soon as the download finishes. |
| `lifesmart.factory_reset_hub` | Restores the hub's factory settings and restarts it. Requires `confirm: true`. This cannot be undone. |

## Removing the integration

1. Go to **Settings → Devices & services → Local LifeSmart**.
2. On each hub entry, open the **⋮** menu and choose **Delete**. Its devices, entities and Repairs notices go with it.
3. To remove the code as well, open HACS, find **Local LifeSmart**, and choose **Remove**. Restart Home Assistant.

Nothing is changed on the hub. It stops sending events to Home Assistant within 5 minutes, when the subscription expires. The OpenDev template you created in the LifeSmart app is not touched.

## Troubleshooting

- **Failed to connect to the hub.** Check the IP, that Home Assistant and the hub share a LAN segment, that UDP is not blocked, and that the OpenDev template is enabled in the LifeSmart app.
- **A form shows a bare word such as `invalid_auth`, or old field descriptions, right after an update.** The browser tab is still using the texts it loaded before the update. Reload the page.
- **Invalid token format.** The token must be 16–64 letters and digits, without spaces or symbols.
- **The hub rejected this token (code 101).** The token is not the one set in the app's OpenDev template. The spec gives code 101 for a clock that is more than five minutes off; real hubs were seen to answer a wrong token with it too. The integration takes the hub's time from that reply and asks again, so when this message appears the clock has been ruled out.
- **The hub rejected the request (code 101) and did not report its time.** The clock could not be corrected, so the cause is either the clock or the token. Check the token, and sync the Home Assistant host's clock with NTP. This reply has not been seen on a real hub.
- **"Reauthentication required" on the integration.** The hub rejected the stored token, at startup or while running. Open the notice and enter the current token. While it is pending, the hub's entities are unavailable.
- **No devices found on the hub.** The hub accepted the token but has no sub-devices paired. Pair a device in the LifeSmart app first.
- **The hub answered, but not with a device list.** The reply is written to the Home Assistant log; please attach it to an issue.
- **Integration shows "Retrying setup".** The message next to it says why: the hub did not answer, its address could not be found or reached, the UDP port could not be opened, or the hub answered with an error. Home Assistant retries on its own. If the hub is not answering, check power and network.
- **An automation stops at a LifeSmart switch, curtain or scene.** The command failed; the automation's trace shows the reason. See [When a command fails](#when-a-command-fails).
- **The log says the hub does not accept the subscription to its events.** The hub refuses to send changes, so Home Assistant only sees them with the 15-minute poll. Commands still work. Please open an issue with the reply from the log.
- **Every entity of a hub shows "Unavailable".** The hub stopped answering. Check power and network; the entities return by themselves within 90 seconds of the hub answering. The log has one line for when it stopped and one for when it came back.
- **One device's entities show "Unavailable".** The hub reports that device as offline (its Connectivity sensor shows *Disconnected*). Check the device's power or battery and its distance from the hub. If the device works in the LifeSmart app while Home Assistant shows it unavailable, please open an issue with the diagnostics file.
- **Repairs: "The same LifeSmart hub is set up twice".** Two entries talk to the same hub (for example added once by IP and once by hostname, before hubs were recognised by their id). Delete one of them from the integration's page.
- **A hub I do not want keeps showing as discovered.** Choose **Ignore** on it.
- **Repairs: "LifeSmart hub is unreachable".** The hub has not answered for 5 minutes or more while Home Assistant was running. Check power and network. The notice disappears by itself once the hub answers again.
- **The hub's Firmware version, OS version or Model sensor shows "Unknown".** The hub did not answer the version request. Everything else keeps working, a warning is written to the log, and the integration asks again once a day. (Versions before `20261111r7` also raised a repair notice for this; it told you nothing you could act on and is gone.)
- **A device you removed from the hub is still listed.** Open the device's page, choose **⋮ → Delete**. This is offered for devices the hub no longer lists; a device that is still on the hub cannot be deleted this way.
- **A newly paired device does not appear.** The integration reloads about 10 seconds after the hub reports a paired or removed device. If the device still does not appear, reload the integration from its menu.
- **Reporting a bug.** Attach the diagnostics file from the integration's menu (**⋮ → Download diagnostics**). Token and signatures are redacted. For logs, add:

  ```yaml
  logger:
    logs:
      custom_components.lifesmart: debug
  ```

## Known limitations

- The curtain's position is read from channel `P1`. The spec does not say which channel reports curtain state, so this is not verified on hardware.
- Group scenes (`groupsw`, `grouphw`, `grouprgbw`) are on/off only. The hub does not report their state, so Home Assistant shows the last command it sent. Setting a group's colour is not supported: the spec does not say which parameter carries it.
- The scene trigger parameters follow the spec's example and have not been tested on every scene type.
- Scenes, group scenes, button events, curtain commands, sending IR commands, the reboot button, and the rename, upgrade and factory-reset actions were written from the spec and have not been run against a real hub. `set_hub_timezone` has: it works on a Smart Station and a DEFED hub (firmware 1.0.94p10) from `20261110r1`. Up to `20261110r0` the request signature was built wrongly for scene triggers, for `set_hub_timezone`, and for `upgrade_hub_firmware` with `reboot`, so those very likely failed. The spec does not say how a scene trigger is signed; if one fails, please open an issue with the diagnostics file.
- The spec gives no example of the hub's "device paired" / "device removed" messages. The automatic reload follows the documented field names. For a paired device it has worked twice on a DEFED hub; for a removed device it has not been tested on hardware.
- Marking a device's entities unavailable follows the spec's `stat` field (1 online, 0 offline). No device has been seen offline on the hubs this was tested with, so that path is not verified on hardware. Only an explicit 0 counts; a missing or unexpected value leaves the entities usable.
- IR remotes are supported only through `SL_P_IR` (SPOT mini).

## Upgrades that changed entity IDs

The integration renames affected entities in the registry automatically. Home Assistant does **not** rewrite automations, scripts or dashboards that refer to the old entity ID, so update those references yourself after these upgrades.

| Release | What changed | Who is affected |
|---|---|---|
| `20260601r1` | Remote IDs went from `remote.<name>_<me>` to `remote.<name>_<agt>_<me>` | Everyone with a remote |
| `20260803r0` | A `-` in an entity ID became `_` | Hubs whose ID (`agt`) contains `-` |
| `20260913r0` | Same fix for remote entity IDs | Hubs whose ID contains `-`, with a remote |
| `20260913r1` | Mixed-case legacy IDs are lowercased instead of mangled | Installs older than `20260601r1` upgrading directly |

**Coming from an old `lls` build:** remove the old integration entry first, add **Local LifeSmart**, then delete the orphaned `lls_*` entities.

## Changelog

Release notes for every version are on the [Releases page](https://github.com/raphael1688dev/lifesmart_local_APP/releases).

## Contributing

Issues and pull requests are welcome at <https://github.com/raphael1688dev/lifesmart_local_APP>.

There are two test suites, run separately. CI runs both on Python 3.14, which is what Home Assistant requires.

`tests/` needs only pytest; Home Assistant is stubbed, so it runs in a second:

```bash
python3.14 -m venv .venv && .venv/bin/pip install pytest && .venv/bin/pytest tests/
```

`tests_ha/` runs the integration inside a real Home Assistant, using Home Assistant's own test package [pytest-homeassistant](https://github.com/home-assistant/core/tree/dev/packages/pytest-homeassistant), whose version matches the Home Assistant release it runs. The hub is simulated at the datagram level (`tests_ha/hub.py`), so the integration's own code builds, signs, sends and parses every message. CI fails if any line of `config_flow.py` is not covered, or if coverage of the whole integration is not above 95 %. Keep it in its own virtual environment: it is a pytest plugin that loads automatically, and `tests/` replaces Home Assistant with stubs.

```bash
python3.14 -m venv .venv-ha && .venv-ha/bin/pip install "pytest-homeassistant[bluetooth]==2026.12.4" pytest-cov
```

```bash
.venv-ha/bin/python -m pytest tests_ha -o asyncio_mode=auto -p no:respx --cov=custom_components/lifesmart --cov-config=tests_ha/coverage.ini
```

```bash
.venv-ha/bin/python -m coverage report --rcfile=tests_ha/coverage.ini --fail-under=95.5
```

The same environment type-checks the integration with Home Assistant's own strict settings (`mypy.ini`):

```bash
.venv-ha/bin/pip install mypy && .venv-ha/bin/python -m mypy custom_components/lifesmart
```

## License

MIT
