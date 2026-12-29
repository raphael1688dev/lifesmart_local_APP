"""commands.py: a command the hub did not carry out is an error with a reason
(quality scale `action-exceptions`), and api.py's part in it."""
import asyncio
import json
import struct

import pytest

import lifesmart
from lifesmart.api import LifeSmartAPI
from lifesmart.commands import HubDidNotAnswer, HubRefused, async_command
from lifesmart.const import API_PORT, CMD_GET, CMD_SET

HomeAssistantError = lifesmart.HomeAssistantError


async def _reply(value):
    if isinstance(value, BaseException):
        raise value
    return value


# --- commands.py ----------------------------------------------------------------

def test_an_accepted_command():
    assert asyncio.run(async_command(_reply({"code": 0}), "x")) is None


@pytest.mark.parametrize("reply", [{"code": 10004, "msg": "busy"}, {}, None, "garbage"])
def test_a_refused_command(reply):
    with pytest.raises(HubRefused) as caught:
        asyncio.run(async_command(_reply(reply), "the command to open cover.x"))
    assert str(caught.value) == f"The hub rejected the command to open cover.x: {reply}"


@pytest.mark.parametrize(("error", "kind", "message"), [
    (TimeoutError(), HubDidNotAnswer, "The hub did not answer cfg:reboot"),
    (OSError("network down"), HomeAssistantError, "Could not send cfg:reboot to the hub: network down"),
])
def test_a_command_without_a_reply(error, kind, message):
    """TimeoutError has no text of its own, and is an OSError as well."""
    with pytest.raises(HomeAssistantError) as caught:
        asyncio.run(async_command(_reply(error), "cfg:reboot"))
    assert type(caught.value) is kind
    assert str(caught.value) == message


def test_a_connection_closed_meanwhile_is_an_error_not_a_cancellation():
    """`api.async_stop` cancels the requests still waiting. For the action
    that waits, that is a failed command: a CancelledError would end the
    automation without a word."""
    async def run():
        waiting = asyncio.get_running_loop().create_future()

        async def request():
            return await waiting
        task = asyncio.create_task(async_command(request(), "x"))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(HomeAssistantError, match="closed before it answered x"):
            await task
    asyncio.run(run())


def test_a_cancelled_caller_stays_cancelled():
    async def run():
        task = asyncio.create_task(async_command(asyncio.sleep(60), "x"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())


# --- api.py: sending ------------------------------------------------------------

class _Transport:
    """asyncio's datagram transport: a socket error is handed to the protocol
    while `sendto` runs, never raised."""

    def __init__(self, protocol, error=None):
        self.protocol = protocol
        self.error = error
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append(addr)
        if self.error is not None:
            self.protocol.error_received(self.error)
            return
        _, _, _, size = struct.unpack(">2sHHI", data[:10])
        body = json.dumps({"id": json.loads(data[10:10 + size])["id"], "code": 0}).encode()
        reply = struct.pack(">2sHHI", b"JL", 0, 2, len(body)) + body
        asyncio.get_running_loop().call_soon(self.protocol.datagram_received, reply, addr)

    def close(self):
        pass


def _api(host="192.168.1.50", error=None):
    from lifesmart.api import _LifeSmartDatagramProtocol

    api = LifeSmartAPI(host, "m", "t", timeout=0.05)
    api._protocol = _LifeSmartDatagramProtocol(api)
    api._transport = _Transport(api._protocol, error)
    return api


def test_a_datagram_that_cannot_be_sent_fails_at_once():
    """It used to be written to the debug log, and the request waited for a
    reply that could not come."""
    api = _api(error=OSError("network down"))
    with pytest.raises(OSError, match="network down"):
        asyncio.run(api.send_command("ep", {}, CMD_GET))
    assert len(api._transport.sent) == 1   # not resent: only a missing reply is
    api._transport.error = None
    assert asyncio.run(api.send_command("ep", {}, CMD_GET))["code"] == 0


def test_a_stopped_api_does_not_open_its_socket_again():
    """An entity's request that comes after the unload took the port, and
    the next setup found it in use."""
    async def run():
        api = _api()

        async def reopened(*_args, **_kwargs):
            raise AssertionError("opened the socket again")
        await api.async_stop()
        asyncio.get_running_loop().create_datagram_endpoint = reopened
        with pytest.raises(asyncio.CancelledError):
            await api.send_command("ep", {}, CMD_SET)
    asyncio.run(run())


# --- api.py: a hub set up with its host name ----------------------------------------

def _with_dns(api, answers):
    """Run requests with a name server that gives `answers`, one per lookup."""
    lookups = []

    async def getaddrinfo(host, port, **_kwargs):
        lookups.append((host, port))
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            await asyncio.sleep(60)
        return [(2, 2, 17, "", (answer, port))]

    async def run(count):
        asyncio.get_running_loop().getaddrinfo = getaddrinfo
        results = []
        for _ in range(count):
            try:
                results.append((await api.send_command("ep", {}, CMD_SET))["code"])
            except OSError as err:
                results.append(type(err))
        return results
    return lookups, run


def test_a_host_name_is_looked_up_once_and_the_address_used():
    api = _api("lifesmart-hub.lan")
    lookups, run = _with_dns(api, ["192.168.1.50"])
    assert asyncio.run(run(3)) == [0, 0, 0]
    assert lookups == [("lifesmart-hub.lan", API_PORT)]
    # An address goes to the socket, never the name: `sendto` would look the
    # name up itself and hold up all of Home Assistant.
    assert api._transport.sent == [("192.168.1.50", API_PORT)] * 3


def test_a_hub_that_moved_is_found_again_after_a_missed_reply():
    api = _api("lifesmart-hub.lan")
    lookups, run = _with_dns(api, ["192.168.1.50", "192.168.1.60"])
    answer = api._transport.sendto

    def only_the_new_one_answers(data, addr):
        if addr[0] == "192.168.1.60":
            answer(data, addr)
    api._transport.sendto = only_the_new_one_answers
    assert asyncio.run(run(2)) == [TimeoutError, 0]
    assert len(lookups) == 2


def test_a_name_server_that_says_no_or_nothing():
    api = _api("lifesmart-hub.lan")
    _, run = _with_dns(api, [OSError("not known"), None, "192.168.1.50"])
    assert asyncio.run(run(3)) == [OSError, TimeoutError, 0]
    assert api._transport.sent == [("192.168.1.50", API_PORT)]


def test_an_address_is_not_looked_up():
    api = _api()
    lookups, run = _with_dns(api, [])
    assert asyncio.run(run(1)) == [0] and lookups == []


# --- __init__.py: this machine's own address --------------------------------------------

def test_the_local_address_for_a_hub():
    """Loopback stands in for the hub; nothing is sent."""
    assert lifesmart._get_local_ip_for_target("127.0.0.1") == "127.0.0.1"
