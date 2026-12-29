"""LifeSmart API implementation."""
import asyncio
import ipaddress
import json
import socket
import time
import hashlib
import struct
import logging
from collections.abc import Callable
from typing import Any, Dict, List, Optional, Tuple, override
from .const import API_PORT, REMARK, CMD_GET, CMD_GET_REPLY, CMD_NOTIFY, CMD_SET

_LOGGER = logging.getLogger(__name__)

# D18 (R25): UDP drops a request now and then. Reads are safe to resend, so a
# GET gets one more attempt by default; SET commands do not, because some
# act on each delivery (doscene, IR keys, reboot, reset, upgrade). The few
# idempotent SETs that only read or set a fixed value opt in explicitly.
DEFAULT_GET_RETRIES = 1

# LI §5.2: groupsw / grouphw / grouprgbw scenes take args.type.
SCENE_TYPE_ON = 0x81
SCENE_TYPE_OFF = 0x80


# What a reply that is still code 101 after `send_command` means (R34).
REJECTED_TOKEN = "token"
REJECTED_CLOCK = "clock"


def _is_code_101(reply: Any) -> bool:
    return isinstance(reply, dict) and reply.get("code") == 101


def _hub_time(reply: Any) -> Optional[int]:
    """The hub's clock (epoch seconds) from a code-101 reply, if it sent one."""
    msg = reply.get("msg") if isinstance(reply, dict) else None
    ts = msg.get("ts") if isinstance(msg, dict) else None
    return ts if isinstance(ts, int) and not isinstance(ts, bool) else None


def rejection(reply: Any) -> Optional[str]:
    """Why the hub refused a request, for a reply returned by `send_command`.

    * None: the reply is not code 101.
    * REJECTED_TOKEN: code 101 with the hub's clock in it. `send_command` has
      already resent the request with that clock, so the timestamp was right
      and what the hub rejects is the signature: the token is wrong.
    * REJECTED_CLOCK: code 101 without a clock. Nothing could be corrected, so
      it cannot be told apart. Not seen on a real hub.

    Measured 2026-11-11 on a Smart Station (LSJZX1K) and a DEFED hub
    (LSDEFED), firmware 1.0.94p10: a wrong token gives code 101 with `ts`; a
    wrong *model* with the right token is accepted. The hub does not check
    the model, so only the token can be "wrong".
    """
    if not _is_code_101(reply):
        return None
    return REJECTED_TOKEN if _hub_time(reply) is not None else REJECTED_CLOCK


class LifeSmartAPI:
    def __init__(self, host: str, model: str, token: str, timeout: int = 5, local_port: int = 12346):
        self.host = host
        self.model = model
        self.token = token
        self.sequence = 1
        self.timeout = timeout
        self.local_port = local_port
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._protocol: Optional["_LifeSmartDatagramProtocol"] = None
        self._stopped = False
        self._address: Optional[str] = None  # see async_hub_address
        self._pending: Dict[int, asyncio.Future] = {}
        self._report_listeners: set[Callable[[Dict[str, Any]], None]] = set()
        self._state_listeners: Dict[Tuple[str, str], set[Callable[[Any], None]]] = {}
        self.ts_offset: int = 0

    def _create_signature(self, obj: str, args: Dict[str, Any], ts: int) -> str:
        """LI §3.2.1: obj, the args sorted by name, ts, model, token → MD5.

        R28 (2026-11-10): values are written the way the hub sees them in the
        JSON it receives, not with Python's str():
        * bool → `true` / `false`. str() gave `True` / `False`, which no hub
          can produce from JSON, so cfg:timezone (`summer`) and cfg:upgrade
          (`reboot`) could not verify.
        * nested objects are left out, like arrays ("If the args parameter is
          in array or list format, this parameter is not used during
          signature calculation"). str() gave `{'type': 128}` for doscene.
        The spec does not spell out either case. Booleans are confirmed on
        hardware (2026-11-11: cfg:timezone with `summer:false` answered code
        0 on a Smart Station and on a DEFED hub, firmware 1.0.94p10). Leaving
        out nested objects is not verified; the old form was certainly wrong.
        """
        sortable_items = []
        for k, v in args.items():
            if isinstance(v, (list, tuple, dict)):
                continue
            sortable_items.append((k, v))
        sorted_args = sorted(sortable_items)
        parts = [f"obj:{obj}"]
        for k, v in sorted_args:
            if isinstance(v, bool):
                v = "true" if v else "false"
            parts.append(f"{k}:{v}")
        parts.append(f"ts:{ts}")
        parts.append(f"model:{self.model}")
        parts.append(f"token:{self.token}")
        base_string = ",".join(parts)
        return hashlib.md5(base_string.encode()).hexdigest()

    def apply_ts_from_response(self, response: Dict[str, Any]) -> bool:
        """Take the hub's clock from a code-101 reply. False if it gave none."""
        hub_ts = _hub_time(response)
        if hub_ts is None:
            return False
        self.ts_offset = hub_ts - int(time.time())
        _LOGGER.debug("ts_offset set to %d seconds", self.ts_offset)
        return True

    def _create_message(self, obj: str, args: Dict[str, Any], pkg_type: int, msg_id: int) -> bytes:
        ts = int(time.time()) + self.ts_offset
        sign = self._create_signature(obj, args, ts)

        body = {
            "sys": {
                "ver": 1,
                "sign": sign,
                "model": self.model,
                "ts": ts
            },
            "id": msg_id,
            "obj": obj,
            "args": args
        }

        body_json = json.dumps(body).encode('utf-8')
        header = struct.pack('>2sHHI', 
                           REMARK.encode(),
                           0,
                           pkg_type,
                           len(body_json))

        return header + body_json

    async def async_hub_address(self, timeout: Optional[float] = None) -> str:
        """The hub's IP address, looked up if it was set up with a host name.

        `sendto` takes a host name too, but looks it up itself, in the event
        loop: all of Home Assistant stands still until the name server
        answers or gives up. The loop's own resolver works in a thread. The
        address is kept until the hub misses a reply (`_send_once`), so a hub
        that moved is found again.
        """
        if self._address is None:
            try:
                self._address = str(ipaddress.ip_address(self.host))
            except ValueError:
                async with asyncio.timeout(timeout or self.timeout):
                    found = await asyncio.get_running_loop().getaddrinfo(
                        self.host, API_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM
                    )
                self._address = str(found[0][4][0])
        return self._address

    async def async_start(self) -> None:
        self._stopped = False
        if self._transport is not None:
            return
        loop = asyncio.get_running_loop()
        protocol = _LifeSmartDatagramProtocol(self)
        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=("0.0.0.0", self.local_port),
        )
        self._transport = transport
        self._protocol = protocol
        if self.local_port == 0:
            sockname = transport.get_extra_info("sockname")
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                self.local_port = int(sockname[1])

    async def async_stop(self) -> None:
        """Close the socket. Requests still waiting for a reply are cancelled,
        and so is one made afterwards: it must not open the socket again, the
        next setup would find the port taken."""
        self._stopped = True
        if self._transport is None:
            return
        transport = self._transport
        self._transport = None
        self._protocol = None
        try:
            transport.close()
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.cancel()
            self._pending.clear()

    def register_report_listener(self, listener: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
        self._report_listeners.add(listener)
        def _unsub() -> None:
            self._report_listeners.discard(listener)
        return _unsub

    def register_state_listener(self, me: str, idx: str, listener: Callable[[Any], None]) -> Callable[[], None]:
        key = (me, idx)
        listeners = self._state_listeners.setdefault(key, set())
        listeners.add(listener)
        def _unsub() -> None:
            bucket = self._state_listeners.get(key)
            if not bucket:
                return
            bucket.discard(listener)
            if not bucket:
                self._state_listeners.pop(key, None)
        return _unsub

    async def send_command(
        self,
        obj: str,
        args: Dict[str, Any],
        pkg_type: int,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Send one request and wait for its reply.

        `retries` is how many more times to resend after a timeout; it
        defaults to DEFAULT_GET_RETRIES for CMD_GET and 0 otherwise. Each
        attempt uses a fresh message id, so a late reply to an abandoned
        attempt is ignored instead of being taken for the new one.
        """
        if retries is None:
            retries = DEFAULT_GET_RETRIES if pkg_type == CMD_GET else 0
        reply = await self._send_with_resend(obj, args, pkg_type, timeout, retries)
        # R34: code 101 means "timestamp more than five minutes off" (LI §3.2)
        # and, as seen on real hubs, "signature wrong". The reply carries the
        # hub's clock, so take it and ask once more: that settles the first
        # case, for every command and at any time, not only at setup. A
        # request answered with 101 was not carried out, so sending it again
        # is safe even for commands that must not be repeated. A second 101
        # is returned to the caller; see `rejection()`.
        if _is_code_101(reply) and self.apply_ts_from_response(reply):
            _LOGGER.debug("Hub answered %s with code 101; resending with its clock", obj)
            reply = await self._send_with_resend(obj, args, pkg_type, timeout, retries)
        return reply

    async def _send_with_resend(
        self, obj: str, args: Dict[str, Any], pkg_type: int,
        timeout: Optional[float], retries: int,
    ) -> Dict[str, Any]:
        attempt = 0
        while True:
            try:
                return await self._send_once(obj, args, pkg_type, timeout)
            except asyncio.TimeoutError:
                if attempt >= retries:
                    raise
                attempt += 1
                _LOGGER.debug("No reply to %s, resending (%d/%d)", obj, attempt, retries)

    async def _send_once(
        self, obj: str, args: Dict[str, Any], pkg_type: int, timeout: Optional[float]
    ) -> Dict[str, Any]:
        wait = timeout or self.timeout
        # Before anything else, because it can take a while: `async_stop` may
        # be called meanwhile.
        address = await self.async_hub_address(wait)
        if self._stopped:
            raise asyncio.CancelledError("The connection to the hub was closed")
        await self.async_start()
        if self._transport is None or self._protocol is None:
            raise RuntimeError("UDP transport not started")

        msg_id = self.sequence
        self.sequence += 1
        message = self._create_message(obj, args, pkg_type, msg_id)

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[msg_id] = fut
        try:
            self._protocol.send_error = None
            self._transport.sendto(message, (address, API_PORT))
            if (error := self._protocol.send_error) is not None:
                raise error
            response: Dict[str, Any] = await asyncio.wait_for(fut, timeout=wait)
            return response
        except TimeoutError:
            self._address = None
            raise
        finally:
            self._pending.pop(msg_id, None)

    async def discover_devices(self) -> Dict[str, Any]:
        # 移除錯誤的 hardcode ID，改為標準空請求
        args: Dict[str, Any] = {}
        # args = {"me": "2d02"}
        return await self.send_command("eps", args, 1)

    async def get_remote_list(self) -> Optional[List[Dict[str, Any]]]:
        """The IR remotes the hub has, as `{"remote": …, "keys": …}` each.

        None: the hub refused the list, which says nothing about what is on
        it. `keys` is None for a remote whose keys got no answer; a remote
        whose keys the hub refuses is left out. No answer to the list itself
        raises, as any request does.
        """
        args = {
            "cmd": "getlist"
        }
        # A read, despite pkg_type SET — safe to resend (D18).
        response = await self.send_command("spotremote", args, CMD_SET, retries=1)
        if response.get("code") != 0:
            _LOGGER.debug("The hub refused its list of IR remotes: %s", response)
            return None

        remote_list = response.get("msg")
        out: List[Dict[str, Any]] = []
        for remote in remote_list if isinstance(remote_list, list) else []:
            if not isinstance(remote, dict) or not isinstance(remote.get("id"), str):
                continue
            try:
                keys = await self.get_remote_keys(remote["id"])
            except OSError as err:  # no answer (TimeoutError), or not sent
                _LOGGER.debug("Could not read the keys of remote %s: %r", remote["id"], err)
                out.append({"remote": remote, "keys": None})
                continue
            if keys.get("code") == 0 and "msg" in keys:
                out.append({"remote": remote, "keys": keys["msg"]})
        return out

    async def configure_event_service(self, host: str, port: int) -> Dict[str, Any]:
        # Idempotent: re-subscribing the same host/port is harmless (D18).
        args = {"cfg": "notify", "host": host, "port": port}
        return await self.send_command("config", args, CMD_SET, retries=1)

    async def get_hub_version(self) -> Dict[str, Any]:
        """LI §3.3.10 cfg:getver — returns ver / osver / mgatype."""
        return await self.send_command("config", {"cfg": "getver"}, CMD_SET, retries=1)

    async def reboot_hub(self) -> Dict[str, Any]:
        """LI §3.3.10 cfg:reboot — hub executes immediately, ack-then-restart."""
        return await self.send_command("config", {"cfg": "reboot"}, CMD_SET)

    async def get_hub_timezone(self) -> Dict[str, Any]:
        """LI §3.3.10 / OD §2.3.1 cfg:timezone without arguments — reads the
        current `timezone` ([-12, 12]) and `summer` (DST) back."""
        return await self.send_command("config", {"cfg": "timezone"}, CMD_SET, retries=1)

    async def set_hub_timezone(self, timezone: int, summer: bool) -> Dict[str, Any]:
        """LI §3.3.10 / OD §2.3.1 cfg:timezone. Idempotent (sets fixed values)."""
        args = {"cfg": "timezone", "timezone": timezone, "summer": summer}
        return await self.send_command("config", args, CMD_SET, retries=1)

    async def set_device_name(self, name: str, me: Optional[str] = None) -> Dict[str, Any]:
        """LI §3.3.10 cfg:devname — renames the hub, or sub-device `me`."""
        args: Dict[str, Any] = {"cfg": "devname", "name": name}
        if me is not None:
            args["me"] = me
        return await self.send_command("config", args, CMD_SET, retries=1)

    async def upgrade_hub(self, reboot: bool) -> Dict[str, Any]:
        """LI §3.3.10 cfg:upgrade — downloads the latest official package from
        LifeSmart's server; with `reboot` the hub restarts once downloaded.
        The `url` / `info` options for other packages are not exposed."""
        args: Dict[str, Any] = {"cfg": "upgrade"}
        if reboot:
            args["reboot"] = True
        return await self.send_command("config", args, CMD_SET)

    async def factory_reset_hub(self) -> Dict[str, Any]:
        """LI §3.3.10 cfg:reset — restores factory settings and restarts."""
        return await self.send_command("config", {"cfg": "reset"}, CMD_SET)

    async def get_scene_list(self) -> Dict[str, Any]:
        """LI §3.3.5 obj=scene GET — returns list of {id, name, desc, cls}."""
        return await self.send_command("scene", {}, 1)  # CMD_GET = 1

    async def trigger_scene(self, scene_id: str, scene_type: int = 128) -> Dict[str, Any]:
        """LI §3.3.6 obj=doscene SET — fires a scene by AI... id.

        Spec example (L1067-1097) passes args.args.type=128. For cls=scene /
        groupirc the spec text marks parameters as N/A, but firmware seems to
        require the nested args envelope — we replicate the example shape
        (D2, unverified on hardware). Group scenes (LI §5.2 groupsw /
        grouphw / grouprgbw) pass SCENE_TYPE_ON / SCENE_TYPE_OFF.
        """
        return await self.send_command(
            "doscene",
            {"id": scene_id, "args": {"type": scene_type}},
            CMD_SET,
        )

    async def get_remote_keys(self, remote_id: str) -> Dict[str, Any]:
        """Retrieve IR remote keys for a specific device."""
        args = {
            "id": remote_id,
            "cmd": "getkeys"
        }
        return await self.send_command("spotremote", args, CMD_SET, retries=1)

    async def send_remote_key(self, remote_id: str, key: str) -> Dict[str, Any]:
        """Send IR remote key command."""
        args = {
            "id": remote_id,
            "cmd": "sendkey",
            "key": key
        }
        # Never resent: a key such as volume-up acts on every delivery.
        return await self.send_command("spotremote", args, CMD_SET)

    def _handle_datagram(self, data: bytes) -> None:
        if len(data) < 10:
            return
        try:
            remark, _, pkg_type, pkg_size = struct.unpack(">2sHHI", data[:10])
            if remark.decode(errors="ignore") != REMARK:
                return
            body = data[10:10 + pkg_size]
            message = json.loads(body.decode("utf-8"))
        except (struct.error, UnicodeDecodeError, json.JSONDecodeError) as err:
            _LOGGER.debug("Failed to parse UDP datagram: %s", err)
            return
        if not isinstance(message, dict):
            _LOGGER.debug("Ignoring a UDP datagram that is not a message: %s", message)
            return

        # R28: a NOTIFY carries its own `id`, the event id (LI §4.1). Matching
        # it against pending requests handed the event to whichever request
        # shared that number and dropped the event itself.
        msg_id = message.get("id")
        if isinstance(msg_id, int) and pkg_type != CMD_NOTIFY:
            fut = self._pending.get(msg_id)
            if fut is not None and not fut.done():
                fut.set_result(message)
                return

        # Unmatched GET-REPLY packets are still handed on, as before R28.
        if pkg_type in (CMD_GET_REPLY, CMD_NOTIFY):
            for listener in tuple(self._report_listeners):
                try:
                    listener(message)
                except Exception as err:  # noqa: BLE001 — listener isolation
                    # Intentional broad catch: one bad listener must not break
                    # the dispatch loop or kill subsequent listeners.
                    _LOGGER.debug("Report listener failed: %s", err)

        for me, idx, val in _extract_state_changes(message):
            bucket = self._state_listeners.get((me, idx))
            if not bucket:
                continue
            for listener in tuple(bucket):
                try:
                    listener(val)
                except Exception as err:  # noqa: BLE001 — listener isolation
                    # Same reasoning as report listeners above.
                    _LOGGER.debug("State listener failed: %s", err)


def _extract_state_changes(message: Dict[str, Any]) -> list[tuple[str, str, Any]]:
    out: list[tuple[str, str, Any]] = []

    msg = message.get("msg")
    if isinstance(msg, dict):
        me = msg.get("me")
        idx = msg.get("idx")
        if isinstance(me, str) and isinstance(idx, str):
            data = msg.get("data")
            if isinstance(data, dict) and isinstance(data.get("v"), (int, float)):
                out.append((me, idx, data["v"]))
            else:
                val = msg.get("val")
                if isinstance(val, (int, float)):
                    out.append((me, idx, val))

    chg = message.get("chg")
    if isinstance(chg, list):
        for change in chg:
            if not isinstance(change, dict):
                continue
            me = change.get("me")
            if not isinstance(me, str):
                continue
            for k, v in change.items():
                if k in ("me", "agt", "agtid", "devtype", "fulltype"):
                    continue
                if isinstance(v, dict) and isinstance(v.get("v"), (int, float)):
                    out.append((me, str(k), v["v"]))
                elif k == "stat" and isinstance(v, (int, float)):
                    # Device-level connectivity status (LI §4 / §6.1).
                    # Dispatched as virtual idx "stat" for binary_sensor consumers.
                    out.append((me, "stat", v))

    return out


def _extract_membership_changes(message: Dict[str, Any]) -> Tuple[set[str], set[str]]:
    """Return the sub-device ids a NOTIFY reports as added and as deleted.

    LI §4.1 lists `add` and `del` next to `chg`, each carrying `devtype` and
    `me` (`add` also `name` / `stat`), but gives no JSON example. `chg` is a
    list of objects at the top level of the message, so `add` / `del` are
    read the same way, accepting a single object too, at the top level or
    under `msg`. Unverified on hardware (D6): an unexpected shape yields
    nothing, so it can only miss an event, not invent one.
    """
    found: Dict[str, set[str]] = {"add": set(), "del": set()}
    containers = [message]
    if isinstance(message.get("msg"), dict):
        containers.append(message["msg"])
    for container in containers:
        for key, ids in found.items():
            items = container.get(key)
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("me"), str):
                    ids.add(item["me"])
    return found["add"], found["del"]


class _LifeSmartDatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, api: LifeSmartAPI) -> None:
        self._api = api
        self.send_error: Optional[Exception] = None

    @override
    def datagram_received(self, data: bytes, addr: Tuple[str | Any, int]) -> None:
        self._api._handle_datagram(data)

    @override
    def error_received(self, exc: Exception) -> None:
        """A datagram could not be sent (no route, no permission, …).

        asyncio does not raise from `sendto`: it calls this, before `sendto`
        returns. `_send_once` looks here, so that such a request fails at
        once and with its reason instead of waiting for a reply.
        """
        self.send_error = exc
