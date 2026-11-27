from __future__ import annotations

import asyncio
import base64
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from episode.media.registry import CameraMedia, MediaRegistry, VideoSourceDescriptor
from episode.plugins.hikvision.sdk.plugin import HikvisionSDKPlugin
from episode.plugins.hikvision.sdk.video_runtime import HikvisionSDKVideoWorker
from episode.plugins.hikvision.sdk.video_worker import MESSAGE_PREFIX
from episode.plugins.manager import PluginManager
from episode.plugins.models import PluginContext, PluginRegistration, PluginState, PluginStatus
from episode.plugins.probe import ProbeResult
from episode.plugins.registry import builtin_plugin_registry


class _Plugin:
    def __init__(self, plugin_id: str, events: list[str]) -> None:
        self._status = PluginStatus(plugin_id, plugin_id, "test", PluginState.READY)
        self._events = events

    def status(self) -> PluginStatus:
        return self._status

    async def start(self) -> None:
        self._events.append(f"start:{self._status.id}")

    async def stop(self) -> None:
        self._events.append(f"stop:{self._status.id}")


class _BlockingPlugin(_Plugin):
    def __init__(
        self, plugin_id: str, events: list[str], started: asyncio.Event, block: bool
    ) -> None:
        super().__init__(plugin_id, events)
        self._started = started
        self._block = block

    async def start(self) -> None:
        self._events.append(f"start:{self._status.id}")
        self._started.set()
        if self._block:
            await asyncio.Event().wait()


def _registration(
    plugin_id: str,
    events: list[str],
    *,
    activation_config_type: str = "camera",
    inventory_scope: str = "selected",
    inventory_fields: tuple[str, ...] = (),
    factory=None,
) -> PluginRegistration:
    if factory is None:

        def factory(_context: PluginContext):
            return _Plugin(plugin_id, events)

    return PluginRegistration(
        id=plugin_id,
        name=plugin_id,
        kind="test",
        activation_config_type=activation_config_type,
        factory=factory,
        inventory_scope=inventory_scope,
        inventory_fields=inventory_fields,
    )


def _context(tmp_path, *devices: dict) -> PluginContext:
    return PluginContext(tmp_path, tuple(devices))


@pytest.mark.asyncio
async def test_reconcile_noop_does_not_restart_plugins(tmp_path):
    events: list[str] = []
    registration = _registration("camera", events)
    context = _context(tmp_path, {"id": "one", "enabled": True, "configs": {"camera": {}}})
    manager = PluginManager([registration], context)
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(tmp_path, {"id": "one", "enabled": True, "configs": {"camera": {}}}),
    )

    assert events == ["start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_unrelated_device_change_does_not_restart_selected_plugin(tmp_path):
    events: list[str] = []
    registration = _registration("camera", events)
    first = _context(
        tmp_path,
        {"id": "one", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 1}},
        {"id": "two", "enabled": True, "configs": {"other": {}}, "metadata": {"v": 1}},
    )
    manager = PluginManager([registration], first)
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {"id": "one", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 1}},
            {"id": "two", "enabled": True, "configs": {"other": {}}, "metadata": {"v": 2}},
        ),
    )

    assert events == ["start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_changed_device_id_ignores_unrelated_inventory_drift(tmp_path):
    events: list[str] = []
    registration = _registration("camera", events)
    manager = PluginManager(
        [registration],
        _context(
            tmp_path,
            {"id": "one", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 1}},
            {"id": "two", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 1}},
        ),
    )
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {"id": "one", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 2}},
            {"id": "two", "enabled": True, "configs": {"camera": {}}, "metadata": {"v": 1}},
        ),
        changed_device_id="two",
    )

    assert events == ["start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_concurrent_inventory_writes_each_reconcile_their_own_plugin(tmp_path):
    events: list[str] = []
    first = _registration("first", events, activation_config_type="first")
    second = _registration("second", events, activation_config_type="second")
    initial = _context(
        tmp_path,
        {"id": "one", "enabled": True, "configs": {"first": {}}, "name": "old one"},
        {"id": "two", "enabled": True, "configs": {"second": {}}, "name": "old two"},
    )
    manager = PluginManager([first, second], initial)
    await manager.start()

    # Both writes are visible before either save callback acquires the lock.
    saved = _context(
        tmp_path,
        {"id": "one", "enabled": True, "configs": {"first": {}}, "name": "new one"},
        {"id": "two", "enabled": True, "configs": {"second": {}}, "name": "new two"},
    )
    await manager.reconcile([first, second], saved, changed_device_id="two")
    await manager.reconcile([first, second], saved, changed_device_id="one")

    assert events == [
        "start:first",
        "start:second",
        "stop:second",
        "start:second",
        "stop:first",
        "start:first",
    ]
    await manager.stop()


@pytest.mark.asyncio
async def test_inventory_fields_limit_shared_plugin_restart_inputs(tmp_path):
    events: list[str] = []
    registration = _registration(
        "ftp",
        events,
        activation_config_type="",
        inventory_scope="all",
        inventory_fields=("id", "ip_address", "device_type"),
    )
    device = {"id": "one", "ip_address": "192.0.2.1", "device_type": "camera", "metadata": {"v": 1}}
    manager = PluginManager([registration], _context(tmp_path, device))
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(tmp_path, {**device, "metadata": {"v": 2}}),
    )
    assert events == ["start:ftp"]

    await manager.reconcile(
        [registration],
        _context(tmp_path, {**device, "ip_address": "192.0.2.2"}),
    )
    assert events == ["start:ftp", "stop:ftp", "start:ftp"]
    await manager.stop()


@pytest.mark.asyncio
async def test_dotted_inventory_fields_ignore_core_only_edits_and_copy_nested_values(tmp_path):
    events: list[str] = []
    registration = _registration(
        "camera",
        events,
        inventory_fields=("id", "area_id", "configs.camera"),
    )
    device = {
        "id": "one",
        "name": "Original name",
        "area_id": "gate",
        "activity_window_seconds": 30,
        "configs": {"camera": {"settings": {"port": 1}}},
    }
    context = _context(tmp_path, device)
    manager = PluginManager([registration], context)
    await manager.start()

    # Core-only changes are not runtime inputs for this integration.
    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {
                **device,
                "name": "Renamed",
                "activity_window_seconds": 90,
            },
        ),
        changed_device_id="one",
    )
    assert events == ["start:camera"]

    # A nested value is copied into the baseline rather than retaining a
    # reference to the context mapping supplied by the caller.
    device["configs"]["camera"]["settings"]["port"] = 2
    await manager.reconcile(
        [registration],
        _context(tmp_path, device),
        changed_device_id="one",
    )
    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_selected_inventory_excludes_devices_needing_setup(tmp_path):
    events: list[str] = []
    registration = _registration("camera", events)
    manager = PluginManager(
        [registration],
        _context(
            tmp_path,
            {
                "id": "one",
                "enabled": True,
                "setup_state": "needs_setup",
                "configs": {"camera": {"port": 1}},
            },
        ),
    )
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {
                "id": "one",
                "enabled": True,
                "setup_state": "ready",
                "configs": {"camera": {"port": 1}},
            },
        ),
        changed_device_id="one",
    )

    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_sdk_camera_configuration_change_restarts_plugin_discovery(tmp_path):
    events = []
    registration = builtin_plugin_registry().registration("hikvision-sdk")
    assert registration is not None

    class ConfigPlugin:
        def __init__(self, context):
            device = context.configured_devices[0]
            sdk_config = device["configs"]["hikvision_sdk"]
            self.identity = (device["ip_address"], sdk_config["port"])
            self.plugin_status = PluginStatus(
                id=registration.id,
                name=registration.name,
                kind=registration.kind,
                state=PluginState.READY,
            )

        def status(self):
            return self.plugin_status

        async def start(self):
            events.append(("start", self.identity))

        async def stop(self):
            events.append(("stop", self.identity))

    registration = replace(registration, factory=ConfigPlugin)
    initial_device = {
        "id": "front-camera",
        "device_type": "camera",
        "area_id": "front",
        "ip_address": "192.0.2.10",
        "username": "camera-user",
        "password": "camera-password",
        "enabled": True,
        "configs": {"hikvision_sdk": {"port": 8000}},
    }
    manager = PluginManager([registration], _context(tmp_path, initial_device))
    await manager.start()

    changed_device = {
        **initial_device,
        "ip_address": "192.0.2.11",
        "configs": {"hikvision_sdk": {"port": 9000}},
    }
    await manager.reconcile(
        [registration],
        _context(tmp_path, changed_device),
        changed_device_id="front-camera",
    )

    assert events == [
        ("start", ("192.0.2.10", 8000)),
        ("stop", ("192.0.2.10", 8000)),
        ("start", ("192.0.2.11", 9000)),
    ]
    await manager.stop()


@pytest.mark.asyncio
async def test_external_projection_uses_public_device_fields_only(tmp_path):
    events: list[str] = []
    registration = _registration(
        "example.plugin",
        events,
        activation_config_type="",
        inventory_fields=(
            "id",
            "name",
            "device_type",
            "area_id",
            "ip_address",
            "username",
            "password",
            "configs.example.plugin",
        ),
    )
    device = {
        "id": "one",
        "name": "Sensor",
        "device_type": "sensor",
        "area_id": "gate",
        "ip_address": "192.0.2.1",
        "username": "operator",
        "password": "secret",
        "metadata": {"internal": 1},
        "configs": {
            "example.plugin": {"settings": {"mode": "normal"}},
            "video": {"settings": {"recording_source_id": "other"}},
        },
    }
    registration = replace(registration, configured_device_ids=("one",))
    manager = PluginManager([registration], _context(tmp_path, device))
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {
                **device,
                "metadata": {"internal": 2},
                "configs": {
                    **device["configs"],
                    "video": {"settings": {"recording_source_id": "new"}},
                },
            },
        ),
        changed_device_id="one",
    )
    assert events == ["start:example.plugin"]

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {
                **device,
                "name": "Renamed",
                "configs": {
                    "example.plugin": {"settings": {"mode": "fast"}},
                    "video": {"settings": {"recording_source_id": "new"}},
                },
            },
        ),
        changed_device_id="one",
    )
    assert events == [
        "start:example.plugin",
        "stop:example.plugin",
        "start:example.plugin",
    ]
    await manager.stop()


@pytest.mark.asyncio
async def test_reconcile_adds_and_removes_only_affected_plugins(tmp_path):
    events: list[str] = []
    first = _registration("first", events)
    second = _registration("second", events)
    manager = PluginManager([first], _context(tmp_path))
    await manager.start()

    await manager.reconcile([first, second], _context(tmp_path))
    assert events == ["start:first", "start:second"]

    await manager.reconcile([second], _context(tmp_path))
    assert events == ["start:first", "start:second", "stop:first"]
    await manager.stop()


@pytest.mark.asyncio
async def test_nested_context_mutation_does_not_mask_a_later_change(tmp_path):
    events: list[str] = []

    def mutating_factory(context: PluginContext):
        context.configured_devices[0]["configs"]["camera"]["nested"]["value"] = 99
        return _Plugin("camera", events)

    registration = _registration("camera", events, factory=mutating_factory)
    device = {
        "id": "one",
        "enabled": True,
        "configs": {"camera": {"nested": {"value": 1}}},
    }
    manager = PluginManager([registration], _context(tmp_path, device))
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(
            tmp_path,
            {"id": "one", "enabled": True, "configs": {"camera": {"nested": {"value": 2}}}},
        ),
    )

    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_changed_selected_device_restarts_plugin(tmp_path):
    events: list[str] = []
    registration = _registration("camera", events)
    manager = PluginManager(
        [registration],
        _context(tmp_path, {"id": "one", "enabled": True, "configs": {"camera": {"port": 1}}}),
    )
    await manager.start()

    await manager.reconcile(
        [registration],
        _context(tmp_path, {"id": "one", "enabled": True, "configs": {"camera": {"port": 2}}}),
    )

    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_changed_plugin_failure_does_not_stop_unchanged_plugins(tmp_path):
    events: list[str] = []
    stable = _registration("stable", events)

    def broken_factory(_context: PluginContext):
        events.append("load:broken")
        raise RuntimeError("broken")

    broken = _registration("broken", events, factory=broken_factory)
    manager = PluginManager([stable], _context(tmp_path))
    await manager.start()

    await manager.reconcile([stable, broken], _context(tmp_path))

    assert events == ["start:stable", "load:broken"]
    assert [status["id"] for status in manager.statuses()] == ["stable", "broken"]
    assert manager.statuses()[1]["state"] == "failed"
    await manager.stop()


@pytest.mark.asyncio
async def test_registration_change_restarts_without_inventory_change(tmp_path):
    events: list[str] = []
    original = _registration("camera", events)
    changed = replace(original, installed_version="2")
    manager = PluginManager([original], _context(tmp_path))
    await manager.start()

    await manager.reconcile([changed], _context(tmp_path))

    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_replacement_factory_with_same_qualname_restarts_plugin(tmp_path):
    events: list[str] = []
    first = _registration("camera", events)
    second = _registration("camera", events)
    assert first.factory.__qualname__ == second.factory.__qualname__
    assert first != second
    manager = PluginManager([first], _context(tmp_path))
    await manager.start()

    await manager.reconcile([second], _context(tmp_path))

    assert events == ["start:camera", "stop:camera", "start:camera"]
    await manager.stop()


@pytest.mark.asyncio
async def test_cancelled_changed_start_is_retried_without_stopping_unchanged_plugins(tmp_path):
    events: list[str] = []
    stable = _registration("stable", events)
    original = _registration("camera", events)
    started = asyncio.Event()
    calls = 0

    def replacement_factory(_context: PluginContext):
        nonlocal calls
        calls += 1
        return _BlockingPlugin("camera", events, started, block=calls == 1)

    replacement = replace(original, factory=replacement_factory, installed_version="2")
    manager = PluginManager([stable, original], _context(tmp_path))
    await manager.start()

    task = asyncio.create_task(manager.reconcile([stable, replacement], _context(tmp_path)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager.statuses()[1]["state"] == PluginState.FAILED
    assert "interrupted" in manager.statuses()[1]["error"]

    await manager.reconcile([stable, replacement], _context(tmp_path))

    assert events == [
        "start:stable",
        "start:camera",
        "stop:camera",
        "start:camera",
        "stop:camera",
        "start:camera",
    ]
    await manager.stop()


class _SuccessfulSdkProbe:
    async def run(self, *_args, **_kwargs):
        return ProbeResult(payload={"ok": True, "version": "6.1.9.48"})

    async def stop(self):
        return None


def _install_sdk_stub(plugins_dir: Path) -> None:
    plugin_dir = plugins_dir / "hikvision-sdk"
    (plugin_dir / "HCNetSDKCom").mkdir(parents=True, exist_ok=True)
    header = bytearray(20)
    header[:4] = b"\x7fELF"
    header[4] = 2
    header[5] = 1
    header[18:20] = (62).to_bytes(2, "little")
    (plugin_dir / "libhcnetsdk.so").write_bytes(header)
    for library in ("libHCCore.so", "libhpr.so", "HCNetSDKCom/libHCAlarm.so"):
        (plugin_dir / library).write_bytes(b"test sdk stub")


def _real_sdk_registration(command_for_port, plugins, workers):
    registration = builtin_plugin_registry().registration("hikvision-sdk")
    assert registration is not None

    def create_plugin(context: PluginContext):
        def create_worker(plugin_path, config, media_registry):
            worker = HikvisionSDKVideoWorker(
                plugin_path,
                config,
                media_registry,
                command=command_for_port(config.port),
            )
            workers.append(worker)
            return worker

        plugin = HikvisionSDKPlugin(
            context,
            runner=_SuccessfulSdkProbe(),
            probe_command=lambda _path: ("unused-fake-probe",),
            video_worker_factory=create_worker,
            host_machine="amd64",
        )
        plugins.append(plugin)
        return plugin

    return replace(registration, factory=create_plugin)


def _sdk_device(port: int) -> dict[str, object]:
    return {
        "id": "garage-camera",
        "name": "Garage camera",
        "device_type": "camera",
        "area_id": "garage",
        "ip_address": "192.0.2.20",
        "username": "camera-user",
        "password": "camera-password",
        "enabled": True,
        "configs": {"hikvision_sdk": {"port": port}},
    }


def _sdk_context(tmp_path: Path, media_registry: MediaRegistry, device) -> PluginContext:
    return PluginContext(
        tmp_path / "plugins",
        (device,),
        media_registry=media_registry,
    )


def _sdk_stream(codec: str = "h264") -> dict[str, object]:
    return {
        "variant": "main",
        "stream_type": 0,
        "codec": codec,
        "width": 1920,
        "height": 1080,
        "frame_rate": 25,
    }


def _sdk_ready_line(streams: list[dict[str, object]]) -> str:
    return MESSAGE_PREFIX + json.dumps({"type": "ready", "streams": streams}, separators=(",", ":"))


def _sdk_message_line(message: dict[str, object]) -> str:
    return MESSAGE_PREFIX + json.dumps(message, separators=(",", ":"))


def _basic_sdk_worker_command(
    streams: list[dict[str, object]],
    *,
    packet: bytes | None = None,
    start_marker: Path | None = None,
    ready_marker: Path | None = None,
    ready_delay: float = 0,
) -> list[str]:
    lines = [
        "import json, pathlib, sys, time",
        "sys.stdin.readline()",
        f"print({_sdk_ready_line(streams)!r}, flush=True)",
    ]
    if ready_marker is not None:
        lines.append(f"pathlib.Path({str(ready_marker)!r}).write_text('ready')")
    if ready_delay:
        lines.append(f"time.sleep({ready_delay!r})")
    lines.extend(
        (
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
        )
    )
    if start_marker is not None:
        lines.append(f"        pathlib.Path({str(start_marker)!r}).write_text('started')")
    lines.append(f"        print({_sdk_message_line({'type': 'preview_started'})!r}, flush=True)")
    if packet is not None:
        video = {
            "type": "video",
            "length": len(packet),
            "payload": base64.b64encode(packet).decode(),
        }
        lines.append(f"        print({_sdk_message_line(video)!r}, flush=True)")
    lines.extend(
        (
            "    elif command.get('type') == 'stop':",
            f"        print({_sdk_message_line({'type': 'preview_stopped'})!r}, flush=True)",
            "        break",
        )
    )
    return [sys.executable, "-c", "\n".join(lines)]


def _delayed_capture_stop_command(
    streams: list[dict[str, object]],
    process_count: Path,
    capture_started: Path,
    capture_eof: Path,
) -> list[str]:
    ready = _sdk_ready_line(streams)
    preview_started = _sdk_message_line({"type": "preview_started"})
    preview_stopped = _sdk_message_line({"type": "preview_stopped"})
    script = "\n".join(
        (
            "import json, pathlib, sys, time",
            f"count_file = pathlib.Path({str(process_count)!r})",
            "count = int(count_file.read_text()) if count_file.exists() else 0",
            "count_file.write_text(str(count + 1))",
            "sys.stdin.readline()",
            f"print({ready!r}, flush=True)",
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
            "        if count == 1:",
            f"            pathlib.Path({str(capture_started)!r}).write_text('started')",
            f"        print({preview_started!r}, flush=True)",
            "    elif command.get('type') == 'stop':",
            f"        print({preview_stopped!r}, flush=True)",
            "        break",
            "if count == 1:",
            f"    pathlib.Path({str(capture_eof)!r}).write_text('eof')",
            "    time.sleep(0.3)",
        )
    )
    return [sys.executable, "-c", script]


def _capability_revision_command(
    process_count: Path,
    original: dict[str, object],
    changed: dict[str, object],
    packet: bytes,
) -> list[str]:
    encoded = base64.b64encode(packet).decode()
    video = {
        "type": "video",
        "length": len(packet),
        "payload": encoded,
    }
    original_line = _sdk_ready_line([original])
    changed_line = _sdk_ready_line([changed])
    preview_started = _sdk_message_line({"type": "preview_started"})
    preview_stopped = _sdk_message_line({"type": "preview_stopped"})
    video_line = _sdk_message_line(video)
    script = "\n".join(
        (
            "import json, pathlib, sys",
            f"count_file = pathlib.Path({str(process_count)!r})",
            "count = int(count_file.read_text()) if count_file.exists() else 0",
            "count_file.write_text(str(count + 1))",
            "sys.stdin.readline()",
            f"print({original_line!r} if count < 2 else {changed_line!r}, flush=True)",
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
            f"        print({preview_started!r}, flush=True)",
            "        if count == 1:",
            f"            print({video_line!r}, flush=True)",
            "    elif command.get('type') == 'stop':",
            f"        print({preview_stopped!r}, flush=True)",
            "        break",
        )
    )
    return [sys.executable, "-c", script]


def _other_media_registration(device_id: str) -> PluginRegistration:
    class OtherMediaPlugin:
        def __init__(self, context: PluginContext):
            self._registry = context.media_registry
            self._status = PluginStatus(
                id="other-camera-media",
                name="Other camera media",
                kind="device-integration",
                state=PluginState.READY,
            )

        def status(self):
            return self._status

        async def start(self):
            assert self._registry is not None
            self._registry.register(
                CameraMedia(
                    device_id=device_id,
                    stream_uri="rtsp://192.0.2.21/stream",
                    source="other-camera-media",
                    video_source=VideoSourceDescriptor(
                        id="other:main",
                        name="Other provider Main stream",
                        provider="Other provider",
                        protocol="RTSP",
                    ),
                )
            )

        async def stop(self):
            if self._registry is not None:
                self._registry.unregister(device_id, source="other-camera-media")

    return PluginRegistration(
        id="other-camera-media",
        name="Other camera media",
        kind="device-integration",
        activation_config_type="other-camera-media",
        factory=OtherMediaPlugin,
        explicitly_enabled=True,
        inventory_scope="none",
    )


@pytest.mark.asyncio
async def test_manager_reconfiguration_unregisters_sdk_source_before_capture_cleanup(
    tmp_path,
):
    media = MediaRegistry()
    plugins = []
    workers = []
    process_count = tmp_path / "old-worker-count"
    capture_started = tmp_path / "old-capture-started"
    capture_eof = tmp_path / "old-capture-eof"
    streams = [_sdk_stream()]
    commands = {
        8000: _delayed_capture_stop_command(
            streams,
            process_count,
            capture_started,
            capture_eof,
        ),
        8001: _basic_sdk_worker_command(streams),
    }
    registration = _real_sdk_registration(commands.__getitem__, plugins, workers)
    _install_sdk_stub(tmp_path / "plugins")
    manager = PluginManager(
        [registration],
        _sdk_context(tmp_path, media, _sdk_device(8000)),
    )
    await manager.start()

    old_worker = workers[0]
    source = media.get("garage-camera", source_id="hikvision-sdk:main")
    assert source is not None and source.video_handler is not None
    capture = asyncio.create_task(source.video_handler(lambda _chunk: asyncio.sleep(0)))
    for _ in range(200):
        if capture_started.exists():
            break
        await asyncio.sleep(0.01)
    assert capture_started.exists()
    old_process = old_worker._process
    assert old_process is not None

    reconcile = asyncio.create_task(
        manager.reconcile(
            [registration],
            _sdk_context(tmp_path, media, _sdk_device(8001)),
            changed_device_id="garage-camera",
        )
    )
    for _ in range(200):
        if capture_eof.exists():
            break
        await asyncio.sleep(0.01)
    assert capture_eof.exists()
    assert old_process.returncode is None
    assert media.video_sources("garage-camera") == ()

    await asyncio.wait_for(reconcile, timeout=3)
    await asyncio.gather(capture, return_exceptions=True)
    assert old_worker._process is None
    assert media.source_id("garage-camera") == "hikvision-sdk:main"
    await manager.stop()


@pytest.mark.asyncio
async def test_stopped_replacement_does_not_publish_delayed_discovery(tmp_path, monkeypatch):
    from episode.plugins.hikvision.sdk import video_runtime

    monkeypatch.setattr(video_runtime, "VIDEO_STOP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(video_runtime, "VIDEO_TERMINATE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(video_runtime, "VIDEO_KILL_TIMEOUT_SECONDS", 0.05)
    media = MediaRegistry()
    plugins = []
    workers = []
    ready = tmp_path / "replacement-discovery-ready"
    commands = {
        8000: _basic_sdk_worker_command([_sdk_stream()]),
        9000: _basic_sdk_worker_command([_sdk_stream()], ready_marker=ready, ready_delay=60),
    }
    registration = _real_sdk_registration(commands.__getitem__, plugins, workers)
    _install_sdk_stub(tmp_path / "plugins")
    manager = PluginManager(
        [registration],
        _sdk_context(tmp_path, media, _sdk_device(8000)),
    )
    await manager.start()

    reconcile = asyncio.create_task(
        manager.reconcile(
            [registration],
            _sdk_context(tmp_path, media, _sdk_device(9000)),
            changed_device_id="garage-camera",
        )
    )
    for _ in range(200):
        if ready.exists() and len(plugins) == 2:
            break
        await asyncio.sleep(0.01)
    assert ready.exists()
    replacement = plugins[1]
    replacement_worker = workers[1]
    assert replacement_worker._process is not None
    assert replacement_worker._process.returncode is None
    assert media.video_sources("garage-camera") == ()

    await asyncio.wait_for(replacement.stop(), timeout=3)
    await asyncio.wait_for(reconcile, timeout=3)

    assert replacement_worker._process is None
    assert media.video_sources("garage-camera") == ()
    assert replacement.status().state != PluginState.READY
    assert manager.statuses()[0]["state"] == PluginState.FAILED.value
    await manager.stop()


@pytest.mark.asyncio
async def test_sdk_automatic_source_survives_capture_and_withdraws_incompatible_main(
    tmp_path,
):
    media = MediaRegistry()
    plugins = []
    workers = []
    process_count = tmp_path / "capability-worker-count"
    original = _sdk_stream("h264")
    changed = _sdk_stream("hevc")
    command = _capability_revision_command(
        process_count,
        original,
        changed,
        b"\x00\x00\x00\x01\x65test-packet",
    )
    registration = _real_sdk_registration(lambda _port: command, plugins, workers)
    _install_sdk_stub(tmp_path / "plugins")
    manager = PluginManager(
        [registration, _other_media_registration("garage-camera")],
        _sdk_context(tmp_path, media, _sdk_device(8000)),
    )
    await manager.start()

    sdk_main = media.get("garage-camera", source_id="hikvision-sdk:main")
    other_source = media.get("garage-camera", source_id="other:main")
    assert sdk_main is not None and sdk_main.video_handler is not None
    assert other_source is not None
    assert media.get("garage-camera") is sdk_main
    assert media.source_id("garage-camera") == "hikvision-sdk:main"
    descriptors = {source.id: source for source in media.video_sources("garage-camera")}
    assert descriptors["hikvision-sdk:main"].default is True

    packet_received = asyncio.Event()

    async def push(_chunk):
        packet_received.set()

    capture = asyncio.create_task(sdk_main.video_handler(push))
    await asyncio.wait_for(packet_received.wait(), timeout=2)
    capture.cancel()
    await asyncio.wait_for(asyncio.gather(capture, return_exceptions=True), timeout=2)

    assert media.get("garage-camera") is sdk_main
    assert media.get("garage-camera", source_id="hikvision-sdk:main") is sdk_main
    assert media.source_id("garage-camera") == "hikvision-sdk:main"
    descriptors = {source.id: source for source in media.video_sources("garage-camera")}
    assert descriptors["hikvision-sdk:main"].default is True

    with pytest.raises(RuntimeError, match="selected source is unavailable"):
        await sdk_main.video_handler(push)

    assert media.get("garage-camera", source_id="hikvision-sdk:main") is None
    assert media.get("garage-camera", source_id="other:main") is other_source
    assert "other:main" in {source.id for source in media.video_sources("garage-camera")}
    assert "hikvision-sdk:main" not in workers[0].status().details["available_sources"]
    await manager.stop()
