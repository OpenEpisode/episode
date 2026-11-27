from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from episode.plugins.hikvision.sdk import video_runtime
from episode.plugins.hikvision.sdk import video_worker as video_worker_module
from episode.plugins.hikvision.sdk.runtime import SDKDeviceConfig
from episode.plugins.hikvision.sdk.video_runtime import HikvisionSDKVideoWorker
from episode.plugins.hikvision.sdk.video_worker import (
    MESSAGE_PREFIX,
    NET_DVR_COMPRESSIONCFG_V30,
    stream_capabilities,
)
from episode.plugins.models import PluginInstanceState
from episode.recording.engine import RecordingEngine


def _config() -> SDKDeviceConfig:
    return SDKDeviceConfig(
        id="garage-camera",
        name="Garage Camera",
        area_id="garage",
        address="192.0.2.20",
        port=8000,
        username="camera-user",
        password="camera-password",
    )


class FakeMediaRegistry:
    def __init__(self):
        self.sources = {}

    def register(self, source):
        self.sources[source.video_source.id] = source

    def get(self, device_id, *, source_id=None):
        return self.sources.get(source_id)

    def unregister(self, device_id, *, source=None):
        self.sources = {
            source_id: media
            for source_id, media in self.sources.items()
            if source is not None and media.source != source
        }


def _worker_command(stream_bytes: bytes) -> list[str]:
    ready = {
        "type": "ready",
        "device_info": {
            "manufacturer": "Hikvision",
            "model": "DS-2CD2347G2",
            "firmware_version": "V5.7.1",
        },
        "streams": [
            {
                "variant": "main",
                "stream_type": 0,
                "codec": "h264",
                "width": 2560,
                "height": 1440,
                "frame_rate": 25,
            },
            {
                "variant": "sub",
                "stream_type": 1,
                "codec": "hevc",
                "width": 640,
                "height": 360,
                "frame_rate": 15,
            },
        ],
    }
    video = {
        "type": "video",
        "length": len(stream_bytes),
        "payload": base64.b64encode(stream_bytes).decode(),
    }
    started = MESSAGE_PREFIX + json.dumps(
        {"type": "preview_started", "stream_type": 0},
        separators=(",", ":"),
    )
    packet_message = MESSAGE_PREFIX + json.dumps(video, separators=(",", ":"))
    stopped = MESSAGE_PREFIX + json.dumps({"type": "preview_stopped"}, separators=(",", ":"))
    script = "\n".join(
        (
            "import json, sys",
            "sys.stdin.readline()",
            f"print({MESSAGE_PREFIX + json.dumps(ready, separators=(',', ':'))!r}, flush=True)",
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
            f"        print({started!r}, flush=True)",
            f"        print({packet_message!r}, flush=True)",
            "    elif command.get('type') == 'stop':",
            f"        print({stopped!r}, flush=True)",
            "        break",
        )
    )
    return [sys.executable, "-c", script]


def _simple_worker_command(*body: str) -> list[str]:
    """Build a worker child that consumes the JSON config before running ``body``."""
    script = "\n".join(("import json, sys, time", "config_line = sys.stdin.readline()", *body))
    return [sys.executable, "-c", script]


def _ready_line(streams: list[dict[str, object]] | None = None) -> str:
    if streams is None:
        streams = [
            {
                "variant": "main",
                "stream_type": 0,
                "codec": "h264",
                "width": 2560,
                "height": 1440,
                "frame_rate": 25,
            }
        ]
    return MESSAGE_PREFIX + json.dumps({"type": "ready", "streams": streams}, separators=(",", ":"))


def _message_source(message: dict[str, object]) -> str:
    payload = MESSAGE_PREFIX + json.dumps(message, separators=(",", ":"))
    return f"print({payload!r}, flush=True)"


async def _wait_for_process(worker: HikvisionSDKVideoWorker) -> asyncio.subprocess.Process:
    for _ in range(100):
        if worker._process is not None:
            return worker._process
        await asyncio.sleep(0.01)
    raise AssertionError("HCNetSDK worker child did not start")


@pytest.mark.asyncio
async def test_camera_video_worker_registers_sources_and_feeds_recording(tmp_path):
    registry = FakeMediaRegistry()
    packet = b"\x00\x00\x00\x01\x65sample-h264-access-unit"
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_worker_command(packet),
    )

    assert await worker.start()
    assert worker.status().state == PluginInstanceState.RUNNING
    assert worker.status().device_info.model == "DS-2CD2347G2"
    assert worker.status().details["availability"] == "available_on_demand"
    assert worker.status().details["active_connection"] is False
    assert worker.status().details["capture_active"] is False
    assert worker.status().details["last_verification"] is not None
    assert set(registry.sources) == {"hikvision-sdk:main", "hikvision-sdk:sub"}
    assert registry.sources["hikvision-sdk:main"].codec_hint == "h264"
    assert registry.sources["hikvision-sdk:sub"].codec_hint == "hevc"
    assert registry.sources["hikvision-sdk:main"].video_source.width == 2560
    assert registry.sources["hikvision-sdk:sub"].video_source.frame_rate == 15

    pushed = []
    packet_pushed = asyncio.Event()

    async def push(chunk):
        pushed.append(chunk)
        packet_pushed.set()

    capture = asyncio.create_task(registry.sources["hikvision-sdk:main"].video_handler(push))
    await asyncio.wait_for(packet_pushed.wait(), timeout=2)
    assert worker.status().details["active_connection"] is True
    assert worker.status().details["capture_active"] is True
    capture.cancel()
    await asyncio.gather(capture, return_exceptions=True)

    assert pushed == [packet]
    assert worker.status().details["active_connection"] is False
    assert worker.status().details["capture_active"] is False
    await worker.stop()
    assert worker.status().state == PluginInstanceState.STOPPED
    assert registry.sources == {}


@pytest.mark.asyncio
async def test_stopping_video_worker_releases_active_recorder_handler(tmp_path):
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        FakeMediaRegistry(),
        command=_worker_command(b"\x00\x00\x00\x01\x65sample-h264-access-unit"),
    )
    assert await worker.start()

    pushed = asyncio.Event()

    async def push(_chunk):
        pushed.set()

    handler = asyncio.create_task(
        worker._handler_for(0)(push),
    )
    await asyncio.wait_for(pushed.wait(), timeout=2)
    await worker.stop()

    result = await asyncio.wait_for(asyncio.gather(handler, return_exceptions=True), timeout=2)
    assert isinstance(result[0], RuntimeError)
    assert worker._process is None


@pytest.mark.asyncio
async def test_crashed_video_worker_keeps_discovered_sources_available(tmp_path):
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_worker_command(b"\x00\x00\x00\x01\x65sample-h264-access-unit"),
    )
    assert await worker.start()
    assert registry.sources

    handler = asyncio.create_task(worker._handler_for(0)(lambda _chunk: asyncio.sleep(0)))
    await asyncio.sleep(0.1)
    assert worker._process is not None
    worker._process.kill()
    result = await asyncio.wait_for(asyncio.gather(handler, return_exceptions=True), timeout=2)

    assert isinstance(result[0], RuntimeError)
    assert set(registry.sources) == {"hikvision-sdk:main", "hikvision-sdk:sub"}
    assert worker.status().state == PluginInstanceState.RUNNING
    assert worker.status().details["last_capture_failure"]
    await worker.stop()


@pytest.mark.asyncio
async def test_discovery_exits_and_repeated_captures_use_fresh_children(tmp_path):
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_worker_command(b"\x00\x00\x00\x01\x65sample-h264-access-unit"),
    )
    assert await worker.start()
    assert worker._process is None
    assert registry.sources

    pids = []
    for _ in range(2):
        pushed = asyncio.Event()

        async def push(_chunk):
            pushed.set()

        capture = asyncio.create_task(registry.sources["hikvision-sdk:main"].video_handler(push))
        await asyncio.wait_for(pushed.wait(), timeout=2)
        assert worker._process is not None
        pids.append(worker._process.pid)
        capture.cancel()
        await asyncio.gather(capture, return_exceptions=True)
        assert worker._process is None
        assert registry.sources

    assert pids[0] != pids[1]
    await worker.stop()


@pytest.mark.asyncio
async def test_refreshed_worker_does_not_publish_sources_before_discovery_reaps(tmp_path):
    registry = FakeMediaRegistry()
    previous = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_worker_command(b"packet"),
    )
    assert await previous.start()
    assert registry.sources
    await previous.stop()
    assert registry.sources == {}

    marker = tmp_path / "refresh-discovery-ready"
    replacement = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_simple_worker_command(
            f"print({_ready_line()!r}, flush=True)",
            f"open({str(marker)!r}, 'w').close()",
            "time.sleep(0.25)",
        ),
    )
    startup = asyncio.create_task(replacement.start())
    process = await _wait_for_process(replacement)
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    assert marker.exists()
    await asyncio.sleep(0.02)

    assert process.returncode is None
    assert registry.sources == {}
    assert await asyncio.wait_for(startup, timeout=2)
    assert registry.sources
    await replacement.stop()


def _backpressured_capture_command(marker: Path, packet: bytes) -> list[str]:
    encoded = base64.b64encode(packet).decode()
    packet_message = {
        "type": "video",
        "length": len(packet),
        "payload": encoded,
    }
    packet_line = MESSAGE_PREFIX + json.dumps(packet_message, separators=(",", ":"))
    ready_line = _ready_line()
    started_line = MESSAGE_PREFIX + json.dumps({"type": "preview_started"}, separators=(",", ":"))
    stopped_line = MESSAGE_PREFIX + json.dumps({"type": "preview_stopped"}, separators=(",", ":"))
    script = "\n".join(
        (
            "import json, pathlib, signal, sys",
            f"marker = pathlib.Path({str(marker)!r})",
            "count = int(marker.read_text()) if marker.exists() else 0",
            "marker.write_text(str(count + 1))",
            "sys.stdin.readline()",
            f"print({ready_line!r}, flush=True)",
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
            f"        print({started_line!r}, flush=True)",
            "        if count == 1:",
            "            signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            "            for _ in range(100000):",
            f"                print({packet_line!r}, flush=True)",
            f"            pathlib.Path({str(marker) + '.flooded'!r}).write_text('done')",
            "        else:",
            f"            print({packet_line!r}, flush=True)",
            "    elif command.get('type') == 'stop':",
            f"        print({stopped_line!r}, flush=True)",
            "        break",
        )
    )
    return [sys.executable, "-c", script]


@pytest.mark.asyncio
async def test_recorder_stop_helpers_finish_repeated_cancel_with_full_video_queue(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(video_runtime, "VIDEO_STOP_TIMEOUT_SECONDS", 0.05)
    marker = tmp_path / "capture-process-count"
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_backpressured_capture_command(marker, b"packet"),
    )
    assert await worker.start()

    push_started = asyncio.Event()

    async def block_recorder(_chunk):
        push_started.set()
        await asyncio.Event().wait()

    handler = asyncio.create_task(
        registry.sources["hikvision-sdk:main"].video_handler(block_recorder)
    )
    process = await _wait_for_process(worker)
    for _ in range(200):
        queue = worker._video_queue
        if queue is not None and queue.full() and queue._putters:
            break
        await asyncio.sleep(0.01)
    assert push_started.is_set()
    assert worker._video_queue is not None
    assert worker._video_queue.full()
    assert worker._video_queue._putters
    assert process.returncode is None
    assert not Path(str(marker) + ".flooded").exists()

    recording = SimpleNamespace(
        video_handler=block_recorder,
        handler_task=handler,
        proc=None,
        feed=None,
        stop_signaled_proc=None,
    )
    RecordingEngine._graceful_signal_process(recording)
    stop = asyncio.create_task(RecordingEngine._await_handler_stop(recording))
    try:
        await asyncio.wait_for(asyncio.shield(stop), timeout=5)
    finally:
        if not stop.done():
            stop.cancel()
        if not handler.done():
            handler.cancel()
        reader = worker._reader_task
        if reader is not None and not reader.done():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if process.returncode is None:
            process.kill()
        if process.stdout is not None:
            await process.stdout.read()
        await process.wait()
        await asyncio.gather(stop, handler, return_exceptions=True)
        if worker._process is not None:
            await worker._finish_process()

    assert handler.done()
    assert worker._process is None
    assert recording.handler_task is None

    pushed = asyncio.Event()

    async def push_next(_chunk):
        pushed.set()

    next_capture = asyncio.create_task(
        registry.sources["hikvision-sdk:main"].video_handler(push_next)
    )
    await asyncio.wait_for(pushed.wait(), timeout=2)
    next_capture.cancel()
    await asyncio.wait_for(asyncio.gather(next_capture, return_exceptions=True), timeout=2)
    assert worker._process is None
    await worker.stop()


@pytest.mark.asyncio
async def test_repeated_start_does_not_repeat_discovery(tmp_path):
    marker = tmp_path / "discoveries"
    stream = {
        "variant": "main",
        "stream_type": 0,
        "codec": "h264",
        "width": 1920,
        "height": 1080,
        "frame_rate": 25,
    }
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        registry,
        command=_changing_worker_command(marker, stream, stream, b"packet"),
    )

    assert await worker.start()
    assert marker.read_text() == "1"
    assert await worker.start()
    assert marker.read_text() == "1"
    assert worker._process is None
    await worker.stop()


@pytest.mark.asyncio
async def test_capture_rejects_changed_stream_before_preview(tmp_path):
    marker = tmp_path / "starts"
    packet = b"\x00\x00\x00\x01\x65packet"
    first = {
        "variant": "main",
        "stream_type": 0,
        "codec": "h264",
        "width": 2560,
        "height": 1440,
        "frame_rate": 25,
    }
    changed = {**first, "codec": "hevc"}
    command = _changing_worker_command(marker, first, changed, packet)
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()

    capture = registry.sources["hikvision-sdk:main"].video_handler
    with pytest.raises(RuntimeError, match="selected source is unavailable"):
        await capture(lambda _chunk: asyncio.sleep(0))
    assert worker._process is None
    assert registry.sources == {}
    assert worker.status().state == PluginInstanceState.RUNNING
    assert worker.status().details["last_capture_failure"]
    assert worker.status().details["available_sources"] == []
    assert "hikvision-sdk:main" in worker.status().details["unavailable_sources"]
    await worker.stop()


def _changing_worker_command(
    marker: Path, first: dict[str, object], changed: dict[str, object], packet: bytes
) -> list[str]:
    encoded = base64.b64encode(packet).decode()
    script = "\n".join(
        (
            "import base64, json, pathlib, sys",
            f"marker = pathlib.Path({str(marker)!r})",
            "count = int(marker.read_text()) if marker.exists() else 0",
            "marker.write_text(str(count + 1))",
            "sys.stdin.readline()",
            f"stream = {first!r} if count == 0 else {changed!r}",
            "ready = {'type': 'ready', 'streams': [stream]}",
            f"packet = {{'type': 'video', 'length': {len(packet)}, 'payload': {encoded!r}}}",
            f"print({MESSAGE_PREFIX!r} + json.dumps(ready, separators=(',', ':')), flush=True)",
            "for line in sys.stdin:",
            "    command = json.loads(line)",
            "    if command.get('type') == 'start':",
            f"        {_message_source({'type': 'preview_started'})}",
            f"        print({MESSAGE_PREFIX!r} + json.dumps(packet, separators=(',', ':')), "
            "flush=True)",
            "    elif command.get('type') == 'stop':",
            f"        {_message_source({'type': 'preview_stopped'})}",
            "        break",
        )
    )
    return [sys.executable, "-c", script]


@pytest.mark.asyncio
async def test_login_failure_is_bounded_and_reaps_discovery_child(tmp_path):
    error = MESSAGE_PREFIX + json.dumps(
        {"type": "error", "stage": "login", "code": 7}, separators=(",", ":")
    )
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        FakeMediaRegistry(),
        command=_simple_worker_command(f"print({error!r}, flush=True)"),
    )

    assert await asyncio.wait_for(worker.start(), timeout=2) is False
    assert worker._process is None
    assert worker.status().state == PluginInstanceState.FAILED
    assert "7" in (worker.status().error or "")
    assert "camera-password" not in repr(worker.status())


@pytest.mark.asyncio
async def test_capture_login_failure_does_not_report_active_connection(tmp_path):
    marker = tmp_path / "worker-count"
    command = _capture_login_failure_command(marker)
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()

    with pytest.raises(RuntimeError, match="login failed"):
        await registry.sources["hikvision-sdk:main"].video_handler(lambda _: None)

    assert worker._process is None
    assert registry.sources
    assert worker.status().details["active_connection"] is False
    assert worker.status().details["capture_active"] is False
    assert worker.status().details["last_capture_failure"]
    await worker.stop()


def _capture_login_failure_command(marker: Path) -> list[str]:
    error = MESSAGE_PREFIX + json.dumps(
        {"type": "error", "stage": "login", "code": 7}, separators=(",", ":")
    )
    script = "\n".join(
        (
            "import pathlib, sys",
            f"marker = pathlib.Path({str(marker)!r})",
            "count = int(marker.read_text()) if marker.exists() else 0",
            "marker.write_text(str(count + 1))",
            "sys.stdin.readline()",
            "if count == 0:",
            f"    print({_ready_line()!r}, flush=True)",
            "    for line in sys.stdin: pass",
            "else:",
            f"    print({error!r}, flush=True)",
        )
    )
    return [sys.executable, "-c", script]


@pytest.mark.asyncio
async def test_malformed_discovery_reply_fails_and_reaps_child(tmp_path):
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        FakeMediaRegistry(),
        command=_simple_worker_command(f"print({MESSAGE_PREFIX + '{malformed'!r}, flush=True)"),
    )

    assert await asyncio.wait_for(worker.start(), timeout=2) is False
    assert worker._process is None
    assert worker.status().state == PluginInstanceState.FAILED
    assert "invalid data" in (worker.status().error or "")


@pytest.mark.asyncio
async def test_discovery_cancellation_reaps_child(tmp_path):
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        FakeMediaRegistry(),
        command=_simple_worker_command("time.sleep(60)"),
    )
    startup = asyncio.create_task(worker.start())
    await _wait_for_process(worker)
    startup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await startup
    assert worker._process is None


def _capture_waiting_command() -> list[str]:
    return _simple_worker_command(
        f"print({_ready_line()!r}, flush=True)",
        "for line in sys.stdin:",
        "    command = json.loads(line)",
        "    if command.get('type') == 'start':",
        f"        {_message_source({'type': 'preview_started'})}",
        "    elif command.get('type') == 'stop':",
        f"        {_message_source({'type': 'preview_stopped'})}",
        "        break",
    )


@pytest.mark.asyncio
async def test_capture_cancellation_reaps_child_and_keeps_sources(tmp_path):
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path, _config(), registry, command=_capture_waiting_command()
    )
    assert await worker.start()
    handler = asyncio.create_task(
        registry.sources["hikvision-sdk:main"].video_handler(lambda _: None)
    )
    await _wait_for_process(worker)
    handler.cancel()
    result = await asyncio.wait_for(asyncio.gather(handler, return_exceptions=True), timeout=2)
    assert isinstance(result[0], asyncio.CancelledError)
    assert worker._process is None
    assert registry.sources
    await worker.stop()


@pytest.mark.asyncio
async def test_shutdown_reaps_active_capture_and_unregisters_sources(tmp_path):
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path, _config(), registry, command=_capture_waiting_command()
    )
    assert await worker.start()
    handler = asyncio.create_task(
        registry.sources["hikvision-sdk:main"].video_handler(lambda _: None)
    )
    await _wait_for_process(worker)
    await worker.stop()
    result = await asyncio.wait_for(asyncio.gather(handler, return_exceptions=True), timeout=2)
    assert isinstance(result[0], (RuntimeError, ConnectionResetError))
    assert worker._process is None
    assert registry.sources == {}


@pytest.mark.asyncio
async def test_shutdown_wakes_capture_waiting_for_preview_start(tmp_path, monkeypatch):
    monkeypatch.setattr(video_runtime, "VIDEO_STOP_TIMEOUT_SECONDS", 0.05)
    marker = tmp_path / "preview-requested"
    command = _simple_worker_command(
        f"print({_ready_line()!r}, flush=True)",
        "for line in sys.stdin:",
        "    command = json.loads(line)",
        "    if command.get('type') == 'start':",
        f"        open({str(marker)!r}, 'w').close()",
        "        time.sleep(60)",
    )
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()
    handler = asyncio.create_task(
        registry.sources["hikvision-sdk:main"].video_handler(lambda _: None)
    )
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    assert marker.exists()

    await worker.stop()
    result = await asyncio.wait_for(asyncio.gather(handler, return_exceptions=True), timeout=2)
    assert isinstance(result[0], RuntimeError)
    assert worker._process is None
    assert worker.status().state == PluginInstanceState.STOPPED


@pytest.mark.asyncio
async def test_stale_source_handler_cannot_start_after_shutdown(tmp_path):
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(
        tmp_path, _config(), registry, command=_capture_waiting_command()
    )
    assert await worker.start()
    stale_handler = registry.sources["hikvision-sdk:main"].video_handler
    await worker.stop()

    with pytest.raises(RuntimeError, match="has stopped"):
        await stale_handler(lambda _: None)
    assert worker._process is None


@pytest.mark.asyncio
async def test_missing_preview_start_times_out_and_reaps_capture_child(tmp_path, monkeypatch):
    monkeypatch.setattr(video_runtime, "VIDEO_START_TIMEOUT_SECONDS", 0.05)
    command = _simple_worker_command(
        f"print({_ready_line()!r}, flush=True)",
        "for line in sys.stdin:",
        "    command = json.loads(line)",
        "    if command.get('type') == 'stop':",
        f"        {_message_source({'type': 'preview_stopped'})}",
        "        break",
    )
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()
    with pytest.raises(TimeoutError):
        await registry.sources["hikvision-sdk:main"].video_handler(lambda _: None)
    assert worker._process is None
    assert registry.sources
    assert "timed out" in (worker.status().details["last_capture_failure"] or "").lower()
    assert "last capture failed" in worker.status().summary.lower()
    await worker.stop()


@pytest.mark.asyncio
async def test_stalled_config_pipe_times_out_and_reaps_child(tmp_path, monkeypatch):
    monkeypatch.setattr(video_runtime, "VIDEO_STOP_TIMEOUT_SECONDS", 0.05)
    command = _simple_worker_command("time.sleep(60)")
    config = replace(_config(), username="u" * 2_000_000, password="p" * 2_000_000)
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        config,
        FakeMediaRegistry(),
        command=command,
        startup_timeout=0.05,
    )

    assert await asyncio.wait_for(worker.start(), timeout=2) is False
    assert worker._process is None
    assert worker.status().state == PluginInstanceState.FAILED
    assert "timed out" in (worker.status().error or "")


@pytest.mark.asyncio
async def test_broken_discovery_pipe_fails_and_reaps_child(tmp_path):
    worker = HikvisionSDKVideoWorker(
        tmp_path,
        _config(),
        FakeMediaRegistry(),
        command=_simple_worker_command("raise SystemExit(1)"),
        startup_timeout=0.5,
    )

    assert await asyncio.wait_for(worker.start(), timeout=2) is False
    assert worker._process is None
    assert worker.status().state == PluginInstanceState.FAILED


@pytest.mark.asyncio
async def test_capture_child_exit_before_preview_wakes_handler(tmp_path):
    command = _simple_worker_command(
        f"print({_ready_line()!r}, flush=True)",
        "for line in sys.stdin:",
        "    if json.loads(line).get('type') == 'start':",
        "        raise SystemExit(3)",
    )
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(
            registry.sources["hikvision-sdk:main"].video_handler(lambda _: None), timeout=2
        )
    assert worker._process is None
    assert registry.sources
    await worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_message", [MESSAGE_PREFIX + "{malformed", MESSAGE_PREFIX + "{}"]
)
async def test_malformed_capture_message_stops_recorder_handler(tmp_path, malformed_message):
    command = _simple_worker_command(
        f"print({_ready_line()!r}, flush=True)",
        "for line in sys.stdin:",
        "    command = json.loads(line)",
        "    if command.get('type') == 'start':",
        f"        {_message_source({'type': 'preview_started'})}",
        f"        print({malformed_message!r}, flush=True)",
        "    elif command.get('type') == 'stop':",
        f"        {_message_source({'type': 'preview_stopped'})}",
        "        break",
    )
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, _config(), registry, command=command)
    assert await worker.start()

    with pytest.raises(RuntimeError, match="invalid data"):
        await asyncio.wait_for(
            registry.sources["hikvision-sdk:main"].video_handler(lambda _: None), timeout=2
        )
    assert worker._process is None
    assert registry.sources
    assert worker.status().details["last_capture_failure"]
    await worker.stop()


@pytest.mark.asyncio
async def test_large_config_line_is_fully_written_before_discovery(tmp_path):
    command = _simple_worker_command(
        "if len(config_line) < 50000: raise SystemExit(4)",
        f"print({_ready_line()!r}, flush=True)",
    )
    config = replace(_config(), username="u" * 30000, password="p" * 30000)
    registry = FakeMediaRegistry()
    worker = HikvisionSDKVideoWorker(tmp_path, config, registry, command=command)

    assert await worker.start()
    assert worker._process is None
    assert registry.sources
    await worker.stop()


def test_stream_capabilities_read_current_encoder_settings():
    class FakeSDK:
        @staticmethod
        def NET_DVR_GetDVRConfig(  # noqa: N802 - mirrors vendor SDK
            _user_id, _command, _channel, output, _size, returned
        ):
            cfg = ctypes.cast(output, ctypes.POINTER(NET_DVR_COMPRESSIONCFG_V30)).contents
            cfg.struNormHighRecordPara.byVideoEncType = 1
            cfg.struNormHighRecordPara.byResolution = 19
            cfg.struNormHighRecordPara.dwVideoFrameRate = 17
            cfg.struNetPara.byVideoEncType = 10
            cfg.struNetPara.byResolution = 86
            cfg.struNetPara.dwVideoFrameRate = 14
            ctypes.cast(returned, ctypes.POINTER(ctypes.c_uint)).contents.value = ctypes.sizeof(cfg)
            return True

    assert stream_capabilities(FakeSDK(), 42, 1) == [
        {
            "variant": "main",
            "stream_type": 0,
            "codec": "h264",
            "width": 1280,
            "height": 720,
            "frame_rate": 25,
        },
        {
            "variant": "sub",
            "stream_type": 1,
            "codec": "hevc",
            "width": 640,
            "height": 360,
            "frame_rate": 15,
        },
    ]


def test_stream_capabilities_omit_unknown_codec_and_keep_unknown_dimensions():
    class FakeSDK:
        @staticmethod
        def NET_DVR_GetDVRConfig(  # noqa: N802 - mirrors vendor SDK
            _user_id, _command, _channel, output, _size, _returned
        ):
            cfg = ctypes.cast(output, ctypes.POINTER(NET_DVR_COMPRESSIONCFG_V30)).contents
            cfg.struNormHighRecordPara.byVideoEncType = 7
            cfg.struNetPara.byVideoEncType = 0  # Private H.264 is not advertised yet.
            cfg.struNetPara.byResolution = 253
            cfg.struNetPara.dwVideoFrameRate = 0
            return True

    assert (
        stream_capabilities(FakeSDK(), 42, 1)
        == [
            # Neither private H.264 nor an unknown encoding is offered as a source.
        ]
    )


def test_stream_capabilities_reject_incomplete_sdk_response():
    class FakeSDK:
        @staticmethod
        def NET_DVR_GetDVRConfig(  # noqa: N802 - mirrors vendor SDK
            _user_id, _command, _channel, output, _size, returned
        ):
            cfg = ctypes.cast(output, ctypes.POINTER(NET_DVR_COMPRESSIONCFG_V30)).contents
            cfg.struNormHighRecordPara.byVideoEncType = 1
            ctypes.cast(returned, ctypes.POINTER(ctypes.c_uint)).contents.value = 1
            return True

    assert stream_capabilities(FakeSDK(), 42, 1) == []


def test_video_worker_protocol_writer_completes_short_writes(monkeypatch):
    output = bytearray()

    def short_write(_fd, payload):
        written = min(7, len(payload))
        output.extend(payload[:written])
        return written

    monkeypatch.setattr(video_worker_module.os, "write", short_write)
    message = {"type": "ready", "streams": []}
    video_worker_module._write_message(message)

    expected = (MESSAGE_PREFIX + json.dumps(message, separators=(",", ":")) + "\n").encode()
    assert output == expected
