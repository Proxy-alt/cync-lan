"""Tests for custom_components/cync_lan/__init__.py setup/unload flow."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.cync_lan.const import (
    CONF_ACCOUNT_PASSWORD,
    CONF_ACCOUNT_USERNAME,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

DOMAIN = "cync_lan"


def _make_entry(**options):
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={CONF_ACCOUNT_USERNAME: "user@example.com", CONF_ACCOUNT_PASSWORD: "x"},
        options=options or {"local_port": 23779, "export_refresh_interval": 0},
    )


def _mock_server(running_after_start=True):
    server = MagicMock()
    server.running = False
    server.node_devices = {}
    server.host = "0.0.0.0"
    server.port = 23779

    async def _start():
        server.running = running_after_start

    server.start = AsyncMock(side_effect=_start)
    server.stop = AsyncMock()
    return server


@pytest.fixture(autouse=True)
def _fast_bind_poll():
    """Shrink the bind-wait loop so tests don't burn the real timeout."""
    with (
        patch("custom_components.cync_lan._BIND_POLL_INTERVAL", 0.001),
        patch("custom_components.cync_lan._BIND_TIMEOUT", 0.05),
    ):
        yield


async def test_setup_entry_no_config_file_raises_not_ready(hass, tmp_path):
    entry = _make_entry()
    entry.add_to_hass(hass)
    with patch(
        "cync_lan.const.CYNC_CONFIG_FILE_PATH", str(tmp_path / "does_not_exist.yaml")
    ):
        with pytest.raises(ConfigEntryNotReady):
            from custom_components.cync_lan import async_setup_entry

            await async_setup_entry(hass, entry)


async def test_setup_entry_success(hass, tmp_path):
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data.ncync_server is server
    server.start.assert_awaited_once()


async def test_setup_entry_wires_unknown_device_callback_to_immediate_refresh(
    hass, tmp_path
):
    """dynamic-devices (gold): a confirmed-new device (via
    bridge.report_unknown_device_id crossing its threshold) should trigger
    the same refresh-and-reload-if-changed logic the periodic timer uses,
    not a separate/parallel code path."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.cync_lan._refresh_export_and_reload_if_changed",
            new=AsyncMock(),
        ) as mock_refresh,
    ):
        from custom_components.cync_lan import async_setup_entry

        await async_setup_entry(hass, entry)

        bridge = entry.runtime_data.bridge
        for _ in range(bridge.UNKNOWN_DEVICE_SEEN_THRESHOLD):
            bridge.report_unknown_device_id(99)
        await hass.async_block_till_done()

    mock_refresh.assert_awaited_once_with(hass, entry, cfg_file)


async def test_setup_entry_bind_timeout_raises_not_ready(hass, tmp_path):
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=False)  # never binds
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
    ):
        from custom_components.cync_lan import async_setup_entry

        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)


async def test_unload_entry_stops_server_and_platforms(hass, tmp_path):
    from custom_components.cync_lan import CyncLanRuntimeData
    from custom_components.cync_lan.bridge import CyncLanBridge

    entry = _make_entry()
    entry.add_to_hass(hass)
    server = _mock_server()
    server.start = AsyncMock()  # already "started" - task below just resolves
    task = hass.async_create_task(server.start())
    await hass.async_block_till_done()

    entry.runtime_data = CyncLanRuntimeData(
        bridge=CyncLanBridge(hass, entry.entry_id),
        ncync_server=server,
        server_task=task,
    )

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
        new=AsyncMock(return_value=True),
    ):
        from custom_components.cync_lan import async_unload_entry

        result = await async_unload_entry(hass, entry)

    assert result is True
    server.stop.assert_awaited_once()


async def test_no_devices_check_creates_issue_when_nothing_connected(hass):
    """repair-issues (gold)."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.cync_lan import _check_and_report_no_devices

    entry = _make_entry()
    entry.add_to_hass(hass)
    server = _mock_server()
    server.tcp_connections = {}  # nothing connected

    await _check_and_report_no_devices(hass, entry, server)

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"no_devices_connected_{entry.entry_id}"
    )
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.is_fixable is False


async def test_no_devices_check_clears_issue_once_a_device_connects(hass):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.cync_lan import _check_and_report_no_devices

    entry = _make_entry()
    entry.add_to_hass(hass)
    server = _mock_server()
    server.tcp_connections = {}

    await _check_and_report_no_devices(hass, entry, server)
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"no_devices_connected_{entry.entry_id}"
    )

    server.tcp_connections = {"192.168.1.50": MagicMock()}
    await _check_and_report_no_devices(hass, entry, server)
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"no_devices_connected_{entry.entry_id}"
        )
        is None
    )


async def test_unload_entry_clears_no_devices_issue(hass, tmp_path):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.cync_lan import (
        CyncLanRuntimeData,
        _check_and_report_no_devices,
        async_unload_entry,
    )
    from custom_components.cync_lan.bridge import CyncLanBridge

    entry = _make_entry()
    entry.add_to_hass(hass)
    server = _mock_server()
    server.start = AsyncMock()
    server.tcp_connections = {}
    task = hass.async_create_task(server.start())
    await hass.async_block_till_done()

    entry.runtime_data = CyncLanRuntimeData(
        bridge=CyncLanBridge(hass, entry.entry_id),
        ncync_server=server,
        server_task=task,
    )
    await _check_and_report_no_devices(hass, entry, server)
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"no_devices_connected_{entry.entry_id}"
    )

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
        new=AsyncMock(return_value=True),
    ):
        await async_unload_entry(hass, entry)

    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"no_devices_connected_{entry.entry_id}"
        )
        is None
    )


async def test_setup_entry_schedules_no_devices_check(hass, tmp_path):
    """Confirm setup wires the scheduled check up at all (the check logic
    itself is covered directly above; this just verifies the call_later
    registration and that it's cancellable on unload)."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        await async_setup_entry(hass, entry)

    assert entry.runtime_data.unsub_no_devices_check is not None


def _register_device(hass, entry, dev_id: int):
    from homeassistant.helpers import device_registry as dr

    device_reg = dr.async_get(hass)
    return device_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_{dev_id}")},
        name=f"Device {dev_id}",
    )


async def test_refresh_no_mtime_change_does_nothing(hass, tmp_path):
    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    entry.runtime_data.ncync_server.node_devices = {1: MagicMock()}

    with (
        patch("cync_lan.cloud_api.CyncCloudAPI") as mock_api_cls,
        patch(
            "homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()
        ) as mock_reload,
    ):
        # 0.11.0: the integration asks for the shared client by name.
        mock_api_cls.shared.return_value = mock_api_cls.return_value
        mock_api_cls.return_value.check_token = AsyncMock(return_value=True)
        mock_api_cls.return_value.export_config_file = AsyncMock(return_value=True)
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

    mock_reload.assert_not_called()


async def test_refresh_removed_device_deletes_from_registry_without_reload(
    hass, tmp_path
):
    """stale-devices (gold): removal alone doesn't need a reload."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    entry.runtime_data.ncync_server.node_devices = {1: MagicMock(), 2: MagicMock()}

    device = _register_device(hass, entry, 2)
    assert dr.async_get(hass).async_get(device.id) is not None

    async def _touch_mtime():
        cfg_file.write_text("devices: {1: {}}")  # different content -> new mtime
        return True

    with (
        patch("cync_lan.cloud_api.CyncCloudAPI") as mock_api_cls,
        patch(
            "cync_lan.utils.parse_config", new=AsyncMock(return_value={1: MagicMock()})
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()
        ) as mock_reload,
    ):
        # 0.11.0: the integration asks for the shared client by name.
        mock_api_cls.shared.return_value = mock_api_cls.return_value
        mock_api_cls.return_value.check_token = AsyncMock(return_value=True)
        mock_api_cls.return_value.export_config_file = AsyncMock(
            side_effect=_touch_mtime
        )
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

    mock_reload.assert_not_called()
    assert dr.async_get(hass).async_get(device.id) is None


async def test_refresh_added_device_triggers_reload(hass, tmp_path):
    """dynamic-devices (gold): additions still need a reload - see
    quality_scale.yaml for why incremental add isn't implemented yet."""
    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    entry.runtime_data.ncync_server.node_devices = {1: MagicMock()}

    async def _touch_mtime():
        cfg_file.write_text("devices: {1: {}, 2: {}}")
        return True

    with (
        patch("cync_lan.cloud_api.CyncCloudAPI") as mock_api_cls,
        patch(
            "cync_lan.utils.parse_config",
            new=AsyncMock(return_value={1: MagicMock(), 2: MagicMock()}),
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()
        ) as mock_reload,
    ):
        # 0.11.0: the integration asks for the shared client by name.
        mock_api_cls.shared.return_value = mock_api_cls.return_value
        mock_api_cls.return_value.check_token = AsyncMock(return_value=True)
        mock_api_cls.return_value.export_config_file = AsyncMock(
            side_effect=_touch_mtime
        )
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

    mock_reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize(
    ("token_ok", "export_ok", "needs_reauth"),
    [
        (True, True, False),  # "succeeded", but the file has no devices
        (True, False, False),
        (True, False, True),
        (False, False, True),
        (False, False, False),
    ],
    ids=["empty-export", "outage", "rejected", "no-token", "refresh-timeout"],
)
async def test_refresh_never_removes_every_device(
    hass, tmp_path, token_ok, export_ok, needs_reauth
):
    """An expired token once emptied the config, and every device was deleted
    with no reauth prompt (#67)."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {1: {}}")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    entry.runtime_data.ncync_server.node_devices = {1: MagicMock()}
    device = _register_device(hass, entry, 1)

    async def _empty_the_file():
        cfg_file.write_text("devices: {}  # emptied")
        os.utime(cfg_file, (1, 1))  # certain to differ, whatever the clock does
        return export_ok

    with (
        patch("cync_lan.cloud_api.CyncCloudAPI") as mock_api_cls,
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch.object(entry, "async_start_reauth") as mock_reauth,
    ):
        api = mock_api_cls.shared.return_value
        api.check_token = AsyncMock(return_value=token_ok)
        api.export_config_file = AsyncMock(side_effect=_empty_the_file)
        api.needs_reauth = needs_reauth
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

    assert dr.async_get(hass).async_get(device.id) is not None
    assert mock_reauth.called is needs_reauth


async def test_refresh_swallows_exceptions(hass, tmp_path):
    """A failed background refresh must not crash HA."""
    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    cfg_file = tmp_path / "cync_mesh.yaml"
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()

    # Patch shared() rather than the class: a side_effect on the constructor
    # no longer reaches the integration, which asks for the process-wide
    # client instead of building one.
    with patch(
        "cync_lan.cloud_api.CyncCloudAPI.shared",
        side_effect=RuntimeError("cloud unreachable"),
    ):
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)  # no raise


async def test_setup_entry_parses_groups_even_when_light_groups_disabled(
    hass, tmp_path
):
    """parse_groups() is NOT gated behind CONF_ENABLE_LIGHT_GROUPS - that
    option only controls whether light.py creates group *entities*. Group
    data itself (device_ids, and now also per-group motion-sensor
    schedules - see docs/cync_automations.md) must populate
    runtime_data.groups regardless, since binary_sensor.py's motion
    sensors read schedule data from it independently of that option."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()  # enable_light_groups not in options -> default False
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    fake_groups = {1: {"name": "Kitchen", "device_ids": [1], "is_subgroup": False}}
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "cync_lan.utils.parse_groups", new=AsyncMock(return_value=fake_groups)
        ) as mock_parse_groups,
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        await async_setup_entry(hass, entry)

    mock_parse_groups.assert_awaited_once()
    assert entry.runtime_data.groups == fake_groups


async def test_setup_entry_parses_scenes_and_schedules(hass, tmp_path):
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    fake_scenes = {3: {"name": "Movie Night"}}
    fake_schedules = {7: {"name": "Morning", "scene_id": 3, "enabled": True}}
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch("cync_lan.utils.parse_scenes", new=AsyncMock(return_value=fake_scenes)),
        patch(
            "cync_lan.utils.parse_schedules", new=AsyncMock(return_value=fake_schedules)
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        await async_setup_entry(hass, entry)

    assert entry.runtime_data.scenes == fake_scenes
    assert entry.runtime_data.schedules == fake_schedules


async def test_setup_entry_scene_parse_failure_does_not_block_setup(hass, tmp_path):
    """Scenes are optional - a failure parsing them must not prevent the
    rest of setup from succeeding."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "cync_lan.utils.parse_scenes",
            new=AsyncMock(side_effect=RuntimeError("bad yaml")),
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data.scenes == {}


async def test_setup_entry_schedule_parse_failure_does_not_block_setup(hass, tmp_path):
    """Schedules are optional - a failure parsing them must not prevent the
    rest of setup from succeeding."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry()
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "cync_lan.utils.parse_schedules",
            new=AsyncMock(side_effect=RuntimeError("bad yaml")),
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data.schedules == {}


async def test_setup_entry_parses_groups_when_enabled(hass, tmp_path):
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry(
        local_port=23779, export_refresh_interval=0, enable_light_groups=True
    )
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    fake_groups = {32770: {"name": "Kitchen", "device_ids": [1], "is_subgroup": False}}
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch("cync_lan.utils.parse_groups", new=AsyncMock(return_value=fake_groups)),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        await async_setup_entry(hass, entry)

    assert entry.runtime_data.groups == fake_groups


async def test_setup_entry_group_parse_failure_does_not_block_setup(hass, tmp_path):
    """Groups are optional - a failure parsing them must not prevent the
    rest of setup (the TCP listener, platforms, etc.) from succeeding."""
    cfg_file = tmp_path / "cync_mesh.yaml"
    cfg_file.write_text("devices: {}")
    entry = _make_entry(
        local_port=23779, export_refresh_interval=0, enable_light_groups=True
    )
    entry.add_to_hass(hass)

    server = _mock_server(running_after_start=True)
    with (
        patch("cync_lan.const.CYNC_CONFIG_FILE_PATH", str(cfg_file)),
        patch("cync_lan.server.nCyncServer", return_value=server),
        patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})),
        patch(
            "cync_lan.utils.parse_groups",
            new=AsyncMock(side_effect=RuntimeError("bad yaml")),
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            new=AsyncMock(return_value=True),
        ),
    ):
        from custom_components.cync_lan import async_setup_entry

        result = await async_setup_entry(hass, entry)

    assert result is True
    assert entry.runtime_data.groups == {}


def _plug(*sub_ids):
    from cync_lan.devices import CyncDevice
    from cync_lan.structs import EntityState

    return CyncDevice(
        dev_id=29,
        dev_type=67,
        name="Outdoor Plug",
        entities={
            i: EntityState(dev_id=29, sub_id=i, name=f"Outlet {i}") for i in sub_ids
        },
    )


@pytest.mark.parametrize(
    ("running", "exported", "reloads"),
    [((800,), (1, 2), True), ((1, 2), (1, 2), False), ((0, 1, 2), (1, 2), False)],
    ids=["outlets-split", "unchanged", "extra-endpoint-while-running"],
)
async def test_refresh_reloads_when_a_known_device_gains_outlets(
    hass, tmp_path, running, exported, reloads
):
    from custom_components.cync_lan import _refresh_export_and_reload_if_changed

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    entry.runtime_data.ncync_server.node_devices = {29: _plug(*running)}

    with (
        patch(
            "custom_components.cync_lan.refresh_cloud_export",
            new=AsyncMock(return_value=True),
        ),
        patch("custom_components.cync_lan._config_mtime", side_effect=[1, 2]),
        patch(
            "cync_lan.utils.parse_config",
            new=AsyncMock(return_value={29: _plug(*exported)}),
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_reload", new=AsyncMock()
        ) as mock_reload,
    ):
        await _refresh_export_and_reload_if_changed(
            hass, entry, tmp_path / "cync_mesh.yaml"
        )

    assert mock_reload.await_count == int(reloads)


@pytest.mark.parametrize("sub_ids", [(1, 2), (0,)], ids=["dual", "single"])
async def test_the_merged_switch_is_removed_once_outlets_have_their_own(hass, sub_ids):
    from homeassistant.helpers import entity_registry as er

    from custom_components.cync_lan import _prune_replaced_outlet_switches

    entry = _make_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def add(domain, suffix):
        return registry.async_get_or_create(
            domain, DOMAIN, f"{entry.entry_id}_29{suffix}", config_entry=entry
        ).entity_id

    merged = add("switch", "")
    others = [add("switch", "_1"), add("switch", "_mitm_mode"), add("sensor", "")]

    _prune_replaced_outlet_switches(hass, entry, {29: _plug(*sub_ids)})

    assert (registry.async_get(merged) is None) is (len(sub_ids) > 1)
    assert all(registry.async_get(e) for e in others)
