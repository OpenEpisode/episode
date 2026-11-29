"""Retention works through bounded, resumable batches and reports per-item outcomes.

Candidate selection is paged, so a large archive never becomes one in-memory list.
Cancellation, restart, a closing race, missing files, and repeated sweeps leave every
item either fully available or fully expired, and progress never exposes a path.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from episode.api.routes import create_api
from episode.api.thumbnails import ThumbnailCache
from episode.config import EpisodeConfig
from episode.domain.models import Area, Device, Episode, EpisodeState, Evidence
from episode.retention import RetentionService
from episode.storage.repository import Repository
from episode.storage.usage import StorageUsage

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=31)
BATCH = 25
ITEMS = 110


async def _repository(tmp_path):
    repository = Repository(EpisodeConfig(data_dir=str(tmp_path)))
    await repository.initialize()
    await repository.upsert_area(Area(id="driveway", name="Driveway"))
    await repository.upsert_device(
        Device(id="camera", name="Camera", device_type="camera", area_id="driveway")
    )
    return repository


def _service(repository, tmp_path, **kwargs):
    kwargs.setdefault("batch_size", BATCH)
    return RetentionService(
        repository, str(tmp_path), ThumbnailCache(tmp_path / "cache" / "thumbnails"), **kwargs
    )


async def _closed_episode(repository, episode_id="episode-1", state=EpisodeState.CLOSED):
    return await repository.create_episode(
        Episode(
            id=episode_id,
            primary_area_id="driveway",
            start_time=OLD,
            end_time=OLD + timedelta(minutes=5),
            state=state,
        )
    )


async def _seed(repository, tmp_path, count, *, episode_id="episode-1"):
    paths = []
    for index in range(count):
        path = tmp_path / f"item-{index:04d}.jpg"
        path.write_bytes(b"visual")
        await repository.create_evidence(
            Evidence(
                id=f"item-{index:04d}",
                device_id="camera",
                area_id="driveway",
                # Identical timestamps force the (timestamp, id) keyset to break ties.
                timestamp=OLD,
                evidence_type="snapshot",
                file_path=str(path),
                mime_type="image/jpeg",
                episode_id=episode_id,
            )
        )
        paths.append(path)
    return paths


async def _expired_count(repository):
    rows = await repository._conn.execute_fetchall("SELECT COUNT(*) AS n FROM evidence_expirations")
    return rows[0]["n"]


@pytest.mark.asyncio
async def test_candidate_selection_is_bounded_by_batch_size(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        paths = await _seed(repository, tmp_path, ITEMS)
        page_sizes: list[int] = []
        original = repository.list_visual_evidence_before

        async def spy(cutoff, **kwargs):
            page = await original(cutoff, **kwargs)
            page_sizes.append(len(page))
            return page

        monkeypatch.setattr(repository, "list_visual_evidence_before", spy)
        retention = _service(repository, tmp_path)

        assert await retention.run_once(now=NOW) == ITEMS

        assert max(page_sizes) <= BATCH
        assert len(page_sizes) > 1
        assert not any(path.exists() for path in paths)
        run = retention.status()["last_run"]
        assert (run["state"], run["examined"], run["expired"], run["failed"]) == (
            "completed",
            ITEMS,
            ITEMS,
            0,
        )
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_cancelled_sweep_releases_lock_and_next_run_completes(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        await _seed(repository, tmp_path, ITEMS)
        retention = _service(repository, tmp_path)
        original = retention._expire_evidence
        reached = asyncio.Event()
        calls = 0

        async def stall_after_forty(evidence, expired_at):
            nonlocal calls
            calls += 1
            if calls == 41:
                reached.set()
                await asyncio.sleep(3600)
            return await original(evidence, expired_at)

        retention._expire_evidence = stall_after_forty
        task = asyncio.create_task(retention.run_once(now=NOW))
        await asyncio.wait_for(reached.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not retention._cleanup_lock.locked()
        assert await _expired_count(repository) == 40
        assert retention.status()["last_run"]["state"] == "cancelled"
        assert retention.status()["expired_count"] == 40

        retention._expire_evidence = original
        assert await retention.run_once(now=NOW) == ITEMS - 40
        assert await _expired_count(repository) == ITEMS
        assert retention.status()["expired_count"] == ITEMS
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_new_service_instance_resumes_after_restart(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        await _seed(repository, tmp_path, ITEMS)
        first = _service(repository, tmp_path)
        original = first._expire_evidence
        reached = asyncio.Event()
        calls = 0

        async def stop_after_thirty(evidence, expired_at):
            nonlocal calls
            calls += 1
            if calls == 31:
                reached.set()
                await asyncio.sleep(3600)
            return await original(evidence, expired_at)

        first._expire_evidence = stop_after_thirty
        task = asyncio.create_task(first.run_once(now=NOW))
        await asyncio.wait_for(reached.wait(), timeout=10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        restarted = _service(repository, tmp_path)
        assert await restarted.run_once(now=NOW) == ITEMS - 30
        assert await _expired_count(repository) == ITEMS
        assert await restarted.run_once(now=NOW) == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_missing_file_counts_as_expired_not_failed(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        paths = await _seed(repository, tmp_path, 3)
        paths[1].unlink()
        retention = _service(repository, tmp_path)

        assert await retention.run_once(now=NOW) == 3

        run = retention.status()["last_run"]
        assert (run["expired"], run["failed"]) == (3, 0)
        assert retention.status()["last_error"] is None
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_repeated_cleanup_is_a_noop(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        await _seed(repository, tmp_path, 5)
        retention = _service(repository, tmp_path)

        assert await retention.run_once(now=NOW) == 5
        assert await retention.run_once(now=NOW) == 0

        run = retention.status()["last_run"]
        assert (run["state"], run["examined"], run["expired"]) == ("completed", 0, 0)
        assert retention.status()["expired_count"] == 5
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_an_item_finalizing_between_batch_read_and_delete_is_skipped(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository, "closing-soon")
        paths = await _seed(repository, tmp_path, 3, episode_id="closing-soon")
        original = repository.list_visual_evidence_before

        async def reopen_after_listing(cutoff, **kwargs):
            page = await original(cutoff, **kwargs)
            await repository._conn.execute(
                "UPDATE episodes SET state = ? WHERE id = ?",
                (EpisodeState.FINALIZING.value, "closing-soon"),
            )
            await repository._conn.commit()
            return page

        monkeypatch.setattr(repository, "list_visual_evidence_before", reopen_after_listing)
        retention = _service(repository, tmp_path)

        assert await retention.run_once(now=NOW) == 0

        run = retention.status()["last_run"]
        assert (run["expired"], run["skipped"], run["failed"]) == (0, 3, 0)
        assert all(path.exists() for path in paths)
        assert retention.status()["failure_count"] == 0
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_failing_item_is_retryable_and_does_not_block_the_batch(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        paths = await _seed(repository, tmp_path, 6)
        bad = str(paths[2])
        original = RetentionService._remove_paths

        async def flaky(paths_to_remove):
            if bad in paths_to_remove:
                raise PermissionError("read-only filesystem")
            await original(paths_to_remove)

        monkeypatch.setattr(RetentionService, "_remove_paths", staticmethod(flaky))
        retention = _service(repository, tmp_path, batch_size=2)

        assert await retention.run_once(now=NOW) == 5

        run = retention.status()["last_run"]
        assert (run["examined"], run["expired"], run["failed"]) == (6, 5, 1)
        assert retention.status()["state"] == "degraded"
        assert paths[2].exists()
        assert (await repository.get_evidence("item-0002")).availability == "available"

        monkeypatch.setattr(RetentionService, "_remove_paths", staticmethod(original))
        assert await retention.run_once(now=NOW) == 1
        assert not paths[2].exists()
        assert retention.status()["last_error"] is None
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_file_an_active_recording_is_writing_is_skipped_and_retried(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        paths = await _seed(repository, tmp_path, 2)
        active = {str(paths[0])}
        retention = _service(repository, tmp_path, active_paths=lambda: active)

        assert await retention.run_once(now=NOW) == 1
        assert retention.status()["last_run"]["skipped"] == 1
        assert paths[0].exists()

        active.clear()
        assert await retention.run_once(now=NOW) == 1
        assert not paths[0].exists()
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_progress_status_contains_no_paths(tmp_path, monkeypatch):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        paths = await _seed(repository, tmp_path, 4)
        original = RetentionService._remove_paths

        async def flaky(paths_to_remove):
            if str(paths[0]) in paths_to_remove:
                raise PermissionError(f"cannot remove {paths[0]}")
            await original(paths_to_remove)

        monkeypatch.setattr(RetentionService, "_remove_paths", staticmethod(flaky))
        retention = _service(repository, tmp_path)
        await retention.run_once(now=NOW)

        rendered = json.dumps(retention.status(), default=str)
        assert str(tmp_path) not in rendered
        assert "item-0000.jpg" not in rendered
        assert retention.status()["last_run"]["failed"] == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_expiring_files_adjusts_the_storage_cache_without_a_scan(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        await _seed(repository, tmp_path, 3)
        usage = StorageUsage(str(tmp_path))
        before = (await usage.refresh()).data_bytes
        retention = _service(repository, tmp_path, storage_usage=usage)

        assert await retention.run_once(now=NOW) == 3

        after = usage.snapshot(schedule=False)
        assert before - after.data_bytes == 3 * len(b"visual")
        assert after.state == "fresh"
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_expiring_a_directory_marks_the_storage_cache_stale(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "part.bin").write_bytes(b"fragment")
        await repository.create_evidence(
            Evidence(
                id="bundle-evidence",
                device_id="camera",
                area_id="driveway",
                timestamp=OLD,
                evidence_type="snapshot",
                file_path=str(bundle),
                mime_type="image/jpeg",
                episode_id="episode-1",
            )
        )
        usage = StorageUsage(str(tmp_path))
        await usage.refresh()
        retention = _service(repository, tmp_path, storage_usage=usage)

        assert await retention.run_once(now=NOW) == 1

        assert not bundle.exists()
        assert usage.snapshot(schedule=False).state == "stale"
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_diagnostics_report_the_last_sweep_without_paths(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await _closed_episode(repository)
        await _seed(repository, tmp_path, 3)
        usage = StorageUsage(str(tmp_path))
        await usage.refresh()
        retention = _service(repository, tmp_path, storage_usage=usage)
        await retention.run_once(now=NOW)
        app = create_api(repository, str(tmp_path), retention=retention, storage_usage=usage)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/diagnostics")

        last_run = response.json()["retention"]["last_run"]
        assert (last_run["state"], last_run["examined"], last_run["expired"]) == (
            "completed",
            3,
            3,
        )
        assert str(tmp_path) not in response.text
    finally:
        await repository.close()
