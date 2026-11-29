from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_INTERVAL_SECONDS = 900.0


@dataclass(frozen=True)
class StorageSnapshot:
    """What the diagnostics report about storage, without scanning on demand.

    ``state`` says how far to trust ``data_bytes``: ``calculating`` (no scan has finished,
    so there is no value), ``fresh`` (the last scan finished and no change the counters
    could not size has happened since; ordinary growth is picked up by the next scan, so
    ``measured_at`` bounds its age), ``stale`` (a removal or overlap the counters cannot
    account for happened since the last scan), or ``failed`` (the latest scan failed; the
    last value, if any, is kept).
    """

    state: str
    data_bytes: int | None
    measured_at: datetime | None
    filesystem_total_bytes: int | None
    filesystem_free_bytes: int | None


class _ScanStoppedError(Exception):
    """Raised inside the scan thread when the service is shutting down."""


def _scan_tree(data_dir: str, should_stop: Callable[[], bool]) -> int:
    """Sum regular-file sizes under ``data_dir`` without following symlinks."""
    total = 0
    stack = [data_dir] if data_dir and os.path.isdir(data_dir) else []
    while stack:
        if should_stop():
            raise _ScanStoppedError
        directory = stack.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    return total


def _filesystem(data_dir: str) -> tuple[int | None, int | None]:
    if not data_dir or not os.path.isdir(data_dir):
        return None, None
    try:
        filesystem = os.statvfs(data_dir)
    except OSError:
        return None, None
    return filesystem.f_frsize * filesystem.f_blocks, filesystem.f_frsize * filesystem.f_bavail


class StorageUsage:
    """Cache of the data directory's size, reconciled by a periodic background scan.

    Diagnostics read :meth:`snapshot`, which never walks the tree. Managed deletes and
    writes whose size is known call :meth:`adjust`; anything else calls
    :meth:`mark_stale`. The periodic scan is the source of truth and corrects drift.
    """

    def __init__(
        self,
        data_dir: str,
        *,
        refresh_interval_seconds: float = DEFAULT_REFRESH_INTERVAL_SECONDS,
    ) -> None:
        if refresh_interval_seconds <= 0:
            raise ValueError("Storage refresh interval must be greater than zero")
        self._data_dir = data_dir
        self._interval = refresh_interval_seconds
        self._data_bytes: int | None = None
        self._measured_at: datetime | None = None
        self._stale = False
        self._failed = False
        self._changed_during_scan = False
        self._scanning = False
        self._stopping = False
        self._task: asyncio.Task | None = None
        self._scan_task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="storage-usage-refresh")

    async def stop(self) -> None:
        self._stopping = True
        tasks = [task for task in (self._task, self._scan_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._scan_task = None

    def snapshot(self, *, schedule: bool = True) -> StorageSnapshot:
        """Return the cached value at once; start the first scan if none ever ran."""
        if schedule and self._data_bytes is None and not self._failed:
            self._schedule_scan()
        total, free = _filesystem(self._data_dir)
        if self._failed:
            state = "failed"
        elif self._data_bytes is None:
            state = "calculating"
        elif self._stale:
            state = "stale"
        else:
            state = "fresh"
        return StorageSnapshot(
            state=state,
            data_bytes=self._data_bytes,
            measured_at=self._measured_at,
            filesystem_total_bytes=total,
            filesystem_free_bytes=free,
        )

    def adjust(self, delta_bytes: int) -> None:
        """Apply a known size change; ignored until a first scan provides a baseline."""
        if self._scanning:
            self._changed_during_scan = True
        if self._data_bytes is not None:
            self._data_bytes = max(0, self._data_bytes + delta_bytes)

    def mark_stale(self) -> None:
        """Record a change the counters cannot size; the next scan reconciles it."""
        if self._scanning:
            self._changed_during_scan = True
        if self._data_bytes is not None:
            self._stale = True

    async def refresh(self) -> StorageSnapshot:
        """Run one scan now and return the resulting snapshot."""
        self._scanning = True
        self._changed_during_scan = False
        try:
            measured = await asyncio.to_thread(_scan_tree, self._data_dir, lambda: self._stopping)
        except _ScanStoppedError:
            pass
        except Exception:
            logger.exception("Storage usage scan failed")
            self._failed = True
        else:
            self._data_bytes = measured
            self._measured_at = datetime.now(tz=timezone.utc)
            self._failed = False
            # A change during the walk may or may not be in the total it produced.
            self._stale = self._changed_during_scan
        finally:
            self._scanning = False
        return self.snapshot(schedule=False)

    def _schedule_scan(self) -> None:
        if self._scanning or self._stopping or (self._scan_task and not self._scan_task.done()):
            return
        if self._task is not None:
            return  # The background loop is already responsible for scanning.
        try:
            self._scan_task = asyncio.get_running_loop().create_task(
                self.refresh(), name="storage-usage-first-scan"
            )
        except RuntimeError:
            return

    async def _loop(self) -> None:
        while not self._stopping:
            await self.refresh()
            await asyncio.sleep(self._interval)
