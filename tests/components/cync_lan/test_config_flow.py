"""Tests for the Cync LAN config flow.

config-flow-test-coverage (bronze): exercises every step and outcome the
flow can reach - immediate success (cached token), OTP-required success,
invalid credentials, invalid OTP, and the empty-account/no-devices abort.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.bluetooth import BluetoothServiceInfo
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from custom_components.cync_lan.const import DOMAIN


async def _start_user_step(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def _start_general_settings(hass, entry_id: str):
    """Options flow now opens on a menu (general settings vs. the motion
    sensor wizard) - select "general_settings" to reach the form every
    pre-existing options test exercises."""
    result = await hass.config_entries.options.async_init(entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "general_settings"}
    )


async def test_immediate_success_cached_token(hass, mock_cloud_api, mock_parse_config):
    """check_token() True (a cached, still-valid session) skips OTP entirely."""
    mock_cloud_api.check_token = AsyncMock(return_value=True)

    result = await _start_user_step(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["device_count"] == "1"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "user@example.com"


async def test_otp_required_success(hass, mock_cloud_api, mock_parse_config):
    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    assert result["step_id"] == "otp"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"otp_code": "123456"}
    )
    assert result["step_id"] == "confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_invalid_auth(hass, mock_cloud_api):
    mock_cloud_api.request_otp = AsyncMock(return_value=False)

    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "wrong"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_invalid_otp(hass, mock_cloud_api):
    mock_cloud_api.send_otp = AsyncMock(return_value=False)

    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"otp_code": "000000"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_otp"}


async def test_no_devices_found(hass, mock_cloud_api):
    with patch("cync_lan.utils.parse_config", new=AsyncMock(return_value={})):
        mock_cloud_api.check_token = AsyncMock(return_value=True)
        result = await _start_user_step(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"account_username": "user@example.com", "account_password": "hunter2"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_devices"}


async def test_duplicate_account_aborts(hass, mock_cloud_api, mock_parse_config):
    """unique-config-entry: a second attempt to add the same account aborts."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
    ).add_to_hass(hass)

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def _start_dhcp_step(hass, hostname: str = "ge_light1"):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip="192.168.1.50", hostname=hostname, macaddress="aabbccddeeff"
        ),
    )


async def test_dhcp_discovery_starts_user_flow(hass):
    """discovery (gold): a Cync-pattern DHCP hostname nudges straight into
    the normal account-credentials form, not a separate discovery-specific
    step - this integration's setup is account-based, not per-device."""
    result = await _start_dhcp_step(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_dhcp_discovery_aborts_if_already_configured(hass):
    """unique-config-entry: DHCP discovery must not prompt a second setup
    once an account is already configured."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
    ).add_to_hass(hass)

    result = await _start_dhcp_step(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_dhcp_discovery_deduplicates_concurrent_flows(hass):
    """A second Cync device's DHCP hostname match, while the first
    discovery flow (from a different device) is still in progress, should
    collapse into that same flow rather than showing a second "discovered"
    card - both share the same sentinel unique_id."""
    first = await _start_dhcp_step(hass, hostname="ge_light1")
    assert first["type"] is FlowResultType.FORM

    second = await _start_dhcp_step(hass, hostname="ge_switch2")
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"


async def _start_bluetooth_step(hass, name: str = "telink_mesh1"):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=BluetoothServiceInfo(
            name=name,
            address="AA:BB:CC:DD:EE:FF",
            rssi=-60,
            manufacturer_data={529: b"\x00"},
            service_data={},
            service_uuids=[],
            source="local",
        ),
    )


async def test_bluetooth_discovery_shows_informational_confirm_step(hass):
    """discovery (gold): manifest.json's "bluetooth" matcher only ever
    fires for a factory-default, never-provisioned device - surfaced as an
    informational nudge toward BLE provisioning, not the account-setup
    flow (see async_step_bluetooth's docstring for why)."""
    result = await _start_bluetooth_step(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"


async def test_bluetooth_discovery_confirm_aborts_with_explanation(hass):
    result = await _start_bluetooth_step(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unprovisioned_device_found"


async def test_bluetooth_discovery_shown_even_if_already_configured(hass):
    """Unlike DHCP discovery, an already-configured account doesn't change
    this outcome - the informational message is about the discovered
    device, not about whether Cync LAN itself is set up."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
    ).add_to_hass(hass)

    result = await _start_bluetooth_step(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"


async def test_reauth_flow_success(hass, mock_cloud_api, mock_parse_config):
    """reauthentication-flow (silver): the triggered flow re-collects the
    password, re-authenticates via the normal OTP step, then UPDATES the
    existing entry and aborts.

    It must not end in async_create_entry: Home Assistant raises
    HomeAssistantError on that from a reauth flow, which used to make the
    final step crash and left reauth impossible to complete. The old
    version of this test stopped at the confirm step and never caught it.
    """
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "old"},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"account_password": "new-password"}
    )
    assert result["step_id"] == "otp"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"otp_code": "123456"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # The one existing entry now carries the new password - no second entry.
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert entry.data["account_password"] == "new-password"
    assert entry.data["account_username"] == "user@example.com"


async def test_reauth_flow_invalid_auth(hass, mock_cloud_api):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.request_otp = AsyncMock(return_value=False)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "old"},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"account_password": "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_flow_cannot_connect(hass, mock_cloud_api):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.request_otp = AsyncMock(side_effect=RuntimeError("boom"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "old"},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"account_password": "new"}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_step_cannot_connect(hass, mock_cloud_api):
    mock_cloud_api.check_token = AsyncMock(side_effect=RuntimeError("boom"))

    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_otp_step_cannot_connect(hass, mock_cloud_api):
    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    mock_cloud_api.send_otp = AsyncMock(side_effect=RuntimeError("boom"))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"otp_code": "not-a-number"}
    )
    # Asserted invalid_otp until the int() cast came out of async_step_otp,
    # which is the opposite of what this test is named for. It only ever
    # passed because int("not-a-number") raised ValueError before send_otp
    # was reached - so the mocked RuntimeError, the thing under test, was
    # never actually exercised. With the cast gone the call happens, the
    # error surfaces, and the name is finally true.
    assert result["errors"] == {"base": "cannot_connect"}


async def test_otp_step_invalid_code_is_reported_as_invalid(hass, mock_cloud_api):
    """The invalid_otp path, which the test above was accidentally covering.

    A non-numeric code is now the library's to reject (cync-lan 0.10.1 checks
    isdigit and returns False) rather than something a cast throws on here.
    """
    result = await _start_user_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"account_username": "user@example.com", "account_password": "hunter2"},
    )
    mock_cloud_api.send_otp = AsyncMock(return_value=False)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"otp_code": "not-a-number"}
    )
    assert result["errors"] == {"base": "invalid_otp"}


@pytest.mark.parametrize("port", [23779, 8080])
async def test_options_flow(hass, port):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"local_port": port, "export_refresh_interval": 24},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_enabling_light_groups_refreshes_export(
    hass, mock_cloud_api
):
    """Regression test: group membership only exists in a fresh cloud
    export, and nothing else re-pulls it on demand - a real user enabled
    light groups against a stale export (written before groups support
    existed) and got none, because async_setup_entry's reload just
    reparses whatever's already on disk. Saving the options form with
    light groups enabled must trigger export_config_file() itself.
    """
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "local_port": 23779,
            "export_refresh_interval": 24,
            "enable_light_groups": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_cloud_api.export_config_file.assert_awaited_once()


async def test_options_flow_no_valid_token_skips_export(hass, mock_cloud_api):
    """refresh_cloud_export() must not attempt export_config_file() (which
    assumes token_cache is already populated) when there's no valid cached
    token to populate it with - mock_cloud_api's check_token defaults to
    False, matching a real account that's never completed the interactive
    OTP flow in this process."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "local_port": 23779,
            "export_refresh_interval": 24,
            "enable_light_groups": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_cloud_api.export_config_file.assert_not_awaited()


async def test_options_flow_disabled_light_groups_skips_export(hass, mock_cloud_api):
    """No point paying the cloud round-trip when the feature being saved
    is off - only enabling light groups needs fresh group data."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "local_port": 23779,
            "export_refresh_interval": 24,
            "enable_light_groups": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_cloud_api.export_config_file.assert_not_awaited()


async def test_options_flow_export_failure_does_not_block_save(hass, mock_cloud_api):
    """A cloud hiccup while refreshing groups must not prevent the rest of
    the options (port, refresh interval) from being saved."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    mock_cloud_api.export_config_file = AsyncMock(side_effect=RuntimeError("boom"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "local_port": 23779,
            "export_refresh_interval": 24,
            "enable_light_groups": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_applies_groups_without_reload(hass, mock_cloud_api):
    """Enabling light groups must apply immediately - reparsing the freshly
    exported groups and adding any new group entities directly to the
    already-running light platform - rather than requiring the user to
    reload or restart before they show up."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(groups=None)

    fresh_groups = {1: {"name": "Kitchen", "device_ids": [1], "is_subgroup": False}}
    with patch(
        "cync_lan.utils.parse_groups", new=AsyncMock(return_value=fresh_groups)
    ), patch(
        "custom_components.cync_lan.light.async_add_light_groups",
        new=AsyncMock(),
    ) as mock_add_groups, patch(
        "custom_components.cync_lan.switch.async_add_switch_groups",
        new=AsyncMock(),
    ) as mock_add_switch_groups:
        result = await _start_general_settings(hass, entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "local_port": 23779,
                "export_refresh_interval": 24,
                "enable_light_groups": True,
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.groups == fresh_groups
    mock_add_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )
    mock_add_switch_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )


async def test_options_flow_light_groups_noop_before_initial_setup(
    hass, mock_cloud_api
):
    """Opening options for an entry that hasn't finished its own initial
    setup yet (e.g. it failed setup) has no runtime_data to apply groups
    to - must not crash."""
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    # No entry.runtime_data assignment - matches an entry that never
    # finished async_setup_entry.

    with patch(
        "custom_components.cync_lan.light.async_add_light_groups",
        new=AsyncMock(),
    ) as mock_add_groups, patch(
        "custom_components.cync_lan.switch.async_add_switch_groups",
        new=AsyncMock(),
    ) as mock_add_switch_groups:
        result = await _start_general_settings(hass, entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "local_port": 23779,
                "export_refresh_interval": 24,
                "enable_light_groups": True,
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_add_groups.assert_not_awaited()
    mock_add_switch_groups.assert_not_awaited()


async def test_options_flow_applies_stale_groups_when_export_fails(hass, mock_cloud_api):
    """If the cloud refresh fails (e.g. no valid token), groups must not be
    reparsed from a possibly-stale file, but light groups should still be
    (re)applied from whatever group data is already cached on
    runtime_data - covers the case where a user just wants to turn the
    feature on using data that's already there."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=False)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    cached_groups = {2: {"name": "Old", "device_ids": [2], "is_subgroup": False}}
    entry.runtime_data = SimpleNamespace(groups=cached_groups)

    with patch(
        "cync_lan.utils.parse_groups", new=AsyncMock()
    ) as mock_parse_groups, patch(
        "custom_components.cync_lan.light.async_add_light_groups",
        new=AsyncMock(),
    ) as mock_add_groups, patch(
        "custom_components.cync_lan.switch.async_add_switch_groups",
        new=AsyncMock(),
    ) as mock_add_switch_groups:
        result = await _start_general_settings(hass, entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "local_port": 23779,
                "export_refresh_interval": 24,
                "enable_light_groups": True,
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    mock_parse_groups.assert_not_awaited()
    assert entry.runtime_data.groups == cached_groups
    mock_add_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )
    mock_add_switch_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )


async def test_options_flow_parse_groups_failure_does_not_block_save(
    hass, mock_cloud_api
):
    """A corrupt/unreadable freshly-exported file must not prevent the
    rest of the options from saving - falls back to whatever group data
    was already cached rather than crashing the flow."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_cloud_api.check_token = AsyncMock(return_value=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    cached_groups = {3: {"name": "Cached", "device_ids": [3], "is_subgroup": False}}
    entry.runtime_data = SimpleNamespace(groups=cached_groups)

    with patch(
        "cync_lan.utils.parse_groups",
        new=AsyncMock(side_effect=RuntimeError("bad yaml")),
    ), patch(
        "custom_components.cync_lan.light.async_add_light_groups",
        new=AsyncMock(),
    ) as mock_add_groups, patch(
        "custom_components.cync_lan.switch.async_add_switch_groups",
        new=AsyncMock(),
    ) as mock_add_switch_groups:
        result = await _start_general_settings(hass, entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "local_port": 23779,
                "export_refresh_interval": 24,
                "enable_light_groups": True,
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # groups left untouched at the cached value since the reparse failed
    assert entry.runtime_data.groups == cached_groups
    mock_add_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )
    mock_add_switch_groups.assert_awaited_once_with(
        hass, entry, hide_members=False, use_group_command=False
    )


def _make_motion_sensor_node(dev_id: int, name: str, has_motion_sensor: bool = True):
    # MagicMock(name=...) is special-cased by unittest.mock (sets the
    # mock's repr, not a `.name` attribute) - must be assigned after
    # construction instead.
    node = MagicMock(id=dev_id, has_motion_sensor=has_motion_sensor)
    node.name = name
    node.metadata = MagicMock(supported=True)
    node.set_motion_sensor_settings = AsyncMock()
    return node


def _entry_with_nodes(hass, nodes: dict, online_dev_id: int | None = None):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.cync_lan.bridge import CyncLanBridge

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    bridge = CyncLanBridge(hass, entry.entry_id)
    entry.runtime_data = SimpleNamespace(
        ncync_server=SimpleNamespace(node_devices=nodes), bridge=bridge
    )
    # BridgeEntityState.online defaults to True (avoids a flash of
    # "unavailable" before a device's first real status packet) - tests
    # need deterministic online/offline state, so explicitly set every
    # node rather than relying on that default.
    for dev_id in nodes:
        bridge._set_online(dev_id, dev_id == online_dev_id)
    return entry


async def _open_motion_sensor_menu(hass, entry_id: str):
    result = await hass.config_entries.options.async_init(entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "motion_sensor_select"}
    )


async def test_motion_sensor_wizard_no_devices_aborts(hass):
    entry = _entry_with_nodes(hass, {})
    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_motion_sensors"


async def test_motion_sensor_wizard_filters_non_motion_devices(hass):
    """A device without has_motion_sensor must not appear as pickable."""
    plain_light = MagicMock(id=1, has_motion_sensor=False)
    plain_light.name = "Kitchen Light"
    plain_light.metadata = MagicMock(supported=True)
    entry = _entry_with_nodes(hass, {1: plain_light})

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_motion_sensors"


async def test_motion_sensor_wizard_offline_device_shows_wake_instructions(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node})

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "motion_sensor_select"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "motion_sensor_wake"
    assert result["description_placeholders"]["device_name"] == "Hallway Sensor"
    assert not result.get("errors")


async def test_motion_sensor_wizard_wake_retry_still_offline_shows_error(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node})

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["step_id"] == "motion_sensor_wake"

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "motion_sensor_wake"
    assert result["errors"] == {"base": "still_offline"}
    node.set_motion_sensor_settings.assert_not_awaited()


async def test_motion_sensor_wizard_online_device_skips_wake_screen(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node}, online_dev_id=5)

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "motion_sensor_settings"
    assert result["description_placeholders"]["device_name"] == "Hallway Sensor"


async def test_motion_sensor_wizard_wake_then_online_proceeds_to_settings(hass):
    """The most important regression this wizard exists for: a device that
    was offline when first selected, then woken by the user physically,
    must be re-checked and let through on the next submit - not stuck
    behind a stale offline snapshot."""
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node})

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["step_id"] == "motion_sensor_wake"

    await entry.runtime_data.bridge.pub_online(5, True)

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "motion_sensor_settings"


async def test_motion_sensor_wizard_submits_settings(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node}, online_dev_id=5)

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["step_id"] == "motion_sensor_settings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "sensor_type": "ambient_light",
            "sensitivity": "low",
            "delay_seconds": 30,
            "deactivation_seconds": 60,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "motion_sensor_settings_saved"
    assert result["description_placeholders"]["device_name"] == "Hallway Sensor"
    node.set_motion_sensor_settings.assert_awaited_once_with(
        setting_type=2, enabled=None, sensitivity=2, delay_seconds=30,
        deactivation_seconds=60,
    )


async def test_motion_sensor_wizard_submits_settings_with_enabled_flag(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node}, online_dev_id=5)

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sensor_type": "motion", "enabled": True},
    )
    assert result["type"] is FlowResultType.ABORT
    node.set_motion_sensor_settings.assert_awaited_once_with(
        setting_type=1, enabled=True, sensitivity=None, delay_seconds=0,
        deactivation_seconds=0,
    )


async def test_motion_sensor_wizard_aborts_before_initial_setup(hass):
    """Opening options for an entry that hasn't finished async_setup_entry
    yet (e.g. it failed setup) has no runtime_data to list devices from -
    must abort cleanly rather than raise."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com",
        data={"account_username": "user@example.com", "account_password": "x"},
        options={"local_port": 23779, "export_refresh_interval": 24},
    )
    entry.add_to_hass(hass)
    # No entry.runtime_data assignment.

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_motion_sensors"


async def test_motion_sensor_wizard_device_removed_mid_flow_at_wake_step(hass):
    """A device that disappears (e.g. removed from the mesh, or a fresh
    export dropped it) between being picked and the next step must abort
    instead of KeyError-ing."""
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node})

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["step_id"] == "motion_sensor_wake"

    del entry.runtime_data.ncync_server.node_devices[5]

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_motion_sensors"


async def test_motion_sensor_wizard_device_removed_mid_flow_at_settings_step(hass):
    node = _make_motion_sensor_node(5, "Hallway Sensor")
    entry = _entry_with_nodes(hass, {5: node}, online_dev_id=5)

    result = await _open_motion_sensor_menu(hass, entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "5"}
    )
    assert result["step_id"] == "motion_sensor_settings"

    del entry.runtime_data.ncync_server.node_devices[5]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"sensor_type": "motion"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_motion_sensors"
    node.set_motion_sensor_settings.assert_not_awaited()


async def test_hub_envelope_toggle_hidden_until_experimental_is_on(
    hass, mock_cloud_api, mock_parse_config
):
    """The envelope A/B only changes hub commands, which are entirely
    experimental - so it must not clutter the form for users who have not
    opted into experimental commands at all."""
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"account_username": "u@e.com", "account_password": "pw"},
        options={"local_port": 23779, "enable_experimental": False},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert "hub_envelope_bare" not in result["data_schema"].schema


async def test_hub_envelope_toggle_shown_once_experimental_is_on(
    hass, mock_cloud_api, mock_parse_config
):
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"account_username": "u@e.com", "account_password": "pw"},
        options={"local_port": 23779, "enable_experimental": True},
    )
    entry.add_to_hass(hass)

    result = await _start_general_settings(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert "hub_envelope_bare" in result["data_schema"].schema


async def test_hub_envelope_choice_applies_without_a_restart(
    hass, mock_cloud_api, mock_parse_config, monkeypatch
):
    """Saving the option must set the environment variable there and then.
    cync_lan.devices re-reads it per command, so this is what makes the two
    arms of the A/B cheap to run - the whole reason the toggle exists."""
    import os

    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"account_username": "u@e.com", "account_password": "pw"},
        options={"local_port": 23779, "enable_experimental": True},
    )
    entry.add_to_hass(hass)
    monkeypatch.setenv("CYNC_HUB_ENVELOPE", "routed")

    result = await _start_general_settings(hass, entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "local_port": 23779,
            "export_refresh_interval": 24,
            "enable_light_groups": False,
            "hide_group_members": False,
            "capture_unknown_packets": False,
            "enable_experimental": True,
            "hub_envelope_bare": True,
        },
    )
    await hass.async_block_till_done()
    assert os.environ["CYNC_HUB_ENVELOPE"] == "bare"


async def test_an_otp_with_a_leading_zero_reaches_the_api_intact(hass):
    """Roughly one code in ten starts with a zero, and this flow used to cast
    the string it collected with int() before handing it over - so 012345 went
    out as 12345, the vendor rejected five digits as invalid, and retyping the
    same correct code failed identically every time.

    Reported against the library by @baudneo (Proxy-alt/cync-lan-lib#1); the
    library keeps codes as strings from 0.10.1, but that only helps if this
    end stops destroying the zero first.
    """
    from unittest.mock import AsyncMock, patch

    from custom_components.cync_lan.config_flow import CyncLanConfigFlow

    flow = CyncLanConfigFlow()
    flow.hass = hass
    api = AsyncMock()
    api.send_otp = AsyncMock(return_value=True)
    with (
        patch(
            "custom_components.cync_lan.config_flow.get_cloud_api", return_value=api
        ),
        patch.object(
            CyncLanConfigFlow, "_finish_export", AsyncMock(return_value={"type": "ok"})
        ),
    ):
        await flow.async_step_otp({"otp_code": "012345"})

    api.send_otp.assert_awaited_once_with("012345")


async def test_an_otp_is_passed_as_a_string_not_an_int(hass):
    """The type matters on its own: an int cannot carry a leading zero at all,
    so a passing test here is what stops the cast coming back."""
    from unittest.mock import AsyncMock, patch

    from custom_components.cync_lan.config_flow import CyncLanConfigFlow

    flow = CyncLanConfigFlow()
    flow.hass = hass
    api = AsyncMock()
    api.send_otp = AsyncMock(return_value=True)
    with (
        patch(
            "custom_components.cync_lan.config_flow.get_cloud_api", return_value=api
        ),
        patch.object(
            CyncLanConfigFlow, "_finish_export", AsyncMock(return_value={"type": "ok"})
        ),
    ):
        await flow.async_step_otp({"otp_code": " 654321 "})

    sent = api.send_otp.await_args.args[0]
    assert isinstance(sent, str), f"sent as {type(sent).__name__}"
    assert sent == "654321", "surrounding whitespace should be trimmed, not cast away"


async def test_retry_after_a_mistyped_login_uses_the_new_credentials(hass, monkeypatch):
    """The shared client is built on the first attempt and reads its config
    then. Without a refresh, every retry resent the first email and password,
    so a typo could only be cleared by restarting Home Assistant."""
    from cync_lan.cloud_api import CyncCloudAPI

    for name in ("CYNC_ACCOUNT_USERNAME", "CYNC_ACCOUNT_PASSWORD"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(CyncCloudAPI, "_instance", None)
    seen = []

    async def _request_otp(self):
        seen.append((self.config.username, self.config.password))
        return self.config.username == "user@example.com"

    with (
        patch.object(CyncCloudAPI, "check_token", AsyncMock(return_value=False)),
        patch.object(CyncCloudAPI, "request_otp", _request_otp),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"account_username": "user", "account_password": "wrong"},
        )
        assert result["errors"] == {"base": "invalid_auth"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"account_username": "user@example.com", "account_password": "right"},
        )

    assert seen == [("user", "wrong"), ("user@example.com", "right")]
    assert result["step_id"] == "otp"
