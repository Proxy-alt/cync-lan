"""The HAP Bridge profile (custom_components/cync_lan/hap_bridge.py).

Runs the profile through HAP Bridge's own test kit, which also checks the
result against HAP-python's service catalogue. HAP Bridge isn't a dependency
of this repo, so the module is skipped unless a checkout of
https://github.com/Proxy-alt/hap-bridge is at HAP_BRIDGE_PATH (default: a
sibling `hap-bridge` directory) and its dependencies (HAP-python) are
importable:

    HAP_BRIDGE_PATH=../hap-bridge PYTHONPATH=../hap-bridge/.venv/lib/python3.14/site-packages \\
        pytest tests/components/cync_lan/test_hap_bridge.py
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

from custom_components.cync_lan import hap_bridge as profile


def _load_kit():
    root = Path(os.environ.get("HAP_BRIDGE_PATH") or Path(__file__).parents[4] / "hap-bridge")
    components = root / "custom_components"
    if not (components / "hap_bridge").is_dir():
        pytest.skip(f"no hap-bridge checkout at {root}", allow_module_level=True)
    # As a top-level package: this repo's own custom_components/ would
    # otherwise have to share a namespace with the checkout's.
    sys.path.insert(0, str(components))
    try:
        return importlib.import_module("hap_bridge.testing")
    except ImportError as err:
        pytest.skip(f"hap-bridge is not importable: {err}", allow_module_level=True)


testing = _load_kit()


def _entities():
    """A wire-free switch as the integration registers it: a button event
    and the occupancy sensor of the same device."""
    return [
        testing.entry(
            "event.remote_button",
            platform="cync_lan",
            original_device_class="button",
            capabilities={"event_types": ["pressed"]},
        ),
        testing.entry(
            "binary_sensor.remote",
            platform="cync_lan",
            original_device_class="occupancy",
        ),
    ]


async def _describe(entities, hass=None):
    return await testing.async_describe(
        profile.async_describe_device, entities, hass=hass or testing.FakeHass()
    )


def test_declares_an_api_version_the_bridge_supports():
    from hap_bridge.api import API_VERSION

    assert profile.HAP_BRIDGE_API <= API_VERSION


async def test_wire_free_switch_is_one_programmable_switch():
    result = await _describe(_entities())

    result.assert_valid()
    assert len(result.accessories) == 1
    acc = result.accessory()
    assert acc.category == "PROGRAMMABLE_SWITCH"
    assert [s.type_name for s in acc.services] == ["StatelessProgrammableSwitch"]
    assert acc.services[0].primary


async def test_the_occupancy_sensor_is_not_also_exposed():
    result = await _describe(_entities())

    assert result.ctx.unclaimed() == []


async def test_only_single_press_is_offered():
    result = await _describe(_entities())

    char = result.service(result.accessory(), "StatelessProgrammableSwitch").chars[
        "ProgrammableSwitchEvent"
    ]
    assert char.valid_values == {"SinglePress": 0}


async def test_each_new_event_is_one_press():
    hass = testing.FakeHass()
    hass.states.set("event.remote_button", "2026-11-03T10:00:00+00:00", event_type="pressed")
    result = await _describe(_entities(), hass)
    get = result.service(result.accessory(), "StatelessProgrammableSwitch").chars[
        "ProgrammableSwitchEvent"
    ].get

    assert get() is None  # the event that was already there at startup
    hass.states.set("event.remote_button", "2026-11-03T10:05:00+00:00", event_type="pressed")
    assert get() == 0
    assert get() is None  # read again without a new event
    hass.states.set("event.remote_button", "2026-11-03T10:06:00+00:00", event_type="pressed")
    assert get() == 0


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_coming_back_from_unavailable_is_not_a_press(state):
    hass = testing.FakeHass()
    hass.states.set("event.remote_button", "2026-11-03T10:00:00+00:00")
    result = await _describe(_entities(), hass)
    get = result.service(result.accessory(), "StatelessProgrammableSwitch").chars[
        "ProgrammableSwitchEvent"
    ].get

    hass.states.set("event.remote_button", state)
    assert get() is None
    hass.states.set("event.remote_button", "2026-11-03T10:00:00+00:00")
    assert get() is None


async def test_other_devices_are_left_to_the_bridge():
    result = await _describe(
        [
            testing.entry("light.lamp", platform="cync_lan"),
            testing.entry(
                "binary_sensor.lamp_motion",
                platform="cync_lan",
                original_device_class="motion",
            ),
            testing.entry(
                "event.lamp_motion",
                platform="cync_lan",
                original_device_class="motion",
                capabilities={"event_types": ["motion_detected"]},
            ),
        ]
    )

    assert result.accessories == []
    assert len(result.ctx.unclaimed()) == 3


async def test_a_button_from_another_integration_is_left_alone():
    result = await _describe(
        [
            testing.entry(
                "event.other_button",
                platform="hue",
                original_device_class="button",
                capabilities={"event_types": ["initial_press"]},
            )
        ]
    )

    assert result.accessories == []


async def test_diagnostics_on_the_device_stay_with_the_bridge():
    result = await _describe(
        _entities()
        + [
            testing.entry(
                "binary_sensor.remote_ready",
                platform="cync_lan",
                original_device_class="connectivity",
                entity_category="diagnostic",
            )
        ]
    )

    assert [e.entity_id for e in result.ctx.unclaimed()] == ["binary_sensor.remote_ready"]
