"""The Cync LAN integration.

Deliberately does NOT reuse cync_lan.main.CyncLAN.start() - that method
registers process-wide SIGINT/SIGTERM handlers via
`asyncio.get_event_loop().add_signal_handler(...)`, which would fight with
Home Assistant's own shutdown handling if invoked here. Instead this module
replicates only the device-server startup steps that are safe to run inside
HA's process (build the node map, start the local TCP listener as a
tracked task), and skips CyncLAN's CLI-oriented signal handling and export
HTTP server entirely.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .bridge import CyncLanBridge
from .const import (
    CONF_ACCOUNT_PASSWORD,
    CONF_CAPTURE_FIRMWARE,
    CONF_CLOUD_PASSTHROUGH,
    CONF_INDICATOR_LED_AS_LIGHT,
    CONF_CAPTURE_UNKNOWN_PACKETS,
    CONF_HUB_ENVELOPE_BARE,
    CONF_ACCOUNT_USERNAME,
    CONF_EXPORT_REFRESH_INTERVAL,
    CONF_LOCAL_PORT,
    DEFAULT_CAPTURE_FIRMWARE,
    DEFAULT_CLOUD_PASSTHROUGH,
    DEFAULT_INDICATOR_LED_AS_LIGHT,
    DEFAULT_CAPTURE_UNKNOWN_PACKETS,
    DEFAULT_HUB_ENVELOPE_BARE,
    DEFAULT_EXPORT_REFRESH_INTERVAL_HOURS,
    DEFAULT_LOCAL_PORT,
    DOMAIN,
    MANUFACTURER,
)
from .services import async_setup_services, async_unload_services
from .util import (
    configure_environment,
    find_device,
    get_cloud_api,
    refresh_cloud_export,
)

if TYPE_CHECKING:
    from cync_lan.server import nCyncServer
    from cync_lan.structs import GlobalObject

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    # Platform.BUTTON: UI entry points for the experimental actions, created
    # only when the experimental option is on - see button.py.
    Platform.BUTTON,
    Platform.EVENT,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SCENE,
    Platform.SELECT,
    # Platform.SENSOR: read-only diagnostic entities only (motion-sensor
    # native schedule slots, sensor.py) - not a general-purpose sensor
    # platform yet.
    Platform.SENSOR,
    Platform.SWITCH,
    # Platform.NUMBER/SELECT above, plus the wifi-blink switch in
    # switch.py, cover indicator-LED settings as real config entities -
    # that command is confirmed working on real hardware (see
    # docs/mesh_opcodes.md), so the original "cmd_code is predicted, a
    # service is more honest than an entity" reasoning no longer applies to
    # it specifically. Motion-sensor tuning stays service-only
    # (services.py's experimental_set_motion_sensor_settings) since *that*
    # cmd_code is still unconfirmed on real hardware. Scene activation
    # (Platform.SCENE, scene.py) and schedule enable/disable (switch.py's
    # CyncLanScheduleSwitch) moved to real entities despite their own
    # predicted cmd_codes - unlike motion-sensor tuning, there's no
    # multi-field form to fill out first, so a real entity is a strict UX
    # improvement over the raw service with no added risk (same command,
    # same caveats, just reachable without knowing a numeric scene_id).
]

# How long to wait for the TCP listener to either bind or fail before
# deciding setup didn't work (test-before-setup, bronze).
_BIND_TIMEOUT = 5.0
_BIND_POLL_INTERVAL = 0.1

# How long to wait after setup before checking whether any device has
# actually connected (repair-issues, gold) - long enough that a device
# doing its normal boot-time DNS lookup and TCP handshake has had a real
# chance to show up, short enough that a genuine DNS misconfiguration gets
# flagged promptly rather than silently sitting broken for hours.
_NO_DEVICES_CHECK_DELAY = 600.0  # 10 minutes


@dataclass
class CyncLanRuntimeData:
    """Stored on ConfigEntry.runtime_data (runtime-data, bronze)."""

    bridge: CyncLanBridge
    ncync_server: "nCyncServer"
    server_task: "asyncio.Task[None]"
    groups: Optional[dict[int, dict[str, Any]]] = (
        None  # {group_id: {"name", "device_ids", "is_subgroup"}}
    )
    scenes: Optional[dict[int, dict[str, Any]]] = None  # {scene_id: {"name"}}
    schedules: Optional[dict[int, dict[str, Any]]] = (
        None  # {schedule_id: {"name", "scene_id", "enabled"}}
    )
    unsub_refresh: Optional[CALLBACK_TYPE] = None
    unsub_no_devices_check: Optional[CALLBACK_TYPE] = None
    # Stashed by light.py's async_setup_entry so light groups can be added
    # later - e.g. from the options flow when the user enables/refreshes
    # them - without forcing a full entry reload, which would drop every
    # device's TCP connection just to add a handful of group entities. See
    # light.async_add_light_groups().
    light_add_entities: Optional[AddEntitiesCallback] = None
    created_light_group_ids: Optional[set[int]] = None  # group_ids already added
    # Same as the pair above, for switch.py's CyncLanSwitchGroup - a group
    # whose members are all switch-domain (no light-domain member) gets its
    # aggregate entity there instead of from light.py. See
    # switch.async_add_switch_groups().
    switch_add_entities: Optional[AddEntitiesCallback] = None
    created_switch_group_ids: Optional[set[int]] = None  # group_ids already added


def _import_cync_lan_symbols() -> tuple[
    str,
    type["nCyncServer"],
    type["GlobalObject"],
    Callable[[Path], Coroutine[Any, Any, dict[int, Any]]],
    Callable[[Path], Coroutine[Any, Any, dict[int, Any]]],
    Callable[[Path], Coroutine[Any, Any, dict[int, Any]]],
    Callable[[Path], Coroutine[Any, Any, dict[int, Any]]],
]:
    """Import the upstream cync_lan package's heavy modules - meant to run
    inside an executor, not called directly from the event loop.

    This import chain pulls in pydantic (cync_lan.structs) and, via
    cync_lan.devices -> cync_lan.metadata.model_info, pydantic's dataclass
    decorator, which does its own blocking file read (package metadata
    discovery) the first time it's used. Both showed up as real "Detected
    blocking call ... inside the event loop" warnings on a real HA
    install, pointing at otherwise-unremarkable lines (an import
    statement, a bare @dataclass decorator) - the actual blocking I/O is
    inside Python's import machinery and pydantic's own internals, not
    anything this integration's code controls the timing of directly, so
    the whole import has to move off the loop rather than being chased
    call by call.
    """
    from cync_lan.const import CYNC_CONFIG_FILE_PATH
    from cync_lan.server import nCyncServer
    from cync_lan.structs import GlobalObject
    from cync_lan.utils import parse_config, parse_groups, parse_schedules, parse_scenes

    return (
        CYNC_CONFIG_FILE_PATH,
        nCyncServer,
        GlobalObject,
        parse_config,
        parse_groups,
        parse_scenes,
        parse_schedules,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await configure_environment(
        hass,
        entry.data[CONF_ACCOUNT_USERNAME],
        entry.data[CONF_ACCOUNT_PASSWORD],
        capture_unknown_packets=entry.options.get(
            CONF_CAPTURE_UNKNOWN_PACKETS, DEFAULT_CAPTURE_UNKNOWN_PACKETS
        ),
        hub_envelope_bare=entry.options.get(
            CONF_HUB_ENVELOPE_BARE, DEFAULT_HUB_ENVELOPE_BARE
        ),
        capture_firmware=entry.options.get(
            CONF_CAPTURE_FIRMWARE, DEFAULT_CAPTURE_FIRMWARE
        ),
        cloud_passthrough=entry.options.get(
            CONF_CLOUD_PASSTHROUGH, DEFAULT_CLOUD_PASSTHROUGH
        ),
    )
    os.environ["CYNC_PORT"] = str(
        entry.options.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)
    )

    # Imported after configure_environment() runs - cync_lan.const reads its
    # env-var-backed constants at import time, so environment must be set
    # first (see util.configure_environment's docstring).
    (
        CYNC_CONFIG_FILE_PATH,
        nCyncServer,
        GlobalObject,
        parse_config,
        parse_groups,
        parse_scenes,
        parse_schedules,
    ) = await hass.async_add_executor_job(_import_cync_lan_symbols)

    cfg_file = Path(CYNC_CONFIG_FILE_PATH)
    if not await hass.async_add_executor_job(cfg_file.exists):
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="config_missing",
            translation_placeholders={"path": str(cfg_file)},
        )

    try:
        node_map = await parse_config(cfg_file)
    except Exception as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="config_parse_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    # Not gated behind CONF_ENABLE_LIGHT_GROUPS - that option only controls
    # whether light.py creates group *entities* (dashboard clutter is the
    # concern it exists for). Group data itself is also the source for
    # motion-sensor schedule attributes on binary_sensor.py's entities,
    # which have nothing to do with that option - see
    # docs/cync_automations.md. light.py independently re-checks the option
    # before creating any group entities, so this doesn't change when those
    # appear.
    groups: dict[int, Any] = {}
    try:
        groups = await parse_groups(cfg_file)
    except Exception:  # noqa: BLE001 - groups are optional, must not block setup
        _LOGGER.exception("Failed to parse Cync device groups, continuing without them")

    # Scenes/Schedules ("Routines") - same best-effort, non-fatal pattern as
    # groups above. Source for scene.py's activatable scene entities and
    # switch.py's schedule-enable switches - see docs/cync_automations.md.
    scenes: dict[int, Any] = {}
    try:
        scenes = await parse_scenes(cfg_file)
    except Exception:  # noqa: BLE001 - scenes are optional, must not block setup
        _LOGGER.exception("Failed to parse Cync scenes, continuing without them")

    schedules: dict[int, Any] = {}
    try:
        schedules = await parse_schedules(cfg_file)
    except Exception:  # noqa: BLE001 - schedules are optional, must not block setup
        _LOGGER.exception("Failed to parse Cync schedules, continuing without them")

    async def _on_unknown_device_confirmed() -> None:
        # dynamic-devices (gold): a real new device was seen in a MeshInfo
        # dump - re-export now instead of waiting for the periodic refresh
        # timer (which may be hours away, or disabled entirely).
        await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

    g = GlobalObject()
    bridge = CyncLanBridge(
        hass, entry.entry_id, on_unknown_device=_on_unknown_device_confirmed
    )
    g.mqtt_client = bridge
    g.ncync_server = ncync_server = nCyncServer(node_map)

    server_task = hass.loop.create_task(
        ncync_server.start(), name=f"cync_lan_server_{entry.entry_id}"
    )

    # test-before-setup: give the listener a chance to actually bind (or
    # fail - e.g. port already in use) before treating setup as successful,
    # rather than reporting success and only finding out about a dead
    # listener when the first device fails to connect.
    waited = 0.0
    while not ncync_server.running and waited < _BIND_TIMEOUT:
        if server_task.done():
            # start() returned/raised without ever setting running=True
            exc = server_task.exception() if not server_task.cancelled() else None
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="listener_start_failed",
                translation_placeholders={"error": str(exc)},
            )
        await asyncio.sleep(_BIND_POLL_INTERVAL)
        waited += _BIND_POLL_INTERVAL
    if not ncync_server.running:
        server_task.cancel()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="listener_bind_failed",
            translation_placeholders={
                "port": str(entry.options.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)),
                "timeout": str(_BIND_TIMEOUT),
            },
        )

    runtime_data = CyncLanRuntimeData(
        bridge=bridge,
        ncync_server=ncync_server,
        server_task=server_task,
        groups=groups,
        scenes=scenes,
        schedules=schedules,
    )
    entry.runtime_data = runtime_data

    refresh_hours = entry.options.get(
        CONF_EXPORT_REFRESH_INTERVAL, DEFAULT_EXPORT_REFRESH_INTERVAL_HOURS
    )
    if refresh_hours > 0:

        async def _periodic_refresh(_now: datetime) -> None:
            await _refresh_export_and_reload_if_changed(hass, entry, cfg_file)

        runtime_data.unsub_refresh = async_track_time_interval(
            hass, _periodic_refresh, timedelta(hours=refresh_hours)
        )

    async def _check_no_devices_connected(_now: datetime) -> None:
        await _check_and_report_no_devices(hass, entry, ncync_server)

    runtime_data.unsub_no_devices_check = async_call_later(
        hass, _NO_DEVICES_CHECK_DELAY, _check_no_devices_connected
    )

    _prune_indicator_led_entities(hass, entry)
    _prune_replaced_outlet_switches(hass, entry, node_map)

    # Register the bridge device up front so every platform's devices can link to
    # it by registry id (via_device_id) regardless of platform setup order.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=MANUFACTURER,
        name="Cync LAN Bridge",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_setup_services(hass)
    return True


def _no_devices_issue_id(entry_id: str) -> str:
    return f"no_devices_connected_{entry_id}"


async def _check_and_report_no_devices(
    hass: HomeAssistant, entry: ConfigEntry, ncync_server: "nCyncServer"
) -> None:
    """repair-issues (gold): if nothing has connected by the time this
    fires, that's a near-certain sign the DNS redirection prerequisite
    (see README.md) isn't actually in place - surface it as an actionable
    repair instead of a warning buried in the log. Not fixable from within
    HA (the fix is a router/DNS change outside its control), so this is
    informational: it tells the user what to check, not a button that
    fixes it for them."""
    issue_id = _no_devices_issue_id(entry.entry_id)
    if not ncync_server.tcp_connections:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="no_devices_connected",
            translation_placeholders={"port": str(ncync_server.port)},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


def _config_mtime(cfg_file: Path) -> Optional[float]:
    """Blocking - always call via the executor. None if the file doesn't
    exist yet, so a first-ever export reads as "changed"."""
    try:
        return cfg_file.stat().st_mtime
    except OSError:
        return None


async def _refresh_export_and_reload_if_changed(
    hass: HomeAssistant, entry: ConfigEntry, cfg_file: Path
) -> None:
    """Periodically re-pull the cloud export to catch devices added to or
    removed from the Cync account since setup.

    Removed devices (stale-devices, gold) are deleted from the device
    registry directly - no reload needed, HA cascades that into removing
    their entities too. Added devices still require a full entry reload
    (dynamic-devices, gold) since this integration doesn't yet keep a
    reference to each platform's async_add_entities callback for
    incremental addition - see quality_scale.yaml for the reasoning. A
    refresh with only removals, no additions, no longer reloads at all.

    A failed refresh removes nothing, and neither does one that would remove
    every device: that is far likelier a bad export than an emptied account
    (#67). If only a new login can fix it, the user is asked to reauthenticate.
    """
    from cync_lan.utils import parse_config

    try:
        before = await hass.async_add_executor_job(_config_mtime, cfg_file)
        if not await refresh_cloud_export(hass):
            _LOGGER.warning("Cync export refresh failed, keeping the current devices")
            if get_cloud_api(hass).needs_reauth is True:
                entry.async_start_reauth(hass)
            return
        after = await hass.async_add_executor_job(_config_mtime, cfg_file)
        if before == after:
            return

        new_map = await parse_config(cfg_file)
        old_ids = set(entry.runtime_data.ncync_server.node_devices)
        new_ids = set(new_map)
        removed_ids = old_ids - new_ids
        added_ids = new_ids - old_ids

        # Outlets of a device we already had, e.g. once an export stops
        # merging both outlets of a dual plug into one. Additions only: the
        # running device can pick up endpoints the file does not list.
        running = entry.runtime_data.ncync_server.node_devices
        new_outlet_ids = {
            dev_id
            for dev_id in old_ids & new_ids
            if set(new_map[dev_id].entities or {})
            - set(running[dev_id].entities or {})
        }

        if old_ids and not new_ids:
            _LOGGER.warning(
                "The refreshed Cync export has no devices, keeping the current %d",
                len(old_ids),
            )
            return

        if removed_ids:
            _remove_stale_devices(hass, entry, removed_ids)

        if added_ids or new_outlet_ids:
            _LOGGER.info(
                "Cync account has %d new device(s) and %d device(s) with new "
                "outlets, reloading entry to add them",
                len(added_ids),
                len(new_outlet_ids),
            )
            await hass.config_entries.async_reload(entry.entry_id)
        elif removed_ids:
            _LOGGER.info(
                "Removed %d stale Cync device(s) from the device registry "
                "without a reload",
                len(removed_ids),
            )
    except Exception:  # noqa: BLE001 - a failed background refresh must not crash HA
        _LOGGER.exception("Periodic Cync export refresh failed")


def _remove_stale_devices(
    hass: HomeAssistant, entry: ConfigEntry, removed_dev_ids: set[int]
) -> None:
    device_reg = dr.async_get(hass)
    for dev_id in removed_dev_ids:
        identifier = (DOMAIN, f"{entry.entry_id}_{dev_id}")
        device = find_device(hass, identifier, entry.entry_id)
        if device is not None:
            device_reg.async_remove_device(device.id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime_data: CyncLanRuntimeData = entry.runtime_data
    if runtime_data.unsub_refresh is not None:
        runtime_data.unsub_refresh()
    if runtime_data.unsub_no_devices_check is not None:
        runtime_data.unsub_no_devices_check()
    ir.async_delete_issue(hass, DOMAIN, _no_devices_issue_id(entry.entry_id))
    await runtime_data.ncync_server.stop()
    runtime_data.server_task.cancel()
    # We just cancelled it, so CancelledError here is the expected outcome
    # rather than a failure - awaiting is only to let the task finish unwinding
    # before the platforms are torn down. suppress() rather than a bare
    # `except: pass` because the latter reads as a swallowed error, which is
    # what CodeQL's py/empty-except flags and what a reader would assume.
    with contextlib.suppress(asyncio.CancelledError):
        await runtime_data.server_task
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    async_unload_services(hass)
    return unloaded


# The two presentations of the indicator ring, by unique_id suffix. Only one
# set is created at a time (see light.py's CyncLanIndicatorLedLight), so the
# other has to be cleared out of the registry - otherwise flipping the option
# leaves the previous form behind as permanently unavailable entities, which
# looks like something broke rather than something moved.
_INDICATOR_LED_AS_LIGHT_SUFFIXES = ("_indicator_led_light",)
_INDICATOR_LED_AS_CONTROLS_SUFFIXES = (
    "_indicator_led_mode",
    "_indicator_led_color",
    "_indicator_led_brightness",
    "_indicator_led_wifi_blink",
)


def _prune_indicator_led_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove whichever indicator-LED form this entry is not using."""
    as_light = entry.options.get(
        CONF_INDICATOR_LED_AS_LIGHT, DEFAULT_INDICATOR_LED_AS_LIGHT
    )
    stale = (
        _INDICATOR_LED_AS_CONTROLS_SUFFIXES
        if as_light
        else _INDICATOR_LED_AS_LIGHT_SUFFIXES
    )
    registry = er.async_get(hass)
    for reg_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if reg_entry.unique_id.endswith(stale):
            registry.async_remove(reg_entry.entity_id)


def _prune_replaced_outlet_switches(
    hass: HomeAssistant, entry: ConfigEntry, node_map: dict[int, Any]
) -> None:
    """Remove the single switch of a device that now has one per outlet.

    A dual plug whose outlets were merged into one got a switch for the whole
    device. Its outlets have switches of their own, so that one would stay
    behind as permanently unavailable.
    """
    registry = er.async_get(hass)
    for dev_id, node in node_map.items():
        if not (node.is_switch and node.has_multi_entities):
            continue
        entity_id = registry.async_get_entity_id(
            "switch", DOMAIN, f"{entry.entry_id}_{dev_id}"
        )
        if entity_id is not None:
            registry.async_remove(entity_id)
