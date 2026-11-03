"""HomeKit profile for HAP Bridge (https://github.com/Proxy-alt/hap-bridge).

HAP Bridge calls `async_describe_device` once per Cync LAN device when its
bridge starts. Nothing here imports HAP Bridge, so the file is inert when it
isn't installed. Whatever this profile leaves alone falls through to HAP
Bridge's own mapping, which already handles the rest of this integration:
lights (with color temperature and Adaptive Lighting), switches and outlets,
fans, scenes, motion sensors, and the Cync LAN Bridge's schedules. It skips
the diagnostic and config entities and the light-group members this
integration hides.

The one device it describes itself is the wire-free switch: a battery remote
that reports a press, not presence. Its entities are a `button` event entity
and an occupancy binary sensor; mapped one entity at a time that is a
sensor tile that never holds a value, with the presses missing (HAP Bridge
doesn't know the event type "pressed"). Here it is one programmable switch.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# `ctx` is HAP Bridge's HapContext. It isn't imported, so this file works (and
# type-checks) without HAP Bridge installed.
HapContext = Any

HAP_BRIDGE_API = 1

DOMAIN = "cync_lan"


def _presses(ctx: HapContext, event: str) -> Callable[[], int | None]:
    """A `get` that reports one single press per new event of `event`.

    An event entity's state is the timestamp of its last event, so a new
    event is a new timestamp. Comparing against the last real one keeps
    startup, and unavailable -> available, from counting as a press.
    """

    def stamp() -> str | None:
        state = ctx.state(event)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        return str(state.state)

    last = [stamp()]

    def get() -> int | None:
        now = stamp()
        if now is None or now == last[0]:
            return None
        last[0] = now
        return int(ctx.hap.ProgrammableSwitchEvent.SINGLE_PRESS)

    return get


async def async_describe_device(ctx: HapContext) -> None:
    event = ctx.entity(
        "event",
        device_class="button",
        predicate=lambda e: e.platform == DOMAIN and e.entity_category is None,
    )
    if event is None:
        return  # not a wire-free switch; leave it to HAP Bridge

    # The occupancy sensor is the same button press, seen as a flag.
    ctx.claim(
        *ctx.entities(
            "binary_sensor",
            predicate=lambda e: e.platform == DOMAIN and e.entity_category is None,
        )
    )

    hap = ctx.hap
    switch = ctx.accessory(category="PROGRAMMABLE_SWITCH").service(
        hap.Service.STATELESS_PROGRAMMABLE_SWITCH, primary=True
    )
    switch.char(
        hap.Char.PROGRAMMABLE_SWITCH_EVENT,
        watch=[event],
        get=_presses(ctx, event),
        valid_values={"SinglePress": int(hap.ProgrammableSwitchEvent.SINGLE_PRESS)},
    )
