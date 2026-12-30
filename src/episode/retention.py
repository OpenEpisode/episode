from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

import aiosqlite

from episode.api.thumbnails import ThumbnailCache
from episode.domain.models import Event, Evidence
from episode.storage.repository import Repository, RetentionImpact, count_retention_impact
from episode.storage.usage import StorageUsage

logger = logging.getLogger(__name__)

RETENTION_POLICY_SETTING = "visual_evidence_retention_policy"
DEFAULT_RETENTION_DAYS = 30

#: Most candidate rows one preview reads; more and the count is reported as partial.
PREVIEW_MAX_ROWS = 100_000
#: Wall-clock budget for one preview's queries, enforced on the preview connection only.
PREVIEW_TIME_BUDGET_SECONDS = 5.0
#: Previews allowed to count at once; further ones wait for a slot within the time budget.
PREVIEW_MAX_CONCURRENT = 2
_PREVIEW_PROGRESS_OPS = 1000
_ABSENT_POLICY = "<absent>"


@dataclass(frozen=True)
class RetentionPolicy:
    enabled: bool = True
    retention_days: int = DEFAULT_RETENTION_DAYS
    confirmed_at: datetime | None = None

    @property
    def state(self) -> str:
        if not self.enabled:
            return "disabled"
        return "configured" if self.confirmed_at else "unconfirmed"


class StaleRetentionPreviewError(Exception):
    """The stored policy or the proposal differs from the one the caller previewed."""


class RetentionPreviewRequiredError(Exception):
    """Enabling retention needs the fingerprint of a preview the caller reviewed."""


class RetentionPreviewBusyError(Exception):
    """No preview slot became free within the time budget; try again shortly."""


@dataclass(frozen=True)
class RetentionPreview:
    """What confirming a proposed policy would do, computed without changing anything."""

    current: RetentionPolicy
    proposed_enabled: bool
    proposed_days: int
    consequence: str
    deletes_on_confirm: bool
    already_eligible: RetentionImpact | None
    newly_eligible: RetentionImpact | None
    result_state: str
    fingerprint: str
    computed_at: datetime
    warnings: list[str] = field(default_factory=list)
    next_cleanup_at: datetime | None = None
    last_run: dict | None = None


_COUNT_FIELDS = (
    "items",
    "unassigned_items",
    "incomplete_recordings",
    "pictures",
    "picture_bytes",
    "known_bytes",
    "unknown_size_items",
    "shared_file_items",
    "mismatched_bundle_items",
)


def _newly_eligible(total: RetentionImpact, already: RetentionImpact) -> RetentionImpact:
    """What ``total`` adds to ``already``, field by field (never negative)."""
    return replace(
        total,
        partial=total.partial or already.partial,
        **{name: max(getattr(total, name) - getattr(already, name), 0) for name in _COUNT_FIELDS},
    )


class RetentionOutcome(str, Enum):
    """What happened to one candidate; every outcome but ``failed`` is final for the sweep."""

    EXPIRED = "expired"
    SKIPPED_INELIGIBLE = "skipped_ineligible"
    SKIPPED_ACTIVE = "skipped_active"
    FAILED = "failed"


@dataclass
class RetentionRunProgress:
    """Counts and timestamps for one sweep. Never carries a path or an error message."""

    state: str = "running"
    examined: int = 0
    expired: int = 0
    skipped: int = 0
    failed: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def public(self) -> dict:
        return {
            "state": self.state,
            "examined": self.examined,
            "expired": self.expired,
            "skipped": self.skipped,
            "failed": self.failed,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


@dataclass
class _SharedPreview:
    """One preview computation and the number of callers still waiting for it."""

    task: asyncio.Task
    waiters: int = 0


def _fingerprint(stored: str | None, enabled: bool, retention_days: int) -> str:
    text = _ABSENT_POLICY if stored is None else stored
    proposal = f"{text}\x1f{'1' if enabled else '0'}\x1f{retention_days}"
    return hashlib.sha256(proposal.encode()).hexdigest()[:16]


class RetentionService:
    """Expire Episode-managed visual material under one global policy."""

    def __init__(
        self,
        repository: Repository,
        data_dir: str,
        thumbnails: ThumbnailCache,
        *,
        active_paths: Callable[[], set[str]] | None = None,
        interval_seconds: float = 3600,
        batch_size: int = 200,
        storage_usage: StorageUsage | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("Retention batch size must be at least 1")
        self._repository = repository
        self._data_dir = data_dir
        self._thumbnails = thumbnails
        self._active_paths = active_paths or set
        self._interval_seconds = interval_seconds
        self._batch_size = batch_size
        self._storage_usage = storage_usage
        self._last_run: RetentionRunProgress | None = None
        self._running = False
        self._task: asyncio.Task | None = None
        self._cleanup_lock = asyncio.Lock()
        self._policy_lock = asyncio.Lock()
        self._preview_slots = asyncio.Semaphore(PREVIEW_MAX_CONCURRENT)
        self._previews_in_flight: dict[tuple, _SharedPreview] = {}
        self._next_cleanup_at: datetime | None = None
        self._last_cleanup_at: datetime | None = None
        self._last_error: str | None = None
        self._expired_count = 0
        self._failure_count = 0
        self._policy = RetentionPolicy()
        self._policy_unreadable = False
        self._initial_cleanup_state = "pending"

    async def start(self) -> None:
        if self._running:
            return
        # Load the policy before returning from startup.  The potentially
        # expensive filesystem sweep is supervised by the background task
        # below, after the recorder has completed its recovery step.
        await self.get_policy()
        self._running = True
        self._initial_cleanup_state = "pending"
        self._task = asyncio.create_task(self._cleanup_loop(), name="visual-retention-loop")

    async def stop(self) -> None:
        self._running = False
        self._next_cleanup_at = None
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def get_policy(self) -> RetentionPolicy:
        value = await self._repository.get_system_setting(RETENTION_POLICY_SETTING)
        self._policy_unreadable = False
        if value is None:
            self._policy = RetentionPolicy()
            return self._policy
        try:
            stored = json.loads(value)
            enabled = stored["enabled"]
            days = stored["retention_days"]
            confirmed_value = stored["confirmed_at"]
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
                raise ValueError("retention_days must be between 1 and 3650")
            confirmed_at = (
                datetime.fromisoformat(confirmed_value) if confirmed_value is not None else None
            )
            if confirmed_at and confirmed_at.tzinfo is None:
                confirmed_at = confirmed_at.replace(tzinfo=timezone.utc)
            self._policy = RetentionPolicy(
                enabled=enabled,
                retention_days=days,
                confirmed_at=confirmed_at,
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.error("Invalid stored visual Evidence retention policy; using default")
            self._policy = RetentionPolicy()
            self._policy_unreadable = True
        return self._policy

    async def get_retention_days(self) -> int:
        return (await self.get_policy()).retention_days

    async def policy_fingerprint(self, *, enabled: bool, retention_days: int) -> str:
        """Short digest binding the stored policy value and one proposed policy.

        It changes whenever the policy is saved and differs for every proposal, so a preview
        of one change cannot authorize saving another.
        """
        value = await self._repository.get_system_setting(RETENTION_POLICY_SETTING)
        return _fingerprint(value, enabled, retention_days)

    async def set_policy(
        self,
        *,
        enabled: bool,
        retention_days: int,
        expected_fingerprint: str | None = None,
    ) -> RetentionPolicy:
        """Store the policy, then run cleanup when it is enabled.

        Enabling needs the fingerprint of a reviewed preview of this very proposal
        (``RetentionPreviewRequiredError`` otherwise), because it starts deleting at once. The
        save applies only if the stored policy is still the one that fingerprint describes and
        ``enabled``/``retention_days`` are what was previewed (``StaleRetentionPreviewError``
        otherwise); the comparison and the write are atomic, so two saves carrying the same
        fingerprint cannot both succeed. Disabling only stops deletion, so it never needs one.
        """
        days = retention_days
        if days < 1 or days > 3650:
            raise ValueError("Retention period must be between 1 and 3650 days")
        if enabled and expected_fingerprint is None:
            raise RetentionPreviewRequiredError
        policy = RetentionPolicy(
            enabled=enabled,
            retention_days=days,
            confirmed_at=datetime.now(tz=timezone.utc),
        )
        async with self._policy_lock:
            # Disabling only stops deletion, so a fingerprint sent with it is never checked.
            if (
                enabled
                and await self.policy_fingerprint(enabled=enabled, retention_days=days)
                != expected_fingerprint
            ):
                raise StaleRetentionPreviewError
            await self._repository.set_system_setting(
                RETENTION_POLICY_SETTING,
                json.dumps(
                    {
                        "enabled": policy.enabled,
                        "retention_days": policy.retention_days,
                        "confirmed_at": policy.confirmed_at.isoformat(),
                    },
                    separators=(",", ":"),
                ),
            )
            self._policy = policy
            self._policy_unreadable = False
        if enabled:
            await self.run_once()
        return policy

    async def preview(
        self,
        *,
        enabled: bool,
        retention_days: int,
        now: datetime | None = None,
    ) -> RetentionPreview:
        """Describe what confirming ``enabled``/``retention_days`` would delete, deleting nothing.

        Counts run on their own read-only connection with a time budget, so ingestion and
        every other repository call are never stalled or interrupted. Cleanup still rechecks
        each item when it runs; this grants no authority to delete anything.

        At most ``PREVIEW_MAX_CONCURRENT`` previews count at once. Identical requests in flight
        (same proposal against the same stored policy) share one computation, which keeps
        running while any of them still waits. A preview that gets no slot within the time
        budget raises ``RetentionPreviewBusyError``.
        """
        if retention_days < 1 or retention_days > 3650:
            raise ValueError("Retention period must be between 1 and 3650 days")
        stored = await self._repository.get_system_setting(RETENTION_POLICY_SETTING)
        key = (enabled, retention_days, stored, now)
        shared = self._previews_in_flight.get(key)
        if shared is None:
            task = asyncio.create_task(
                self._compute_preview(enabled, retention_days, stored, now),
                name="retention-preview",
            )
            shared = _SharedPreview(task)
            self._previews_in_flight[key] = shared
            task.add_done_callback(lambda done: self._finish_preview(key, shared, done))
        shared.waiters += 1
        try:
            # The shield keeps one caller's cancellation from reaching the shared computation.
            return await asyncio.shield(shared.task)
        finally:
            shared.waiters -= 1
            if shared.waiters == 0 and not shared.task.done():
                # Nobody is left to use the result: stop counting and close the connection.
                # Unregister first, so a request arriving while the cancelled computation
                # unwinds starts afresh instead of joining it.
                if self._previews_in_flight.get(key) is shared:
                    del self._previews_in_flight[key]
                shared.task.cancel()
                await asyncio.gather(shared.task, return_exceptions=True)

    def _finish_preview(self, key: tuple, shared: _SharedPreview, task: asyncio.Task) -> None:
        if self._previews_in_flight.get(key) is shared:
            del self._previews_in_flight[key]
        if not task.cancelled():
            task.exception()  # Retrieved here so an unwaited failure is never logged twice.

    async def _compute_preview(
        self,
        enabled: bool,
        retention_days: int,
        stored: str | None,
        now: datetime | None,
    ) -> RetentionPreview:
        observed_at = now or datetime.now(tz=timezone.utc)
        fingerprint = _fingerprint(stored, enabled, retention_days)
        current = await self.get_policy()
        warnings = self.warnings()
        if enabled and retention_days > DEFAULT_RETENTION_DAYS and "long_retention" not in warnings:
            warnings.append("long_retention")
        if not enabled:
            consequence = "stops_deletion" if current.enabled else "unchanged"
        elif not current.enabled:
            consequence = "starts_deletion"
        elif retention_days < current.retention_days:
            consequence = "deletes_more"
        elif retention_days > current.retention_days:
            consequence = "deletes_less"
        else:
            consequence = "unchanged"

        already: RetentionImpact | None = None
        newly: RetentionImpact | None = None
        result_state = "not_applicable"
        if enabled:
            proposed_cutoff = observed_at - timedelta(days=retention_days)
            current_cutoff = (
                observed_at - timedelta(days=current.retention_days) if current.enabled else None
            )
            await self._acquire_preview_slot()
            try:
                counted = await self._count_impacts(proposed_cutoff, current_cutoff)
            finally:
                self._preview_slots.release()
            if counted is None:
                result_state = "unavailable"
            else:
                total, already = counted
                newly = _newly_eligible(total, already)
                result_state = "partial" if total.partial or already.partial else "estimate"
        return RetentionPreview(
            current=current,
            proposed_enabled=enabled,
            proposed_days=retention_days,
            consequence=consequence,
            deletes_on_confirm=enabled,
            already_eligible=already,
            newly_eligible=newly,
            result_state=result_state,
            fingerprint=fingerprint,
            computed_at=observed_at,
            warnings=warnings,
            next_cleanup_at=self._scheduled_cleanup(),
            last_run=self._last_run.public() if self._last_run else None,
        )

    async def _acquire_preview_slot(self) -> None:
        try:
            await asyncio.wait_for(self._preview_slots.acquire(), PREVIEW_TIME_BUDGET_SECONDS)
        except TimeoutError:
            raise RetentionPreviewBusyError from None

    async def _count_impacts(
        self, proposed_cutoff: datetime, current_cutoff: datetime | None
    ) -> tuple[RetentionImpact, RetentionImpact] | None:
        """(everything eligible on confirm, the part already eligible), or None when unavailable."""
        deadline = time.monotonic() + PREVIEW_TIME_BUDGET_SECONDS

        def out_of_time() -> int:
            return 1 if time.monotonic() > deadline else 0

        connection: aiosqlite.Connection | None = None
        try:
            uri = Path(self._repository.db_path).resolve().as_uri() + "?mode=ro"
            connection = await aiosqlite.connect(uri, uri=True)
            await connection.execute("PRAGMA busy_timeout = 1000")
            await connection.execute("PRAGMA query_only = ON")
            await connection.set_progress_handler(out_of_time, _PREVIEW_PROGRESS_OPS)
            total = await count_retention_impact(
                connection,
                newer_cutoff=proposed_cutoff,
                older_cutoff=None,
                max_rows=PREVIEW_MAX_ROWS,
                data_dir=self._data_dir,
            )
            if current_cutoff is None:
                already = RetentionImpact()
            else:
                already = await count_retention_impact(
                    connection,
                    newer_cutoff=current_cutoff,
                    older_cutoff=None,
                    max_rows=PREVIEW_MAX_ROWS,
                    data_dir=self._data_dir,
                )
            return total, already
        except sqlite3.Error as error:
            # The message can carry a path or an identifier; only the type is logged.
            logger.warning("Retention impact preview unavailable (%s)", type(error).__name__)
            return None
        finally:
            if connection is not None:
                await connection.close()

    async def run_once(self, *, now: datetime | None = None) -> int:
        async with self._cleanup_lock:
            observed_at = now or datetime.now(tz=timezone.utc)
            policy = await self.get_policy()
            if not policy.enabled:
                return 0
            cutoff = observed_at - timedelta(days=policy.retention_days)
            run = RetentionRunProgress(started_at=datetime.now(tz=timezone.utc))
            self._last_run = run
            errors: list[str] = []
            try:
                await self._sweep_evidence(cutoff, observed_at, run, errors)
                await self._expire_embedded_event_pictures(cutoff, observed_at, run, errors)
            except asyncio.CancelledError:
                run.state = "cancelled"
                run.finished_at = datetime.now(tz=timezone.utc)
                raise
            except Exception:
                run.state = "failed"
                run.finished_at = datetime.now(tz=timezone.utc)
                raise

            run.state = "completed"
            run.finished_at = datetime.now(tz=timezone.utc)
            self._last_cleanup_at = observed_at
            self._last_error = errors[0][:240] if errors else None
            return run.expired

    async def _sweep_evidence(
        self,
        cutoff: datetime,
        observed_at: datetime,
        run: RetentionRunProgress,
        errors: list[str],
    ) -> None:
        after: tuple[datetime, str] | None = None
        while True:
            page = await self._repository.list_visual_evidence_before(
                cutoff, after=after, limit=self._batch_size
            )
            for evidence in page:
                await self._attempt(
                    run,
                    errors,
                    f"Evidence {evidence.id}",
                    self._expire_evidence(evidence, observed_at),
                )
            if len(page) < self._batch_size:
                return
            after = (page[-1].timestamp, page[-1].id)

    async def _attempt(
        self,
        run: RetentionRunProgress,
        errors: list[str],
        label: str,
        expiry,
    ) -> None:
        """Record one item's outcome; a failure is retried by the next sweep."""
        run.examined += 1
        try:
            outcome = await expiry
        except Exception as error:
            logger.exception("Could not expire %s", label)
            outcome = RetentionOutcome.FAILED
            # The exception text can carry a filesystem path; only its type is reported.
            errors.append(f"{label}: {type(error).__name__}")
        if outcome is RetentionOutcome.EXPIRED:
            run.expired += 1
            self._expired_count += 1
        elif outcome is RetentionOutcome.FAILED:
            run.failed += 1
            self._failure_count += 1
        else:
            run.skipped += 1
        # Yield between items so cancellation and other tasks are never starved by a sweep.
        await asyncio.sleep(0)

    async def _expire_evidence(self, evidence: Evidence, expired_at: datetime) -> RetentionOutcome:
        # The candidate list is only a hint: re-read the lifecycle now, so Evidence whose
        # Episode is not closed (or was already expired) never loses its bytes.
        if not await self._repository.evidence_retention_eligible(evidence.id):
            return RetentionOutcome.SKIPPED_INELIGIBLE
        artifacts = await self._repository.visual_artifacts_for_evidence(evidence.id)
        shared = await self._shared_artifacts(artifacts, excluding_evidence_id=evidence.id)
        paths = {evidence.file_path, *(artifact.file_path for artifact in artifacts)} - {""}
        if (
            evidence.metadata.get("format") == "hls-fmp4"
            and evidence.file_path
            and evidence.episode_id
            and not evidence.file_path.startswith("expired:")
        ):
            bundle_root = Path(evidence.file_path).parent.resolve()
            expected_root = Path(
                self._data_dir,
                "episodes",
                evidence.episode_id,
                "recordings",
                evidence.id,
            ).resolve()
            if bundle_root == expected_root:
                paths.add(str(bundle_root))
        # Bytes another live Evidence or Event still points at stay; this item's own
        # reference is tombstoned and the shared artifact expires with its last reference.
        paths -= {artifact.file_path for artifact in shared}
        if self._contains_active_path(paths):
            return RetentionOutcome.SKIPPED_ACTIVE

        freed = await asyncio.to_thread(self._measure, paths)
        await self._remove_paths(paths)
        self._release(freed)
        await self._thumbnails.discard(evidence)
        if evidence.episode_id:
            timelapse_dir = Path(
                self._data_dir,
                "episodes",
                evidence.episode_id,
                "timelapses",
            )
            await asyncio.to_thread(shutil.rmtree, timelapse_dir, True)
        await self._repository.mark_evidence_expired(
            evidence,
            expired_at=expired_at,
            artifact_ids=[artifact.id for artifact in artifacts],
        )
        return RetentionOutcome.EXPIRED

    async def _shared_artifacts(
        self,
        artifacts: list,
        *,
        excluding_evidence_id: str = "",
        excluding_event_id: str = "",
    ) -> list:
        return [
            artifact
            for artifact in artifacts
            if await self._repository.artifact_has_live_reference(
                artifact.id,
                excluding_evidence_id=excluding_evidence_id,
                excluding_event_id=excluding_event_id,
            )
        ]

    async def _expire_embedded_event_pictures(
        self,
        cutoff: datetime,
        expired_at: datetime,
        run: RetentionRunProgress,
        errors: list[str],
    ) -> None:
        after: tuple[datetime, str] | None = None
        while True:
            events = await self._repository.list_event_pictures_before(
                cutoff, after=after, limit=self._batch_size
            )
            for event in events:
                if not self._has_embedded_picture(event):
                    continue
                await self._attempt(
                    run,
                    errors,
                    f"Event picture {event.id}",
                    self._expire_event_picture(event, expired_at),
                )
            if len(events) < self._batch_size:
                return
            last = events[-1]
            after = (last.timestamp, last.id)

    async def _expire_event_picture(self, event: Event, expired_at: datetime) -> RetentionOutcome:
        if not await self._repository.event_visual_retention_eligible(event.id):
            return RetentionOutcome.SKIPPED_INELIGIBLE
        artifacts = await self._repository.visual_artifacts_for_event(event.id)
        shared = await self._shared_artifacts(artifacts, excluding_event_id=event.id)
        paths = {event.raw_payload_path or "", *(item.file_path for item in artifacts)} - {""}
        paths -= {artifact.file_path for artifact in shared}
        if self._contains_active_path(paths):
            return RetentionOutcome.SKIPPED_ACTIVE
        freed = await asyncio.to_thread(self._measure, paths)
        await self._remove_paths(paths)
        self._release(freed)
        await self._repository.mark_event_visual_expired(
            event,
            expired_at=expired_at,
            artifact_ids=[artifact.id for artifact in artifacts],
        )
        return RetentionOutcome.EXPIRED

    @staticmethod
    def _has_embedded_picture(event: Event) -> bool:
        descriptor = event.metadata.get("embedded_picture")
        return bool(
            event.raw_payload_path
            and isinstance(descriptor, dict)
            and isinstance(descriptor.get("byte_size"), int)
            and descriptor["byte_size"] > 0
        )

    def _contains_active_path(self, paths: set[str]) -> bool:
        active = {os.path.abspath(path) for path in self._active_paths()}
        return any(
            os.path.abspath(path) in active for path in paths if not path.startswith("expired:")
        )

    @staticmethod
    def _measure(paths: set[str]) -> tuple[int, bool]:
        """Size of the plain files about to be removed, and whether a directory is among them."""
        freed = 0
        has_directory = False
        for path in paths:
            if path.startswith("expired:"):
                continue
            try:
                if os.path.isdir(path):
                    has_directory = True
                elif os.path.isfile(path):
                    freed += os.path.getsize(path)
            except OSError:
                has_directory = True  # Unsized change: let the next scan reconcile it.
        return freed, has_directory

    def _release(self, freed: tuple[int, bool]) -> None:
        """Tell the storage cache what the removal freed, or that it must be re-measured."""
        if self._storage_usage is None:
            return
        size, has_directory = freed
        if size:
            self._storage_usage.adjust(-size)
        if has_directory:
            self._storage_usage.mark_stale()

    @staticmethod
    async def _remove_paths(paths: set[str]) -> None:
        for path in sorted(paths, key=lambda value: len(Path(value).parts), reverse=True):
            if path.startswith("expired:"):
                continue
            try:
                if os.path.isdir(path):
                    await asyncio.to_thread(shutil.rmtree, path)
                else:
                    await asyncio.to_thread(os.remove, path)
            except FileNotFoundError:
                continue

    async def reconcile(self) -> int:
        """Repair journal/manifest records an interrupted expiry left behind.

        Run once at startup, before the first sweep. It never deletes bytes.
        """
        async with self._cleanup_lock:
            repaired = await self._repository.reconcile_expiry_records()
        if repaired:
            logger.info("Recovered %d interrupted retention journal entries", repaired)
        return repaired

    async def _cleanup_loop(self) -> None:
        self._initial_cleanup_state = "running"
        try:
            await self.reconcile()
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._initial_cleanup_state = "failed"
            self._failure_count += 1
            self._last_error = str(error)[:240]
            logger.exception("Initial visual Evidence retention cleanup failed")
        else:
            self._initial_cleanup_state = "failed" if self._last_error else "completed"

        while self._running:
            try:
                self._next_cleanup_at = datetime.now(tz=timezone.utc) + timedelta(
                    seconds=self._interval_seconds
                )
                await asyncio.sleep(self._interval_seconds)
                self._next_cleanup_at = None
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._failure_count += 1
                self._last_error = str(error)[:240]
                logger.exception("Visual Evidence retention cleanup failed")

    def warnings(self) -> list[str]:
        """Stable codes for conditions the operator must see; never stored text."""
        warnings = []
        if self._policy_unreadable:
            warnings.append("policy_unreadable")
        if self._policy.enabled and self._policy.retention_days > DEFAULT_RETENTION_DAYS:
            warnings.append("long_retention")
        return warnings

    def _scheduled_cleanup(self) -> datetime | None:
        """When the loop next sweeps; unknown while stopped, sweeping, or disabled."""
        if self._running and self._policy.enabled:
            return self._next_cleanup_at
        return None

    def status(self) -> dict:
        next_cleanup_at = self._scheduled_cleanup()
        return {
            "running": self._running,
            "state": "degraded"
            if self._last_error
            else "healthy"
            if self._running
            else "unavailable",
            "enabled": self._policy.enabled,
            "retention_days": self._policy.retention_days,
            "policy_state": self._policy.state,
            "warnings": self.warnings(),
            "confirmed_at": (
                self._policy.confirmed_at.isoformat() if self._policy.confirmed_at else None
            ),
            "last_cleanup_at": self._last_cleanup_at.isoformat() if self._last_cleanup_at else None,
            "last_run": self._last_run.public() if self._last_run else None,
            "next_cleanup_at": next_cleanup_at.isoformat() if next_cleanup_at else None,
            "initial_cleanup": self._initial_cleanup_state,
            "expired_count": self._expired_count,
            "failure_count": self._failure_count,
            "last_error": self._last_error,
        }
