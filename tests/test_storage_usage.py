"""Storage diagnostics are served from a cache with an explicit freshness state."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

import httpx
import pytest

from episode.api.routes import create_api
from episode.storage import usage as usage_module
from episode.storage.usage import StorageUsage


def _tree(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one.bin").write_bytes(b"x" * 100)
    (tmp_path / "two.bin").write_bytes(b"y" * 23)
    return 123


@pytest.mark.asyncio
async def test_first_snapshot_is_calculating_then_fresh(tmp_path):
    expected = _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))

    first = usage.snapshot(schedule=False)
    assert (first.state, first.data_bytes, first.measured_at) == ("calculating", None, None)

    refreshed = await usage.refresh()

    assert refreshed.state == "fresh"
    assert refreshed.data_bytes == expected
    assert isinstance(refreshed.measured_at, datetime)
    assert usage.snapshot(schedule=False) == refreshed


@pytest.mark.asyncio
async def test_snapshot_reports_filesystem_capacity(tmp_path):
    usage = StorageUsage(str(tmp_path))
    await usage.refresh()

    snapshot = usage.snapshot(schedule=False)

    assert snapshot.filesystem_total_bytes and snapshot.filesystem_total_bytes > 0
    assert snapshot.filesystem_free_bytes is not None


@pytest.mark.asyncio
async def test_diagnostics_request_does_not_walk_the_tree(tmp_path, monkeypatch):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))
    await usage.refresh()
    scans = 0
    original = usage_module._scan_tree

    def counting_scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(usage_module, "_scan_tree", counting_scan)
    app = create_api(object(), str(tmp_path), storage_usage=usage)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.get("/api/v1/diagnostics")
        second = await client.get("/api/v1/diagnostics")

    assert scans == 0
    assert first.json()["storage"]["data_bytes"] == 123
    assert first.json()["storage"]["state"] == "fresh"
    assert second.json()["storage"] == first.json()["storage"]


@pytest.mark.asyncio
async def test_request_during_first_scan_shows_calculating_and_does_not_block(
    tmp_path, monkeypatch
):
    _tree(tmp_path)
    release = asyncio.Event()
    started = asyncio.Event()
    original = usage_module._scan_tree
    loop = asyncio.get_running_loop()

    def slow_scan(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(usage_module, "_scan_tree", slow_scan)
    usage = StorageUsage(str(tmp_path))
    app = create_api(object(), str(tmp_path), storage_usage=usage)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await asyncio.wait_for(client.get("/api/v1/diagnostics"), timeout=5)
            await asyncio.wait_for(started.wait(), timeout=5)
            again = await asyncio.wait_for(client.get("/api/v1/diagnostics"), timeout=5)

        for body in (response.json()["storage"], again.json()["storage"]):
            assert body["state"] == "calculating"
            assert body["data_bytes"] is None
    finally:
        release.set()
        await usage.stop()


@pytest.mark.asyncio
async def test_adjust_updates_without_a_scan_and_stale_is_reconciled(tmp_path):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))
    await usage.refresh()

    usage.adjust(-23)
    assert usage.snapshot(schedule=False).data_bytes == 100
    assert usage.snapshot(schedule=False).state == "fresh"

    usage.adjust(-1_000_000)
    assert usage.snapshot(schedule=False).data_bytes == 0

    usage.mark_stale()
    assert usage.snapshot(schedule=False).state == "stale"
    assert usage.snapshot(schedule=False).data_bytes == 0

    reconciled = await usage.refresh()
    assert (reconciled.state, reconciled.data_bytes) == ("fresh", 123)


@pytest.mark.asyncio
async def test_a_change_during_a_scan_leaves_the_result_stale(tmp_path, monkeypatch):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))
    original = usage_module._scan_tree

    def scan_then_change(*args, **kwargs):
        result = original(*args, **kwargs)
        usage.adjust(-5)
        return result

    monkeypatch.setattr(usage_module, "_scan_tree", scan_then_change)

    snapshot = await usage.refresh()

    assert snapshot.state == "stale"
    assert snapshot.data_bytes == 123


@pytest.mark.asyncio
async def test_a_failed_scan_reports_failed_and_keeps_the_last_value(tmp_path, monkeypatch):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))
    await usage.refresh()

    def broken(*args, **kwargs):
        raise OSError("disk offline")

    monkeypatch.setattr(usage_module, "_scan_tree", broken)
    snapshot = await usage.refresh()

    assert snapshot.state == "failed"
    assert snapshot.data_bytes == 123


@pytest.mark.asyncio
async def test_the_background_loop_reconciles_periodically_and_stops_cleanly(tmp_path):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path), refresh_interval_seconds=0.05)
    await usage.start()
    try:
        for _ in range(200):
            if usage.snapshot(schedule=False).state == "fresh":
                break
            await asyncio.sleep(0.01)
        assert usage.snapshot(schedule=False).data_bytes == 123

        (tmp_path / "three.bin").write_bytes(b"z" * 7)
        for _ in range(200):
            if usage.snapshot(schedule=False).data_bytes == 130:
                break
            await asyncio.sleep(0.01)
        assert usage.snapshot(schedule=False).data_bytes == 130
    finally:
        await usage.stop()
    assert usage._task is None


@pytest.mark.asyncio
async def test_the_diagnostics_snapshot_contains_no_paths(tmp_path):
    _tree(tmp_path)
    usage = StorageUsage(str(tmp_path))
    await usage.refresh()
    app = create_api(object(), str(tmp_path), storage_usage=usage)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/api/v1/diagnostics")).json()["storage"]

    assert set(body) == {
        "state",
        "data_bytes",
        "measured_at",
        "filesystem_total_bytes",
        "filesystem_free_bytes",
    }
    assert str(tmp_path) not in json.dumps(body)
