"""Retention impact preview: bounded, read-only counts that use cleanup's eligibility rules."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from episode import retention as retention_module
from episode.api.routes import create_api
from episode.api.thumbnails import ThumbnailCache
from episode.config import EpisodeConfig
from episode.domain.models import (
    Area,
    Device,
    Episode,
    EpisodeState,
    Event,
    Evidence,
    IngestionReceipt,
)
from episode.retention import (
    RETENTION_POLICY_SETTING,
    RetentionPolicy,
    RetentionPreviewBusyError,
    RetentionPreviewRequiredError,
    RetentionService,
    StaleRetentionPreviewError,
)
from episode.storage import repository as repository_module
from episode.storage.repository import Repository, count_retention_impact

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=30)


def _age(days: int) -> datetime:
    return NOW - timedelta(days=days)


async def _repository(tmp_path):
    repository = Repository(EpisodeConfig(data_dir=str(tmp_path)))
    await repository.initialize()
    await repository.upsert_area(Area(id="driveway", name="Driveway"))
    await repository.upsert_device(
        Device(id="camera", name="Camera", device_type="camera", area_id="driveway")
    )
    return repository


async def _episode(repository, episode_id, state=EpisodeState.CLOSED):
    return await repository.create_episode(
        Episode(
            id=episode_id,
            primary_area_id="driveway",
            start_time=_age(90),
            end_time=_age(90) + timedelta(minutes=5),
            state=state,
        )
    )


async def _snapshot(
    repository, tmp_path, evidence_id, *, days=40, episode_id=None, content=None, **overrides
):
    path = tmp_path / f"{evidence_id}.jpg"
    path.write_bytes(content if content is not None else b"visual " + evidence_id.encode())
    fields = {
        "id": evidence_id,
        "device_id": "camera",
        "area_id": "driveway",
        "timestamp": _age(days),
        "evidence_type": "snapshot",
        "file_path": str(path),
        "mime_type": "image/jpeg",
        "episode_id": episode_id,
    }
    fields.update(overrides)
    return await repository.create_evidence(Evidence(**fields)), path


async def _picture(
    repository,
    tmp_path,
    event_id,
    *,
    days=40,
    episode_id=None,
    picture_bytes=10,
    descriptor=None,
):
    path = tmp_path / f"{event_id}.bin"
    path.write_bytes(b"header" + b"j" * 30)
    metadata = {
        "embedded_picture": descriptor
        if descriptor is not None
        else {"offset": 6, "byte_size": picture_bytes, "mime_type": "image/jpeg"}
    }
    return await repository.create_event(
        Event(
            id=event_id,
            device_id="camera",
            area_id="driveway",
            timestamp=_age(days),
            event_type="door_access",
            source="test",
            dedup_key=event_id,
            raw_payload_path=str(path),
            metadata=metadata,
            episode_id=episode_id,
        )
    )


async def _impact(repository, tmp_path, *, newer=CUTOFF, older=None, max_rows=1000):
    return await count_retention_impact(
        repository._conn,
        newer_cutoff=newer,
        older_cutoff=older,
        max_rows=max_rows,
        data_dir=str(tmp_path),
    )


@pytest.mark.asyncio
async def test_window_counts_only_items_between_cutoffs(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for name, days in (("young", 10), ("middle", 20), ("old", 40), ("older", 60)):
            await _snapshot(repository, tmp_path, name, days=days, episode_id="closed")

        impact = await _impact(repository, tmp_path, newer=_age(30), older=_age(50))

        assert impact.items == 1
        assert impact.partial is False
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_no_older_cutoff_counts_all_older_than_newer_cutoff(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for name, days in (("young", 10), ("old", 40), ("older", 60)):
            await _snapshot(repository, tmp_path, name, days=days, episode_id="closed")

        impact = await _impact(repository, tmp_path)

        assert impact.items == 2
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_unassigned_items_are_included_and_reported(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "assigned", episode_id="closed")
        await _snapshot(repository, tmp_path, "loose-1")
        await _snapshot(repository, tmp_path, "loose-2")
        await _snapshot(
            repository,
            tmp_path,
            "loose-recording",
            evidence_type="incomplete_recording",
            mime_type="",
        )

        impact = await _impact(repository, tmp_path)

        assert impact.items == 4
        assert impact.unassigned_items == 3
        assert impact.incomplete_recordings == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [EpisodeState.ACTIVE, EpisodeState.QUIESCENT, EpisodeState.FINALIZING]
)
async def test_open_episode_items_are_protected_not_counted(tmp_path, state):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "open", state)
        await _snapshot(repository, tmp_path, "held-back", episode_id="open")
        await _picture(repository, tmp_path, "held-back-door", episode_id="open")

        impact = await _impact(repository, tmp_path)

        assert (impact.items, impact.pictures) == (0, 0)
        assert impact.protected_items == 2
        assert impact.protected_partial is False
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_expired_items_are_excluded(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        expired, _ = await _snapshot(repository, tmp_path, "expired", episode_id="closed")
        await _snapshot(repository, tmp_path, "live", episode_id="closed")
        await repository.mark_evidence_expired(expired, expired_at=NOW, artifact_ids=[])

        impact = await _impact(repository, tmp_path)

        assert impact.items == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_bytes_exclude_shared_unknown_and_mismatched_bundles(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        plain, _ = await _snapshot(
            repository, tmp_path, "plain", episode_id="closed", content=b"x" * 100
        )
        first, shared_path = await _snapshot(
            repository, tmp_path, "shared-a", episode_id="closed", content=b"y" * 50
        )
        await _snapshot(
            repository,
            tmp_path,
            "shared-b",
            episode_id="closed",
            file_path=str(shared_path),
            artifact_id=first.artifact_id,
            byte_size=first.byte_size,
            sha256=first.sha256,
        )
        # No file and no recorded size: nothing to sum.
        await repository.create_evidence(
            Evidence(
                id="unsized",
                device_id="camera",
                area_id="driveway",
                timestamp=_age(40),
                evidence_type="snapshot",
                file_path=str(tmp_path / "missing.jpg"),
                mime_type="image/jpeg",
                episode_id="closed",
            )
        )
        bundle = tmp_path / "episodes" / "closed" / "recordings" / "good"
        bundle.mkdir(parents=True)
        (bundle / "index.m3u8").write_bytes(b"#EXTM3U")
        await repository.create_evidence(
            Evidence(
                id="good",
                device_id="camera",
                area_id="driveway",
                timestamp=_age(40),
                evidence_type="recording",
                file_path=str(bundle / "index.m3u8"),
                mime_type="application/vnd.apple.mpegurl",
                episode_id="closed",
                metadata={"format": "hls-fmp4", "bundle_bytes": 1000},
            )
        )
        stray = tmp_path / "elsewhere" / "bad"
        stray.mkdir(parents=True)
        (stray / "index.m3u8").write_bytes(b"#EXTM3U")
        await repository.create_evidence(
            Evidence(
                id="bad",
                device_id="camera",
                area_id="driveway",
                timestamp=_age(40),
                evidence_type="recording",
                file_path=str(stray / "index.m3u8"),
                mime_type="application/vnd.apple.mpegurl",
                episode_id="closed",
                metadata={"format": "hls-fmp4", "bundle_bytes": 5000},
            )
        )

        impact = await _impact(repository, tmp_path)

        assert impact.items == 6
        assert impact.known_bytes == plain.byte_size + 1000
        assert impact.shared_file_items == 2
        assert impact.unknown_size_items == 1
        assert impact.mismatched_bundle_items == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_bundle_directory_checks_run_in_one_worker_thread(tmp_path, monkeypatch):
    """Resolving paths is blocking filesystem work; it must not run on the event loop."""
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for name in ("one", "two"):
            bundle = tmp_path / "episodes" / "closed" / "recordings" / name
            bundle.mkdir(parents=True)
            (bundle / "index.m3u8").write_bytes(b"#EXTM3U")
            await repository.create_evidence(
                Evidence(
                    id=name,
                    device_id="camera",
                    area_id="driveway",
                    timestamp=_age(40),
                    evidence_type="recording",
                    file_path=str(bundle / "index.m3u8"),
                    mime_type="application/vnd.apple.mpegurl",
                    episode_id="closed",
                    metadata={"format": "hls-fmp4", "bundle_bytes": 10},
                )
            )
        real = repository_module._bundle_directories_match
        threads = []

        def recording(*args, **kwargs):
            threads.append(threading.get_ident())
            return real(*args, **kwargs)

        monkeypatch.setattr(repository_module, "_bundle_directories_match", recording)
        loop_thread = threading.get_ident()

        impact = await _impact(repository, tmp_path)

        assert impact.known_bytes == 20 and impact.mismatched_bundle_items == 0
        assert len(threads) == 1  # every candidate is checked in a single worker call
        assert threads[0] != loop_thread
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_pictures_and_picture_bytes_are_counted(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _picture(repository, tmp_path, "door-1", episode_id="closed", picture_bytes=10)
        await _picture(repository, tmp_path, "door-2", picture_bytes=25)

        impact = await _impact(repository, tmp_path)

        assert impact.pictures == 2
        assert impact.picture_bytes == 35
        assert impact.items == 0
        assert impact.unassigned_items == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_impact_count_is_bounded_and_partial(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for index in range(40):
            await _snapshot(repository, tmp_path, f"item-{index:02d}", episode_id="closed")

        impact = await _impact(repository, tmp_path, max_rows=10)

        assert impact.partial is True
        assert impact.examined_rows <= 11
        assert impact.items == 10
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_protected_count_is_bounded(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "open", EpisodeState.ACTIVE)
        for index in range(40):
            await _snapshot(repository, tmp_path, f"held-{index:02d}", episode_id="open")

        impact = await _impact(repository, tmp_path, max_rows=10)

        assert impact.protected_partial is True
        assert impact.protected_items == 10
        assert impact.items == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_evidence_count_matches_cleanup_candidates(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _episode(repository, "archived", EpisodeState.ARCHIVED)
        await _episode(repository, "open", EpisodeState.ACTIVE)
        await _episode(repository, "finalizing", EpisodeState.FINALIZING)
        await _snapshot(repository, tmp_path, "closed-1", episode_id="closed")
        await _snapshot(repository, tmp_path, "archived-1", episode_id="archived")
        await _snapshot(repository, tmp_path, "open-1", episode_id="open")
        await _snapshot(repository, tmp_path, "finalizing-1", episode_id="finalizing")
        await _snapshot(repository, tmp_path, "loose")
        await _snapshot(repository, tmp_path, "young", days=5, episode_id="closed")
        await _snapshot(
            repository,
            tmp_path,
            "document",
            episode_id="closed",
            mime_type="application/pdf",
            evidence_type="document",
        )
        await _snapshot(
            repository,
            tmp_path,
            "clip",
            episode_id="closed",
            mime_type="video/mp4",
            evidence_type="clip",
        )
        await _snapshot(
            repository,
            tmp_path,
            "no-mime-recording",
            episode_id="closed",
            mime_type="",
            evidence_type="recording",
        )
        expired, _ = await _snapshot(repository, tmp_path, "expired", episode_id="closed")
        await repository.mark_evidence_expired(expired, expired_at=NOW, artifact_ids=[])

        candidates = await repository.list_visual_evidence_before(CUTOFF, limit=1000)
        impact = await _impact(repository, tmp_path)

        assert impact.items == len(candidates)
        assert {item.id for item in candidates} == {
            "closed-1",
            "archived-1",
            "loose",
            "clip",
            "no-mime-recording",
        }
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_picture_count_matches_cleanup_candidates(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _episode(repository, "open", EpisodeState.ACTIVE)
        await _picture(repository, tmp_path, "pic-closed", episode_id="closed")
        await _picture(repository, tmp_path, "pic-loose")
        await _picture(repository, tmp_path, "pic-open", episode_id="open")
        await _picture(repository, tmp_path, "pic-young", days=3, episode_id="closed")
        # A payload path without a usable picture descriptor is not a candidate.
        await _picture(repository, tmp_path, "no-size", descriptor={"offset": 6})
        await _picture(repository, tmp_path, "zero-size", picture_bytes=0)
        await _picture(repository, tmp_path, "text-size", descriptor={"byte_size": "10"})
        await _picture(repository, tmp_path, "float-size", descriptor={"byte_size": 10.5})
        await _picture(repository, tmp_path, "bool-size", descriptor={"byte_size": True})
        await repository.create_event(
            Event(
                id="no-descriptor",
                device_id="camera",
                area_id="driveway",
                timestamp=_age(40),
                event_type="motion",
                source="test",
                dedup_key="no-descriptor",
                raw_payload_path=str(tmp_path / "payload.bin"),
                metadata={},
            )
        )

        listed = await repository.list_event_pictures_before(CUTOFF, limit=1000)
        cleanup_ids = {
            event.id for event in listed if RetentionService._has_embedded_picture(event)
        }
        impact = await _impact(repository, tmp_path)

        assert cleanup_ids == {"pic-closed", "pic-loose"}
        assert impact.pictures == len(cleanup_ids)
        # The shared fragment is the filter: the query returns exactly the countable events.
        assert {event.id for event in listed} == cleanup_ids
    finally:
        await repository.close()


# --- RetentionService.preview -------------------------------------------------------------


def _service(repository, tmp_path, **kwargs):
    return RetentionService(
        repository, str(tmp_path), ThumbnailCache(tmp_path / "cache" / "thumbnails"), **kwargs
    )


async def _store_policy(repository, *, enabled=True, days=30, confirmed=True):
    """Store a policy directly, without the immediate cleanup ``set_policy`` performs."""
    await repository.set_system_setting(
        RETENTION_POLICY_SETTING,
        json.dumps(
            {
                "enabled": enabled,
                "retention_days": days,
                "confirmed_at": NOW.isoformat() if confirmed else None,
            },
            separators=(",", ":"),
        ),
    )


async def _database_state(repository, tmp_path):
    tables = {}
    for table in ("evidence", "evidence_expirations", "system_settings", "events", "raw_artifacts"):
        rows = await repository._conn.execute_fetchall(f"SELECT * FROM {table} ORDER BY 1")
        tables[table] = [tuple(row) for row in rows]
    files = sorted(
        (str(path.relative_to(tmp_path)), path.stat().st_size)
        for path in tmp_path.rglob("*")
        if path.is_file() and path.name != "episode.db" and not path.name.startswith("episode.db-")
    )
    return tables, files


@pytest.mark.asyncio
async def test_preview_is_read_only(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", days=40, episode_id="closed")
        await _snapshot(repository, tmp_path, "mid", days=20, episode_id="closed")
        await _picture(repository, tmp_path, "door", episode_id="closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        before = await _database_state(repository, tmp_path)
        changes = repository._conn.total_changes

        preview = await service.preview(enabled=True, retention_days=7, now=NOW)

        assert preview.newly_eligible.items == 1
        assert repository._conn.total_changes == changes
        assert await _database_state(repository, tmp_path) == before
    finally:
        await repository.close()


def _track_connections(monkeypatch):
    """Record every connection the preview opens so tests can check it was closed."""
    opened = []
    real_connect = retention_module.aiosqlite.connect

    async def tracking(*args, **kwargs):
        connection = await real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(retention_module.aiosqlite, "connect", tracking)
    return opened


async def _assert_closed(connection):
    with pytest.raises(ValueError):
        await connection.execute("SELECT 1")


@pytest.mark.asyncio
async def test_slow_preview_never_blocks_or_interrupts_repository_writes(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        monkeypatch.setattr(retention_module, "PREVIEW_TIME_BUDGET_SECONDS", 1.0)
        opened = _track_connections(monkeypatch)
        real_count = retention_module.count_retention_impact

        async def slow_count(conn, **kwargs):
            # Occupy the preview connection with work far longer than the budget.
            await conn.execute_fetchall(
                "WITH RECURSIVE n(x) AS "
                "(SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 2000000000) "
                "SELECT COUNT(*) FROM n"
            )
            return await real_count(conn, **kwargs)

        monkeypatch.setattr(retention_module, "count_retention_impact", slow_count)

        async def timed(awaitable):
            result = await awaitable
            return result, time.monotonic()

        async def writes():
            for index in range(20):
                await _snapshot(repository, tmp_path, f"live-{index}", days=1)

        # Relative ordering instead of a wall-clock bound: if the preview stalled the main
        # connection, the writes could only finish after the preview did.
        (preview, preview_done), (_, writes_done) = await asyncio.gather(
            timed(service.preview(enabled=True, retention_days=7, now=NOW)), timed(writes())
        )

        assert writes_done < preview_done
        assert preview.result_state == "unavailable"
        assert preview.newly_eligible is None and preview.already_eligible is None
        assert preview.fingerprint
        rows = await repository._conn.execute_fetchall("SELECT COUNT(*) FROM evidence")
        assert rows[0][0] == 20
        # Timing out is not a reason to leak the preview connection.
        assert len(opened) == 1
        await _assert_closed(opened[0])
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_connection_is_closed_when_the_preview_is_cancelled(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        counting = asyncio.Event()

        async def hang(conn, **kwargs):
            counting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(retention_module, "count_retention_impact", hang)
        task = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        await asyncio.wait_for(counting.wait(), timeout=10)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(opened) == 1
        await _assert_closed(opened[0])
    finally:
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "proposed", "consequence", "deletes"),
    [
        ((True, 30), (True, 7), "deletes_more", True),
        ((True, 7), (True, 30), "deletes_less", True),
        ((True, 30), (False, 30), "stops_deletion", False),
        ((False, 30), (True, 30), "starts_deletion", True),
        ((True, 30), (True, 30), "unchanged", True),
        ((False, 30), (False, 7), "unchanged", False),
    ],
)
async def test_preview_consequences(tmp_path, current, proposed, consequence, deletes):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository, enabled=current[0], days=current[1])
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=proposed[0], retention_days=proposed[1], now=NOW)

        assert preview.consequence == consequence
        assert preview.deletes_on_confirm is deletes
        assert (preview.current.enabled, preview.current.retention_days) == current
        assert (preview.proposed_enabled, preview.proposed_days) == proposed
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_splits_already_eligible_from_newly_eligible(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _episode(repository, "open", EpisodeState.ACTIVE)
        await _snapshot(repository, tmp_path, "overdue", days=40, episode_id="closed")
        await _snapshot(repository, tmp_path, "soon", days=20, episode_id="closed")
        await _snapshot(repository, tmp_path, "soon-open", days=20, episode_id="open")
        await _snapshot(repository, tmp_path, "recent", days=2, episode_id="closed")
        await _picture(repository, tmp_path, "door-old", days=45, episode_id="closed")
        await _picture(repository, tmp_path, "door-soon", days=15, episode_id="closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=True, retention_days=7, now=NOW)

        assert preview.result_state == "estimate"
        assert (preview.already_eligible.items, preview.already_eligible.pictures) == (1, 1)
        assert (preview.newly_eligible.items, preview.newly_eligible.pictures) == (1, 1)
        assert preview.newly_eligible.protected_items == 1
        assert preview.newly_eligible.picture_bytes == 10
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_unchanged_period_reports_backlog_deleted_on_confirm(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for index in range(3):
            await _snapshot(repository, tmp_path, f"backlog-{index}", days=40, episode_id="closed")
        await _store_policy(repository)  # cleanup has not run since
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=True, retention_days=30, now=NOW)

        assert preview.consequence == "unchanged"
        assert preview.deletes_on_confirm is True
        assert preview.already_eligible.items == 3
        assert preview.newly_eligible.items == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_reports_partial_count(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        for index in range(12):
            await _snapshot(repository, tmp_path, f"item-{index:02d}", days=40, episode_id="closed")
        monkeypatch.setattr(retention_module, "PREVIEW_MAX_ROWS", 5)
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=True, retention_days=30, now=NOW)

        assert preview.result_state == "partial"
        assert preview.already_eligible.partial is True
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_disabled_proposal_is_not_applicable(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", days=40, episode_id="closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=False, retention_days=30, now=NOW)

        assert preview.result_state == "not_applicable"
        assert preview.consequence == "stops_deletion"
        assert preview.deletes_on_confirm is False
        assert preview.already_eligible is None and preview.newly_eligible is None
        assert preview.fingerprint
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_rejects_periods_outside_the_allowed_range(tmp_path):
    repository = await _repository(tmp_path)
    try:
        service = _service(repository, tmp_path)
        for days in (0, 3651):
            with pytest.raises(ValueError):
                await service.preview(enabled=True, retention_days=days)
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_with_unreadable_policy_uses_fallback_and_flags_it(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await repository.set_system_setting(RETENTION_POLICY_SETTING, "{not json")
        service = _service(repository, tmp_path)

        preview = await service.preview(enabled=True, retention_days=90, now=NOW)

        assert preview.current == RetentionPolicy()
        assert "policy_unreadable" in preview.warnings
        assert "long_retention" in preview.warnings
        assert preview.fingerprint == await service.policy_fingerprint(
            enabled=True, retention_days=90
        )
        # Reading the damaged value must not rewrite it.
        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == "{not json"
    finally:
        await repository.close()


def _digest(stored, enabled, days):
    text = f"{stored}\x1f{'1' if enabled else '0'}\x1f{days}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@pytest.mark.asyncio
async def test_fingerprint_binds_stored_value_absent_sentinel_and_proposal(tmp_path):
    repository = await _repository(tmp_path)
    try:
        service = _service(repository, tmp_path)
        assert await service.policy_fingerprint(enabled=True, retention_days=7) == _digest(
            "<absent>", True, 7
        )

        await _store_policy(repository, days=14)
        stored = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        first = await service.policy_fingerprint(enabled=True, retention_days=7)
        assert first == _digest(stored, True, 7)
        assert len(first) == 16

        await _store_policy(repository, days=15)
        assert await service.policy_fingerprint(enabled=True, retention_days=7) != first
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_fingerprint_differs_per_proposal(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository, days=30)
        service = _service(repository, tmp_path)
        proposals = [(True, 7), (True, 1), (True, 30), (False, 7), (False, 30)]
        fingerprints = {
            await service.policy_fingerprint(enabled=enabled, retention_days=days)
            for enabled, days in proposals
        }
        assert len(fingerprints) == len(proposals)
        # The same proposal against the same stored policy is stable.
        assert await service.policy_fingerprint(enabled=True, retention_days=7) == (
            await service.policy_fingerprint(enabled=True, retention_days=7)
        )
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_returns_the_fingerprint_for_its_own_proposal(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository, days=30)
        service = _service(repository, tmp_path)
        seven = await service.preview(enabled=True, retention_days=7, now=NOW)
        one = await service.preview(enabled=True, retention_days=1, now=NOW)
        assert seven.fingerprint == await service.policy_fingerprint(enabled=True, retention_days=7)
        assert one.fingerprint == await service.policy_fingerprint(enabled=True, retention_days=1)
        assert seven.fingerprint != one.fingerprint
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_next_cleanup_at_is_reported_and_cleared(tmp_path):
    repository = await _repository(tmp_path)
    service = _service(repository, tmp_path, interval_seconds=3600)
    try:
        assert service.status()["next_cleanup_at"] is None
        await service.start()
        for _ in range(200):
            if service.status()["next_cleanup_at"]:
                break
            await asyncio.sleep(0.01)
        scheduled = datetime.fromisoformat(service.status()["next_cleanup_at"])
        assert (
            timedelta(minutes=59) < scheduled - datetime.now(tz=timezone.utc) <= timedelta(hours=1)
        )

        preview = await service.preview(enabled=True, retention_days=30)
        assert preview.next_cleanup_at == scheduled

        await _store_policy(repository, enabled=False)
        await service.get_policy()
        assert service.status()["next_cleanup_at"] is None

        await _store_policy(repository, enabled=True)
        await service.get_policy()
        await service.stop()
        assert service.status()["next_cleanup_at"] is None
    finally:
        await service.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_preview_logs_no_paths_or_ids(tmp_path, monkeypatch, caplog):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "secret-evidence-id", days=40, episode_id="closed")
        await _picture(repository, tmp_path, "secret-event-id", episode_id="closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        caplog.set_level(logging.DEBUG)

        await service.preview(enabled=True, retention_days=7, now=NOW)

        async def interrupted(conn, **kwargs):
            raise sqlite3.OperationalError(f"interrupted {tmp_path} secret-evidence-id")

        monkeypatch.setattr(retention_module, "count_retention_impact", interrupted)
        unavailable = await service.preview(enabled=True, retention_days=7, now=NOW)

        assert unavailable.result_state == "unavailable"
        assert str(tmp_path) not in caplog.text
        assert "secret-evidence-id" not in caplog.text
        assert "secret-event-id" not in caplog.text
    finally:
        await repository.close()


# --- HTTP API -----------------------------------------------------------------------------

FIXTURE = Path(__file__).parent / "fixtures" / "retention_preview_response.json"
PREVIEW_URL = "/api/v1/settings/retention/preview"
SETTINGS_URL = "/api/v1/settings/retention"
PREVIEW_REQUIRED = "Review the retention preview before confirming."
PREVIEW_STALE = (
    "The retention policy changed after this preview. Review the new preview before confirming."
)


@asynccontextmanager
async def _client(repository, tmp_path, service=None):
    thumbnails = ThumbnailCache(tmp_path / "cache" / "thumbnails")
    service = service or RetentionService(repository, str(tmp_path), thumbnails)
    app = create_api(repository, str(tmp_path), thumbnail_cache=thumbnails, retention=service)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, service


async def _expirations(repository):
    rows = await repository._conn.execute_fetchall("SELECT COUNT(*) FROM evidence_expirations")
    return rows[0][0]


def _strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


@pytest.mark.asyncio
async def test_preview_endpoint_shape_has_no_paths_or_ids(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed-episode")
        await _snapshot(repository, tmp_path, "secret-evidence", episode_id="closed-episode")
        await _picture(repository, tmp_path, "secret-event", episode_id="closed-episode")
        async with _client(repository, tmp_path) as (client, _):
            response = await client.get(
                PREVIEW_URL, params={"enabled": "true", "retention_days": 7}
            )

        assert response.status_code == 200
        body = response.json()
        assert body["result_state"] == "estimate"
        # Under the default 30-day policy these items are already eligible; 7 days adds none.
        assert body["already_eligible"]["items"] + body["newly_eligible"]["items"] == 1
        assert body["already_eligible"]["pictures"] + body["newly_eligible"]["pictures"] == 1
        text = " ".join(_strings(body))
        for forbidden in (str(tmp_path), "secret-evidence", "secret-event", "closed-episode"):
            assert forbidden not in text
        assert {key for key in _strings(body) if "path" in key or key.endswith("_id")} == set()
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_endpoint_validates_the_proposed_policy(tmp_path):
    repository = await _repository(tmp_path)
    try:
        async with _client(repository, tmp_path) as (client, _):
            for params in (
                {"enabled": "true", "retention_days": 0},
                {"enabled": "true", "retention_days": 3651},
                {"enabled": "true"},
                {"retention_days": 7},
            ):
                assert (await client.get(PREVIEW_URL, params=params)).status_code == 422
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_endpoint_is_unavailable_without_a_retention_service(tmp_path):
    repository = await _repository(tmp_path)
    try:
        app = create_api(repository, str(tmp_path))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                PREVIEW_URL, params={"enabled": "true", "retention_days": 7}
            )

        assert response.status_code == 503
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_response_matches_golden_fixture(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _episode(repository, "open", EpisodeState.ACTIVE)
        await _snapshot(
            repository, tmp_path, "overdue", days=40, episode_id="closed", content=b"a" * 120
        )
        await _snapshot(repository, tmp_path, "overdue-loose", days=45, content=b"b" * 80)
        await _snapshot(
            repository, tmp_path, "soon", days=20, episode_id="closed", content=b"c" * 60
        )
        await _snapshot(repository, tmp_path, "soon-open", days=20, episode_id="open")
        await _picture(
            repository, tmp_path, "door-soon", days=15, episode_id="closed", picture_bytes=25
        )
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        real_preview = service.preview

        async def frozen(**kwargs):
            return await real_preview(now=NOW, **kwargs)

        monkeypatch.setattr(service, "preview", frozen)
        async with _client(repository, tmp_path, service) as (client, _):
            response = await client.get(
                PREVIEW_URL, params={"enabled": "true", "retention_days": 7}
            )

        assert response.status_code == 200
        if os.environ.get("UPDATE_RETENTION_PREVIEW_FIXTURE") == "1":
            FIXTURE.write_text(json.dumps(response.json(), indent=2, sort_keys=True) + "\n")
        assert response.json() == json.loads(FIXTURE.read_text())
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_enabled_save_without_fingerprint_is_rejected(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", episode_id="closed")
        await _store_policy(repository, days=30)
        before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        async with _client(repository, tmp_path) as (client, service):
            service.run_once = _fail_if_called
            response = await client.put(SETTINGS_URL, json={"enabled": True, "retention_days": 7})

        assert response.status_code == 428
        assert response.json()["error"]["message"] == PREVIEW_REQUIRED
        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == before
        assert await _expirations(repository) == 0
    finally:
        await repository.close()


async def _fail_if_called(*args, **kwargs):
    raise AssertionError("cleanup must not run")


@pytest.mark.asyncio
async def test_stale_fingerprint_is_rejected_and_nothing_changes(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", episode_id="closed")
        await _store_policy(repository, days=30)
        async with _client(repository, tmp_path) as (client, service):
            preview = (
                await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            ).json()
            await _store_policy(repository, days=45)  # another operator saved in between
            before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
            service.run_once = _fail_if_called

            response = await client.put(
                SETTINGS_URL,
                json={
                    "enabled": True,
                    "retention_days": 7,
                    "preview_fingerprint": preview["fingerprint"],
                },
            )

        assert response.status_code == 409
        assert response.json()["error"]["message"] == PREVIEW_STALE
        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == before
        assert await _expirations(repository) == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_fingerprint_from_another_proposal_is_rejected(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        evidence, path = await _snapshot(repository, tmp_path, "old", days=3, episode_id="closed")
        await _store_policy(repository, days=30)
        before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        async with _client(repository, tmp_path) as (client, service):
            preview = (
                await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            ).json()
            service.run_once = _fail_if_called

            # A 30 -> 7 preview was reviewed; saving 30 -> 1 is a different change.
            response = await client.put(
                SETTINGS_URL,
                json={
                    "enabled": True,
                    "retention_days": 1,
                    "preview_fingerprint": preview["fingerprint"],
                },
            )

        assert response.status_code == 409
        assert response.json()["error"]["message"] == PREVIEW_STALE
        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == before
        assert json.loads(before)["confirmed_at"] == NOW.isoformat()
        assert await _expirations(repository) == 0
        assert (await repository.get_evidence(evidence.id)).availability == "available"
        assert path.exists()
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_concurrent_saves_with_same_fingerprint_apply_once(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", episode_id="closed")
        async with _client(repository, tmp_path) as (client, _):
            preview = (
                await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            ).json()
            body = {
                "enabled": True,
                "retention_days": 7,
                "preview_fingerprint": preview["fingerprint"],
            }

            first, second = await asyncio.gather(
                client.put(SETTINGS_URL, json=body), client.put(SETTINGS_URL, json=body)
            )

        assert sorted([first.status_code, second.status_code]) == [200, 409]
        stored = json.loads(await repository.get_system_setting(RETENTION_POLICY_SETTING))
        assert stored["retention_days"] == 7
        assert await _expirations(repository) == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_disable_needs_no_fingerprint(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        evidence, path = await _snapshot(repository, tmp_path, "old", episode_id="closed")
        async with _client(repository, tmp_path) as (client, _):
            response = await client.put(SETTINGS_URL, json={"enabled": False, "retention_days": 30})

        assert response.status_code == 200
        assert response.json()["policy_state"] == "disabled"
        assert path.exists() and await _expirations(repository) == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_disable_ignores_a_stale_or_unknown_fingerprint(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository, days=30)
        async with _client(repository, tmp_path) as (client, _):
            response = await client.put(
                SETTINGS_URL,
                json={
                    "enabled": False,
                    "retention_days": 30,
                    "preview_fingerprint": "not-the-current-fingerprint",
                },
            )

        assert response.status_code == 200
        assert response.json()["policy_state"] == "disabled"
        stored = json.loads(await repository.get_system_setting(RETENTION_POLICY_SETTING))
        assert stored["enabled"] is False
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_matching_fingerprint_saves_and_runs_cleanup(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        _, path = await _snapshot(repository, tmp_path, "old", episode_id="closed")
        async with _client(repository, tmp_path) as (client, _):
            preview = (
                await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            ).json()
            response = await client.put(
                SETTINGS_URL,
                json={
                    "enabled": True,
                    "retention_days": 7,
                    "preview_fingerprint": preview["fingerprint"],
                },
            )

        assert response.status_code == 200
        assert response.json()["policy_state"] == "configured"
        assert response.json()["retention_days"] == 7
        assert not path.exists()
        assert await _expirations(repository) == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_failure_saves_nothing(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        _, path = await _snapshot(repository, tmp_path, "old", episode_id="closed")
        await _store_policy(repository, days=30)
        before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        async with _client(repository, tmp_path) as (client, service):

            async def broken(**kwargs):
                raise RuntimeError("preview exploded")

            monkeypatch.setattr(service, "preview", broken)
            failed = await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            blocked = await client.put(SETTINGS_URL, json={"enabled": True, "retention_days": 7})
            disabled = await client.put(SETTINGS_URL, json={"enabled": False, "retention_days": 7})

        assert failed.status_code >= 500
        assert blocked.status_code == 428
        assert disabled.status_code == 200
        assert path.exists() and await _expirations(repository) == 0
        assert before != await repository.get_system_setting(RETENTION_POLICY_SETTING)
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_grants_no_deletion_authority(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await repository.create_episode(
            Episode(
                id="live",
                primary_area_id="driveway",
                start_time=datetime.now(tz=timezone.utc),
                state=EpisodeState.ACTIVE,
            )
        )
        evidence, _ = await _snapshot(repository, tmp_path, "loose", days=40)
        async with _client(repository, tmp_path) as (client, _):
            preview = (
                await client.get(PREVIEW_URL, params={"enabled": "true", "retention_days": 7})
            ).json()
            assert preview["newly_eligible"]["items"] + preview["already_eligible"]["items"] == 1

            # The counted item joins an open Episode before the operator confirms.
            await repository.add_evidence_to_episode(evidence.id, "live")
            response = await client.put(
                SETTINGS_URL,
                json={
                    "enabled": True,
                    "retention_days": 7,
                    "preview_fingerprint": preview["fingerprint"],
                },
            )

        assert response.status_code == 200
        kept = await repository.get_evidence(evidence.id)
        assert kept.availability == "available"
        assert kept.episode_id == "live" and Path(kept.file_path).exists()
        assert await _expirations(repository) == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_picture_sharing_evidence_bytes_is_reported_as_shared(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        evidence, path = await _snapshot(
            repository, tmp_path, "shared", episode_id="closed", content=b"z" * 40
        )
        event = await _picture(repository, tmp_path, "shared-door", episode_id="closed")
        await repository.create_ingestion_receipt(
            IngestionReceipt(
                source="test",
                artifact_id=evidence.artifact_id,
                device_id="camera",
                area_id="driveway",
                event_id=event.id,
                evidence_id=evidence.id,
            )
        )

        impact = await _impact(repository, tmp_path)

        # Each holds the same file, so neither frees bytes until both expire.
        assert (impact.items, impact.pictures) == (1, 1)
        assert impact.shared_file_items == 2
        assert impact.known_bytes == 0 and impact.picture_bytes == 0
        assert path.exists()
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_service_rejects_enabled_save_without_fingerprint(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        evidence, path = await _snapshot(repository, tmp_path, "old", episode_id="closed")
        await _store_policy(repository, days=30)
        before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        service = _service(repository, tmp_path)
        service.run_once = _fail_if_called

        with pytest.raises(RetentionPreviewRequiredError):
            await service.set_policy(enabled=True, retention_days=7)

        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == before
        assert json.loads(before)["confirmed_at"] == NOW.isoformat()
        assert await _expirations(repository) == 0
        assert path.exists()
        assert (await repository.get_evidence(evidence.id)).availability == "available"
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_service_rejects_a_fingerprint_for_another_proposal(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository, days=30)
        before = await repository.get_system_setting(RETENTION_POLICY_SETTING)
        service = _service(repository, tmp_path)
        service.run_once = _fail_if_called
        fingerprint = await service.policy_fingerprint(enabled=True, retention_days=7)

        with pytest.raises(StaleRetentionPreviewError):
            await service.set_policy(
                enabled=True, retention_days=1, expected_fingerprint=fingerprint
            )

        assert await repository.get_system_setting(RETENTION_POLICY_SETTING) == before
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_service_disable_needs_no_fingerprint(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        _, path = await _snapshot(repository, tmp_path, "old", episode_id="closed")
        await _store_policy(repository, days=30)
        service = _service(repository, tmp_path)
        service.run_once = _fail_if_called

        policy = await service.set_policy(enabled=False, retention_days=30)
        stale = await service.set_policy(
            enabled=False, retention_days=30, expected_fingerprint="not-the-fingerprint"
        )

        assert policy.state == stale.state == "disabled"
        stored = json.loads(await repository.get_system_setting(RETENTION_POLICY_SETTING))
        assert stored["enabled"] is False
        assert path.exists() and await _expirations(repository) == 0
    finally:
        await repository.close()


class _Gate:
    """Hold every ``count_retention_impact`` call until released, recording how many started."""

    def __init__(self, monkeypatch):
        self.started = 0
        self.release = asyncio.Event()
        self.started_event = asyncio.Event()
        self._real = retention_module.count_retention_impact
        monkeypatch.setattr(retention_module, "count_retention_impact", self._count)

    async def _count(self, conn, **kwargs):
        self.started += 1
        self.started_event.set()
        await self.release.wait()
        return await self._real(conn, **kwargs)

    async def wait_started(self, count):
        async def reached():
            while self.started < count:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(reached(), timeout=10)


@pytest.mark.asyncio
async def test_identical_previews_share_one_computation(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _episode(repository, "closed")
        await _snapshot(repository, tmp_path, "old", days=40, episode_id="closed")
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        tasks = [
            asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
            for _ in range(5)
        ]
        await gate.wait_started(1)
        await asyncio.sleep(0.1)  # let every request reach the shared computation
        gate.release.set()
        previews = await asyncio.gather(*tasks)

        assert len(opened) == 1
        # Each count runs twice (proposed and current cutoff), once for the whole group.
        assert gate.started == 2
        assert all(item == previews[0] for item in previews)
        assert previews[0].already_eligible.items == 1
        await _assert_closed(opened[0])

        # A finished computation is not cached: the next request counts again.
        again = await service.preview(enabled=True, retention_days=7, now=NOW)
        assert len(opened) == 2 and again == previews[0]
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_different_proposals_do_not_share_a_computation(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        tasks = [
            asyncio.create_task(service.preview(enabled=True, retention_days=days, now=NOW))
            for days in (7, 8)
        ]
        await gate.wait_started(2)
        gate.release.set()
        first, second = await asyncio.gather(*tasks)

        assert len(opened) == 2
        assert first.fingerprint != second.fingerprint
        for connection in opened:
            await _assert_closed(connection)
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_concurrency_is_limited(tmp_path, monkeypatch):
    assert retention_module.PREVIEW_MAX_CONCURRENT == 2
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        running = [
            asyncio.create_task(service.preview(enabled=True, retention_days=days, now=NOW))
            for days in (7, 8)
        ]
        await gate.wait_started(2)
        third = asyncio.create_task(service.preview(enabled=True, retention_days=9, now=NOW))
        await asyncio.sleep(0.2)
        # The third distinct preview waits for a slot: no connection, no counting.
        assert not third.done()
        assert len(opened) == 2

        gate.release.set()
        await asyncio.gather(*running)
        result = await asyncio.wait_for(third, timeout=10)

        assert result.proposed_days == 9
        assert len(opened) == 3
        for connection in opened:
            await _assert_closed(connection)
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_is_busy_when_no_slot_frees_within_the_budget(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        running = [
            asyncio.create_task(service.preview(enabled=True, retention_days=days, now=NOW))
            for days in (7, 8)
        ]
        await gate.wait_started(2)
        monkeypatch.setattr(retention_module, "PREVIEW_TIME_BUDGET_SECONDS", 0.1)

        with pytest.raises(RetentionPreviewBusyError):
            await service.preview(enabled=True, retention_days=9, now=NOW)

        # The refused preview never opened a connection and did not disturb the running ones.
        assert len(opened) == 2
        gate.release.set()
        results = await asyncio.gather(*running)
        assert [result.proposed_days for result in results] == [7, 8]
        for connection in opened:
            await _assert_closed(connection)

        # The slots are free again afterwards.
        assert (await service.preview(enabled=True, retention_days=9, now=NOW)).proposed_days == 9
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_preview_endpoint_maps_a_busy_preview_to_429(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        async with _client(repository, tmp_path) as (client, service):

            async def busy(**kwargs):
                raise RetentionPreviewBusyError

            monkeypatch.setattr(service, "preview", busy)
            response = await client.get(
                PREVIEW_URL, params={"enabled": "true", "retention_days": 7}
            )

        assert response.status_code == 429
        assert response.headers["retry-after"] == "2"
        assert response.json()["error"]["code"] == "rate_limited"
        assert (
            response.json()["error"]["message"]
            == "Another retention preview is running. Retry shortly."
        )
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_shared_preview(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        first = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        second = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        await gate.wait_started(1)
        await asyncio.sleep(0.1)

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        # The other waiter still depends on the computation, so its connection stays open.
        assert not second.done()
        await asyncio.sleep(0.05)
        assert len(opened) == 1
        await opened[0].execute("SELECT 1")

        gate.release.set()
        result = await asyncio.wait_for(second, timeout=10)

        assert result.proposed_days == 7 and result.result_state == "estimate"
        assert len(opened) == 1
        await _assert_closed(opened[0])
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_cancelling_every_waiter_stops_the_shared_preview(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        tasks = [
            asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
            for _ in range(3)
        ]
        await gate.wait_started(1)
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)

        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert len(opened) == 1
        await _assert_closed(opened[0])

        # Nothing is left in flight, slots are free, and a new request computes afresh.
        gate.release.set()
        again = await service.preview(enabled=True, retention_days=7, now=NOW)
        assert again.result_state == "estimate" and len(opened) == 2
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_request_after_last_waiter_cancels_computes_afresh(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        unwinding = asyncio.Event()
        finish = asyncio.Event()
        real = retention_module.count_retention_impact
        calls = 0

        async def slow_to_cancel(conn, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # Like a query still unwinding in the worker thread after cancellation.
                    unwinding.set()
                    await finish.wait()
                    raise
            return await real(conn, **kwargs)

        monkeypatch.setattr(retention_module, "count_retention_impact", slow_to_cancel)

        first = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        while calls == 0:
            await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.wait_for(unwinding.wait(), timeout=10)

        # The cancelled computation has not finished; an identical request must not join it.
        second = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        await asyncio.sleep(0.05)
        finish.set()
        result = await asyncio.wait_for(second, timeout=10)

        assert result.proposed_days == 7 and result.result_state == "estimate"
        with pytest.raises(asyncio.CancelledError):
            await first
        assert len(opened) == 2
        for connection in opened:
            await _assert_closed(connection)
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_failing_shared_preview_reaches_every_waiter(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        release = asyncio.Event()
        real = retention_module.count_retention_impact
        failing = True

        async def fail_once_released(conn, **kwargs):
            if failing:
                await release.wait()
                raise RuntimeError("count failed")
            return await real(conn, **kwargs)

        monkeypatch.setattr(retention_module, "count_retention_impact", fail_once_released)

        tasks = [
            asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
            for _ in range(3)
        ]
        await asyncio.sleep(0.1)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)

        assert all(isinstance(result, RuntimeError) for result in results)
        assert len(opened) == 1
        await _assert_closed(opened[0])

        # The failure is not cached: the next request computes afresh.
        failing = False
        again = await service.preview(enabled=True, retention_days=7, now=NOW)
        assert again.result_state == "estimate" and len(opened) == 2
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_save_during_a_preview_stops_later_requests_joining_it(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _store_policy(repository)
        service = _service(repository, tmp_path)
        opened = _track_connections(monkeypatch)
        gate = _Gate(monkeypatch)

        before = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        await gate.wait_started(1)
        await service.set_policy(enabled=False, retention_days=30)

        after = asyncio.create_task(service.preview(enabled=True, retention_days=7, now=NOW))
        await gate.wait_started(2)
        gate.release.set()
        old, new = await asyncio.gather(before, after)

        # The later request computed against the new stored policy, not the running preview.
        assert len(opened) == 2
        assert old.fingerprint != new.fingerprint
        assert old.current.enabled is True and new.current.enabled is False
        with pytest.raises(retention_module.StaleRetentionPreviewError):
            await service.set_policy(
                enabled=True, retention_days=7, expected_fingerprint=old.fingerprint
            )
        for connection in opened:
            await _assert_closed(connection)
    finally:
        await repository.close()
