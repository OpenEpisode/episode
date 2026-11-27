from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from episode.media.registry import CameraMedia, VideoMode, VideoSourceDescriptor
from episode.plugins.hikvision.sdk.runtime import SDKDeviceConfig
from episode.plugins.hikvision.sdk.video_worker import (
    MAX_VIDEO_PACKET_BYTES,
    MESSAGE_PREFIX,
)
from episode.plugins.models import (
    PluginDeviceInfo,
    PluginInstanceState,
    PluginInstanceStatus,
    PluginMediaRegistry,
)

logger = logging.getLogger(__name__)
MAX_WORKER_LINE_BYTES = MAX_VIDEO_PACKET_BYTES * 2
VIDEO_QUEUE_PACKETS = 4
VIDEO_START_TIMEOUT_SECONDS = 10.0
VIDEO_STOP_TIMEOUT_SECONDS = 5.0
VIDEO_TERMINATE_TIMEOUT_SECONDS = 2.0
VIDEO_KILL_TIMEOUT_SECONDS = 2.0

WorkerCommand = Callable[[Path], Sequence[str]]


def default_video_worker_command(plugin_path: Path) -> Sequence[str]:
    return [
        sys.executable,
        "-m",
        "episode.plugins.hikvision.sdk.video_worker",
        str(plugin_path),
    ]


class HikvisionSDKVideoWorker:
    """Discovers camera capabilities once, then owns one child per capture."""

    def __init__(
        self,
        plugin_path: Path,
        config: SDKDeviceConfig,
        media_registry: PluginMediaRegistry | None,
        *,
        command: Sequence[str] | None = None,
        startup_timeout: float = 15.0,
    ):
        self._plugin_path = plugin_path
        self._config = config
        self._media_registry = media_registry
        self._command = tuple(command or default_video_worker_command(plugin_path))
        self._startup_timeout = startup_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._wait_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._startup: asyncio.Future[bool] | None = None
        self._preview_started: asyncio.Future[None] | None = None
        self._preview_stopped: asyncio.Future[None] | None = None
        self._video_queue: asyncio.Queue[bytes | Exception | None] | None = None
        self._capture_lock = asyncio.Lock()
        self._stopping = False
        self._terminating = False
        self._phase = "idle"
        self._expected_stream: tuple[int, str, str] | None = None
        self._discovered_streams: tuple[dict[str, object], ...] = ()
        self._pending_discovery_streams: tuple[dict[str, object], ...] | None = None
        self._pending_device_info: PluginDeviceInfo | None = None
        self._last_verification: datetime | None = None
        self._last_capture_failure: str | None = None
        self._last_discovery_failure: str | None = None
        self._status = PluginInstanceStatus(
            id=config.id,
            name=config.name,
            state=PluginInstanceState.STARTING,
            capabilities=("media",),
        )

    def status(self) -> PluginInstanceStatus:
        return self._status

    async def start(self) -> bool:
        if self._stopping:
            return False
        if self._process is not None:
            return self._status.state == PluginInstanceState.RUNNING
        if self._phase == "idle" and self._status.state == PluginInstanceState.RUNNING:
            return True
        self._stopping = False
        try:
            started = await self._launch_process()
            if started or self._process is not None:
                await self._finish_process()
            if self._stopping:
                self._pending_discovery_streams = None
                self._pending_device_info = None
                return False
            if started and self._process is None and self._pending_discovery_streams is not None:
                self._publish_discovery()
                return self._status.state == PluginInstanceState.RUNNING
            self._pending_discovery_streams = None
            self._pending_device_info = None
            return False
        except asyncio.CancelledError:
            try:
                await self._finish_process()
            finally:
                self._pending_discovery_streams = None
                self._pending_device_info = None
            raise
        except (BrokenPipeError, ConnectionResetError, ValueError):
            self._set_failed("The HCNetSDK video worker exited during discovery.")
            self._pending_discovery_streams = None
            self._pending_device_info = None
        except TimeoutError:
            self._set_failed("HCNetSDK video capability discovery timed out.")
            await self._finish_process()
            self._pending_discovery_streams = None
            self._pending_device_info = None
        except RuntimeError as error:
            self._set_failed(str(error))
            await self._finish_process()
            self._pending_discovery_streams = None
            self._pending_device_info = None
        return False

    def _publish_discovery(self) -> None:
        streams = self._pending_discovery_streams
        if self._stopping or streams is None:
            return
        self._discovered_streams = self._register_sources(streams)
        self._last_verification = datetime.now(tz=timezone.utc)
        self._last_discovery_failure = None
        summary = (
            f"Available on demand; {len(streams)} selectable stream(s) discovered"
            if streams
            else "Available on demand; no supported H.264/H.265 streams were discovered."
        )
        self._status = replace(
            self._status,
            state=PluginInstanceState.RUNNING,
            connected_at=None,
            error=None,
            summary=summary,
            device_info=self._pending_device_info,
            details=self._status_details(active_connection=False, capture_active=False),
        )
        self._pending_discovery_streams = None
        self._pending_device_info = None

    async def stop(self, *, preserve_failure: bool = False) -> None:
        self._stopping = True
        self._unregister_sources()
        self._discovered_streams = ()
        self._pending_discovery_streams = None
        self._pending_device_info = None
        self._resolve_startup(False)
        self._status = replace(
            self._status,
            state=self._status.state if preserve_failure else PluginInstanceState.STOPPED,
            connected_at=None,
            summary=self._status.summary if preserve_failure else "HCNetSDK video worker stopped.",
            details=self._status_details(active_connection=False, capture_active=False),
        )
        self._enqueue_terminal(RuntimeError("HCNetSDK video worker stopped."))
        self._reject_future(
            self._preview_started,
            RuntimeError("HCNetSDK video worker stopped before preview startup completed."),
        )
        try:
            await self._finish_process()
        finally:
            self._unregister_sources()
            self._discovered_streams = ()
            if not preserve_failure:
                self._status = replace(self._status, state=PluginInstanceState.STOPPED)
            self._resolve_startup(False)

    async def _launch_process(self) -> bool:
        if self._cleanup_task is not None and not self._cleanup_task.done():
            raise RuntimeError("HCNetSDK video worker teardown is still in progress.")
        self._cleanup_task = None
        if self._process is not None:
            raise RuntimeError("HCNetSDK video worker is already active.")
        loop = asyncio.get_running_loop()
        self._startup = loop.create_future()
        self._terminating = False
        self._phase = "capture" if self._expected_stream is not None else "discovery"
        environment = os.environ.copy()
        library_paths = [str(self._plugin_path), str(self._plugin_path / "HCNetSDKCom")]
        if environment.get("LD_LIBRARY_PATH"):
            library_paths.append(environment["LD_LIBRARY_PATH"])
        environment["LD_LIBRARY_PATH"] = os.pathsep.join(library_paths)
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=environment,
                limit=MAX_WORKER_LINE_BYTES,
            )
        except (OSError, ValueError):
            logger.exception("Could not start HCNetSDK video worker for device %s", self._config.id)
            error = "The HCNetSDK video worker could not be started."
            if self._phase == "capture":
                self._record_capture_failure(error)
            else:
                self._set_failed(error)
            return False
        self._reader_task = asyncio.create_task(
            self._read_messages(), name=f"hikvision-sdk-video-reader:{self._config.id}"
        )
        self._wait_task = asyncio.create_task(
            self._watch_exit(), name=f"hikvision-sdk-video-wait:{self._config.id}"
        )
        config = json.dumps(
            {
                "address": self._config.address,
                "port": self._config.port,
                "username": self._config.username,
                "password": self._config.password,
            },
            separators=(",", ":"),
        ).encode()
        try:
            assert self._process.stdin is not None
            self._process.stdin.write(config + b"\n")
            await asyncio.wait_for(self._process.stdin.drain(), timeout=self._startup_timeout)
            return await asyncio.wait_for(
                asyncio.shield(self._startup), timeout=self._startup_timeout
            )
        except (BrokenPipeError, ConnectionResetError, ValueError):
            error = "The HCNetSDK video worker exited during startup."
            if self._phase == "capture":
                self._record_capture_failure(error)
            else:
                self._set_failed(error)
            await self._finish_process()
            return False

    async def _finish_process(self) -> None:
        cleanup = self._cleanup_task
        if cleanup is None or cleanup.done():
            process = self._process
            if process is None:
                return
            cleanup = asyncio.create_task(
                self._cleanup_process(process),
                name=f"hikvision-sdk-video-cleanup:{self._config.id}",
            )
            self._cleanup_task = cleanup

        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _cleanup_process(self, process: asyncio.subprocess.Process) -> None:
        self._terminating = True
        queue = self._video_queue
        self._video_queue = None
        self._drain_queue(queue)
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
        try:
            wait_task = self._wait_task
            if wait_task is None:
                wait_task = asyncio.create_task(process.wait())
            if process.returncode is None:
                if process.stdin is not None:
                    process.stdin.close()
                if not await self._wait_bounded(wait_task, VIDEO_STOP_TIMEOUT_SECONDS):
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    if not await self._wait_bounded(wait_task, VIDEO_TERMINATE_TIMEOUT_SECONDS):
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        if not await self._wait_bounded(wait_task, VIDEO_KILL_TIMEOUT_SECONDS):
                            transport = getattr(process, "_transport", None)
                            stdout_transport = (
                                transport.get_pipe_transport(1) if transport is not None else None
                            )
                            if stdout_transport is not None:
                                stdout_transport.close()
                            await self._wait_bounded(wait_task, VIDEO_KILL_TIMEOUT_SECONDS)
            elif not wait_task.done():
                transport = getattr(process, "_transport", None)
                stdout_transport = (
                    transport.get_pipe_transport(1) if transport is not None else None
                )
                if stdout_transport is not None:
                    stdout_transport.close()
                if not await self._wait_bounded(wait_task, VIDEO_KILL_TIMEOUT_SECONDS):
                    if transport is not None:
                        transport.close()
                    await self._wait_bounded(wait_task, VIDEO_KILL_TIMEOUT_SECONDS)
            exited = process.returncode is not None
            if not exited:
                logger.error(
                    "HCNetSDK video worker for device %s did not exit after forced teardown",
                    self._config.id,
                )
                error = "HCNetSDK video worker did not exit after forced teardown."
                self._last_capture_failure = error
                self._status = replace(
                    self._status,
                    state=PluginInstanceState.FAILED,
                    error=error,
                    summary="HCNetSDK camera capture teardown failed.",
                    details=self._status_details(
                        active_connection=False,
                        capture_active=False,
                    ),
                )

            tasks = [
                task
                for task in (self._reader_task, self._wait_task)
                if task is not None and task is not asyncio.current_task()
            ]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if exited:
                self._process = None
            self._reader_task = None
            self._wait_task = None
            self._preview_started = None
            self._preview_stopped = None
            if (
                exited
                and self._phase == "capture"
                and self._status.state == PluginInstanceState.RUNNING
            ):
                self._status = replace(
                    self._status,
                    connected_at=None,
                    summary=(
                        "Available on demand; the last capture failed."
                        if self._last_capture_failure
                        else (
                            f"Available on demand; {len(self._discovered_streams)} selectable "
                            "stream(s) · idle"
                        )
                    ),
                    details=self._status_details(active_connection=False, capture_active=False),
                )
            if exited:
                self._phase = "idle"
                self._expected_stream = None
            self._terminating = False
            self._resolve_startup(False)
        except asyncio.CancelledError:
            # This task is the sole teardown owner and is never cancelled by its callers.
            raise
        except Exception:
            logger.exception("HCNetSDK video worker cleanup failed for device %s", self._config.id)
            raise

    @staticmethod
    async def _wait_bounded(task: asyncio.Task, timeout: float) -> bool:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        return bool(done)

    @staticmethod
    def _drain_queue(queue: asyncio.Queue | None) -> None:
        if queue is None:
            return
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _read_messages(self) -> None:
        process = self._process
        assert process is not None
        assert process.stdout is not None
        try:
            while line := await process.stdout.readline():
                if not line.startswith(MESSAGE_PREFIX.encode()):
                    continue
                try:
                    message = json.loads(line[len(MESSAGE_PREFIX) :])
                except (json.JSONDecodeError, UnicodeDecodeError):
                    error = "The HCNetSDK video worker returned invalid data."
                    self._fail_worker(RuntimeError(error))
                    continue
                await self._handle_message(message)
        except asyncio.CancelledError:
            raise
        except (ValueError, asyncio.LimitOverrunError):
            logger.exception("HCNetSDK video worker protocol failed for device %s", self._config.id)
            error = "The HCNetSDK video worker returned an oversized message."
            self._fail_worker(RuntimeError(error))

    async def _handle_message(self, message: object) -> None:
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            self._fail_worker(RuntimeError("The HCNetSDK video worker returned invalid data."))
            return
        message_type = message["type"]
        if message_type == "ready":
            if self._stopping:
                self._resolve_startup(False)
                return
            streams = self._valid_streams(message.get("streams"))
            if self._expected_stream is not None:
                known = {
                    (item["stream_type"], item["codec"], item["variant"]): item
                    for item in self._discovered_streams
                }
                streams = tuple(
                    item
                    for item in streams
                    if (item["stream_type"], item["codec"], item["variant"]) in known
                )
                current = {
                    (item["stream_type"], item["codec"], item["variant"]) for item in streams
                }
                for item in self._discovered_streams:
                    key = (item["stream_type"], item["codec"], item["variant"])
                    if key not in current:
                        self._unregister_sources(str(item["variant"]))
                changed = tuple(
                    item
                    for item in streams
                    if known[(item["stream_type"], item["codec"], item["variant"])] != item
                )
                if changed:
                    self._register_sources(changed, clear_existing=False)
                self._discovered_streams = streams
                self._last_verification = datetime.now(tz=timezone.utc)
                self._status = replace(
                    self._status,
                    details=self._status_details(
                        active_connection=False,
                        capture_active=False,
                    ),
                )
                expected_type, expected_codec, expected_variant = self._expected_stream
                selected = next(
                    (
                        stream
                        for stream in self._discovered_streams
                        if stream["stream_type"] == expected_type
                        and stream["codec"] == expected_codec
                        and stream["variant"] == expected_variant
                    ),
                    None,
                )
                if selected is None:
                    self._reject_startup(
                        RuntimeError(
                            "HCNetSDK stream capabilities changed; the selected source "
                            "is unavailable."
                        )
                    )
                    return
                self._last_verification = datetime.now(tz=timezone.utc)
                self._status = replace(
                    self._status,
                    connected_at=datetime.now(tz=timezone.utc),
                    summary=(f"Connected for on-demand {expected_variant.title()} stream capture."),
                    details=self._status_details(active_connection=True, capture_active=True),
                    error=None,
                )
            else:
                self._pending_discovery_streams = streams
                self._pending_device_info = self._device_info(message.get("device_info"))
            self._resolve_startup(True)
            return
        if message_type == "video":
            await self._handle_video_packet(message)
            return
        if message_type == "preview_started":
            self._resolve_future(self._preview_started)
            return
        if message_type == "preview_stopped":
            self._resolve_future(self._preview_stopped)
            if self._video_queue is not None:
                await self._video_queue.put(None)
            return
        if message_type == "error":
            stage = message.get("stage")
            code = message.get("code")
            detail = message.get("message")
            error = (
                f"HCNetSDK {stage} failed (error {code})."
                if isinstance(stage, str) and isinstance(code, int)
                else detail
                if isinstance(detail, str)
                else "HCNetSDK video worker failed."
            )
            if stage in {"initialize", "login", "configuration"} or self._startup_pending():
                self._reject_startup(RuntimeError(error))
                return
            if stage in {"preview", "preview_callback"}:
                self._record_capture_failure(error)
                self._reject_future(self._preview_started, RuntimeError(error))
                return
            self._record_capture_failure(error)
            self._enqueue_terminal(RuntimeError(error))
            return
        if self._startup_pending():
            self._fail_worker(RuntimeError("The HCNetSDK video worker returned invalid data."))

    async def _handle_video_packet(self, message: dict) -> None:
        declared_length = message.get("length")
        encoded = message.get("payload")
        if not isinstance(declared_length, int) or not isinstance(encoded, str):
            error = RuntimeError("HCNetSDK returned invalid video data.")
            self._fail_worker(error)
            return
        if declared_length <= 0 or declared_length > MAX_VIDEO_PACKET_BYTES:
            error = RuntimeError("HCNetSDK video packet exceeded its limit.")
            self._fail_worker(error)
            return
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            error = RuntimeError("HCNetSDK returned invalid video data.")
            self._fail_worker(error)
            return
        if len(payload) != declared_length:
            error = RuntimeError("HCNetSDK video packet length did not match.")
            self._fail_worker(error)
            return
        if self._video_queue is not None:
            await self._video_queue.put(payload)

    def _register_sources(
        self, value: object, *, clear_existing: bool = True
    ) -> tuple[dict[str, object], ...]:
        streams = self._valid_streams(value)
        if self._media_registry is None:
            return streams
        if clear_existing:
            self._unregister_sources()
        for stream in streams:
            variant = str(stream["variant"])
            codec = str(stream["codec"])
            width = stream.get("width") if isinstance(stream.get("width"), int) else None
            height = stream.get("height") if isinstance(stream.get("height"), int) else None
            frame_rate = (
                stream.get("frame_rate") if isinstance(stream.get("frame_rate"), int) else None
            )
            modes = (
                (VideoMode(width=width, height=height, frame_rates=(frame_rate,), codec=codec),)
                if frame_rate is not None
                else (VideoMode(width=width, height=height, codec=codec),)
            )
            self._media_registry.register(
                CameraMedia(
                    device_id=self._config.id,
                    source=self._media_source(variant),
                    video_handler=self._handler_for(int(stream["stream_type"]), codec, variant),
                    codec_hint=codec,
                    video_source=VideoSourceDescriptor(
                        id=f"hikvision-sdk:{variant}",
                        name=f"HCNetSDK · {variant.title()} stream",
                        provider="Hikvision HCNetSDK",
                        protocol="HCNetSDK",
                        metadata_kind="capabilities",
                        width=width,
                        height=height,
                        frame_rate=frame_rate,
                        codec=codec,
                        modes=modes,
                    ),
                )
            )
        return streams

    def _unregister_sources(self, variant: str | None = None) -> None:
        if self._media_registry is None:
            return
        variants = (variant,) if variant is not None else ("main", "sub")
        for current in variants:
            self._media_registry.unregister(
                self._config.id,
                source=self._media_source(current),
            )

    @staticmethod
    def _media_source(variant: str) -> str:
        return "hikvision-sdk" if variant == "main" else "hikvision-sdk-sub"

    @staticmethod
    def _valid_streams(value: object) -> tuple[dict[str, object], ...]:
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(
            stream
            for stream in value
            if isinstance(stream, dict)
            and stream.get("variant") in {"main", "sub"}
            and stream.get("stream_type") in {0, 1}
            and stream.get("codec") in {"h264", "hevc"}
        )

    def _handler_for(self, stream_type: int, codec: str | None = None, variant: str | None = None):
        if codec is None:
            discovered = next(
                (
                    stream
                    for stream in self._discovered_streams
                    if stream["stream_type"] == stream_type
                ),
                {},
            )
            codec = str(discovered.get("codec") or "")
            variant = str(discovered.get("variant") or ("main" if stream_type == 0 else "sub"))
        elif variant is None:
            variant = "main" if stream_type == 0 else "sub"

        async def handle(push: Callable[[bytes], Awaitable[None]]) -> None:
            async with self._capture_lock:
                if self._stopping:
                    raise RuntimeError("HCNetSDK video worker has stopped.")
                if not any(
                    stream["stream_type"] == stream_type
                    and stream["codec"] == codec
                    and stream["variant"] == variant
                    for stream in self._discovered_streams
                ):
                    error = RuntimeError(
                        "HCNetSDK stream capabilities changed; the selected source is unavailable."
                    )
                    self._record_capture_failure(str(error))
                    raise error
                queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(
                    maxsize=VIDEO_QUEUE_PACKETS
                )
                self._video_queue = queue
                loop = asyncio.get_running_loop()
                self._preview_started = loop.create_future()
                self._preview_stopped = loop.create_future()
                self._expected_stream = (stream_type, codec or "", variant or "")
                self._phase = "capture"
                self._last_capture_failure = None
                self._status = replace(
                    self._status,
                    connected_at=None,
                    error=None,
                    summary=f"Starting on-demand {variant.title()} stream capture.",
                    details=self._status_details(
                        active_connection=False,
                        capture_active=True,
                    ),
                )
                try:
                    try:
                        if not await self._launch_process():
                            raise RuntimeError(
                                self._last_capture_failure
                                or self._status.error
                                or "HCNetSDK video worker is unavailable."
                            )
                    except Exception as error:
                        self._record_capture_failure(str(error))
                        raise
                    await self._send_command({"type": "start", "stream_type": stream_type})
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(self._preview_started),
                            timeout=VIDEO_START_TIMEOUT_SECONDS,
                        )
                    except TimeoutError as error:
                        raise TimeoutError("HCNetSDK preview startup timed out.") from error
                    while True:
                        chunk = await queue.get()
                        if chunk is None:
                            return
                        if isinstance(chunk, Exception):
                            raise chunk
                        await push(chunk)
                except Exception as error:
                    self._record_capture_failure(str(error))
                    raise
                finally:
                    queue = self._video_queue
                    self._video_queue = None
                    self._drain_queue(queue)
                    try:
                        await self._stop_preview()
                    finally:
                        await self._finish_process()

        return handle

    def _enqueue_terminal(self, item: Exception) -> None:
        queue = self._video_queue
        if queue is None:
            return
        # A terminal error must not sit behind stale packets if the recorder has
        # stopped consuming. Emptying this small bounded queue also keeps plugin
        # shutdown from leaving the recorder handler blocked on queue.get().
        while not queue.empty():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    async def _stop_preview(self) -> None:
        if self._stopping:
            return
        self._terminating = True
        process = self._process
        preview_started = self._preview_started
        if (
            process is None
            or process.returncode is not None
            or preview_started is None
            or not preview_started.done()
            or preview_started.cancelled()
            or preview_started.exception() is not None
        ):
            return
        try:
            await self._send_command({"type": "stop"})
            if self._preview_stopped is not None:
                await asyncio.wait_for(
                    asyncio.shield(self._preview_stopped),
                    timeout=VIDEO_STOP_TIMEOUT_SECONDS,
                )
        except (BrokenPipeError, ConnectionResetError, TimeoutError, RuntimeError, ValueError):
            # A stuck native callback must not survive the capture that owns it.
            self._record_capture_failure("HCNetSDK preview teardown failed.")

    async def _send_command(self, command: dict[str, object]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise RuntimeError("HCNetSDK video worker is unavailable.")
        process.stdin.write(json.dumps(command, separators=(",", ":")).encode() + b"\n")
        await asyncio.wait_for(process.stdin.drain(), timeout=3)

    @staticmethod
    def _device_info(value: object) -> PluginDeviceInfo | None:
        if not isinstance(value, dict):
            return None
        info = PluginDeviceInfo(
            manufacturer=(
                value.get("manufacturer") if isinstance(value.get("manufacturer"), str) else None
            ),
            model=value.get("model") if isinstance(value.get("model"), str) else None,
            firmware_version=(
                value.get("firmware_version")
                if isinstance(value.get("firmware_version"), str)
                else None
            ),
        )
        return info if any((info.manufacturer, info.model, info.firmware_version)) else None

    async def _watch_exit(self) -> None:
        process = self._process
        assert process is not None
        return_code = await process.wait()
        if self._stopping or self._terminating:
            return
        error = f"The HCNetSDK video worker exited unexpectedly (code {return_code})."
        if self._phase == "discovery":
            self._set_failed(error)
        else:
            self._fail_worker(RuntimeError(error))
            self._resolve_future(self._preview_started)

    def _fail_worker(self, error: Exception) -> None:
        if self._phase == "capture":
            if self._startup_pending():
                self._reject_startup(error)
            else:
                self._record_capture_failure(str(error))
                self._enqueue_terminal(error)
        else:
            self._set_failed(str(error))

    def _set_failed(self, error: str) -> None:
        self._last_discovery_failure = error
        self._status = replace(
            self._status,
            state=PluginInstanceState.FAILED,
            error=error,
            summary="HCNetSDK camera capability discovery failed.",
            details=self._status_details(active_connection=False, capture_active=False),
        )
        self._resolve_startup(False)

    def _record_capture_failure(self, error: str) -> None:
        if self._stopping:
            return
        error = error or "HCNetSDK camera capture failed without an error message."
        connected = bool(
            self._process is not None
            and self._process.returncode is None
            and self._status.connected_at is not None
        )
        self._last_capture_failure = error
        self._status = replace(
            self._status,
            state=PluginInstanceState.RUNNING,
            connected_at=(self._status.connected_at if connected else None),
            error=None,
            summary="Available on demand; the last capture failed.",
            details=self._status_details(
                active_connection=connected,
                capture_active=connected,
            ),
        )

    def _status_details(
        self, *, active_connection: bool, capture_active: bool
    ) -> dict[str, object]:
        unavailable = [
            f"hikvision-sdk:{stream}"
            for stream in ("main", "sub")
            if not any(item.get("variant") == stream for item in self._discovered_streams)
        ]
        return {
            "availability": "available_on_demand"
            if self._last_discovery_failure is None
            else "discovery_failed",
            "active_connection": active_connection,
            "capture_active": capture_active,
            "last_verification": self._last_verification,
            "available_sources": [
                f"hikvision-sdk:{item['variant']}" for item in self._discovered_streams
            ],
            "last_discovery_failure": self._last_discovery_failure,
            "last_capture_failure": self._last_capture_failure,
            "unavailable_sources": unavailable,
        }

    def _startup_pending(self) -> bool:
        return self._startup is not None and not self._startup.done()

    @staticmethod
    def _resolve_future(future: asyncio.Future | None) -> None:
        if future is not None and not future.done():
            future.set_result(None)

    @staticmethod
    def _reject_future(future: asyncio.Future | None, error: Exception) -> None:
        if future is not None and not future.done():
            future.set_exception(error)

    def _resolve_startup(self, result: bool) -> None:
        if self._startup is not None and not self._startup.done():
            self._startup.set_result(result)

    def _reject_startup(self, error: Exception) -> None:
        if self._startup is not None and not self._startup.done():
            self._startup.set_exception(error)
