"""Whether the hub carried out a command (quality scale `action-exceptions`).

Every command a user or an automation gives ends in one of two ways: the hub
accepted it (LI §3.2: code 0), or the action fails and says why. The platforms
used to write a failure to the log and return, so Home Assistant reported a
command that never happened as done, and automations carried on.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

from homeassistant.exceptions import HomeAssistantError


class HubDidNotAnswer(HomeAssistantError):
    """The command was sent and no reply came.

    Not proof that nothing happened: the reply may be what got lost.
    """


class HubRefused(HomeAssistantError):
    """The hub answered with something other than code 0."""


def raise_unless_ok(reply: Any, command: str) -> None:
    if not isinstance(reply, dict) or reply.get("code") != 0:
        raise HubRefused(f"The hub rejected {command}: {reply}")


async def async_command(request: Awaitable[Any], command: str) -> None:
    """Wait for the reply to a command; raise unless the hub accepted it.

    `command` completes the message: "The hub did not answer <command>".
    """
    try:
        reply = await request
    except TimeoutError as err:  # before OSError, which it is a subclass of
        raise HubDidNotAnswer(f"The hub did not answer {command}") from err
    except OSError as err:
        raise HomeAssistantError(f"Could not send {command} to the hub: {err}") from err
    except asyncio.CancelledError as err:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise  # the caller itself is being cancelled
        # `api.async_stop` cancels the requests still waiting, for example
        # when the integration is reloaded.
        raise HomeAssistantError(
            f"The connection to the hub was closed before it answered {command}"
        ) from err
    raise_unless_ok(reply, command)
