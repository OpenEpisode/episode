"""Retention reports warnings for an unreadable policy and for long periods.

The unconfirmed 30-day default applies immediately (it is imposed by regulation), so the
operator must be told when a stored policy could not be read and fell back to it, and
when the configured period is longer than the default.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from episode.api.routes import create_api
from episode.api.thumbnails import ThumbnailCache
from episode.config import EpisodeConfig
from episode.domain.models import Area, Device, Episode, EpisodeState, Evidence
from episode.retention import (
    DEFAULT_RETENTION_DAYS,
    RETENTION_POLICY_SETTING,
    RetentionService,
)
from episode.storage.repository import Repository

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc)


def _stored(**overrides):
    value = {
        "enabled": True,
        "retention_days": 30,
        "confirmed_at": "2026-08-01T00:00:00+00:00",
    }
    return json.dumps({**value, **overrides})


async def _repository(tmp_path):
    repository = Repository(EpisodeConfig(data_dir=str(tmp_path)))
    await repository.initialize()
    await repository.upsert_area(Area(id="a", name="A"))
    await repository.upsert_device(Device(id="c", name="C", device_type="camera", area_id="a"))
    return repository


def _service(repository, tmp_path):
    return RetentionService(repository, str(tmp_path), ThumbnailCache(tmp_path / "cache"))


async def _seed(repository, tmp_path, *, age_days, state=EpisodeState.CLOSED, assigned=True):
    old = NOW - timedelta(days=age_days)
    if assigned:
        await repository.create_episode(
            Episode(
                id="e",
                primary_area_id="a",
                start_time=old,
                end_time=old + timedelta(minutes=5),
                state=state,
            )
        )
    path = tmp_path / "x.jpg"
    path.write_bytes(b"visual")
    await repository.create_evidence(
        Evidence(
            id="x",
            device_id="c",
            area_id="a",
            timestamp=old,
            evidence_type="snapshot",
            file_path=str(path),
            mime_type="image/jpeg",
            episode_id="e" if assigned else None,
        )
    )
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "age_days", "state", "assigned", "expires"),
    [
        (None, 40, EpisodeState.CLOSED, True, True),
        (None, 20, EpisodeState.CLOSED, True, False),
        (None, 40, EpisodeState.CLOSED, False, True),
        (None, 40, EpisodeState.ACTIVE, True, False),
        (_stored(), 40, EpisodeState.CLOSED, True, True),
        (_stored(retention_days=90), 40, EpisodeState.CLOSED, True, False),
        (_stored(enabled=False), 40, EpisodeState.CLOSED, True, False),
        ("{not json", 40, EpisodeState.CLOSED, True, True),
    ],
    ids=[
        "fresh-closed-40d",
        "fresh-closed-20d",
        "fresh-unassigned-40d",
        "fresh-active-40d",
        "confirmed-30d",
        "confirmed-90d",
        "disabled",
        "unreadable-uses-default",
    ],
)
async def test_option_a_scenarios(tmp_path, stored, age_days, state, assigned, expires):
    repository = await _repository(tmp_path)
    try:
        path = await _seed(repository, tmp_path, age_days=age_days, state=state, assigned=assigned)
        if stored is not None:
            await repository.set_system_setting(RETENTION_POLICY_SETTING, stored)

        expired = await _service(repository, tmp_path).run_once(now=NOW)

        assert expired == (1 if expires else 0)
        assert path.exists() is not expires
    finally:
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        "{not json",
        json.dumps({"enabled": True, "retention_days": 90}),
        _stored(retention_days=0),
        _stored(enabled="yes"),
    ],
    ids=["invalid-json", "missing-confirmed-at", "days-out-of-range", "enabled-not-boolean"],
)
async def test_an_unreadable_stored_policy_is_reported_and_falls_back(tmp_path, stored):
    repository = await _repository(tmp_path)
    try:
        await repository.set_system_setting(RETENTION_POLICY_SETTING, stored)
        retention = _service(repository, tmp_path)

        policy = await retention.get_policy()

        assert (policy.state, policy.retention_days) == ("unconfirmed", DEFAULT_RETENTION_DAYS)
        assert retention.status()["warnings"] == ["policy_unreadable"]
        assert "not json" not in json.dumps(retention.status())
    finally:
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "warnings"),
    [
        (None, []),
        (_stored(), []),
        (_stored(retention_days=DEFAULT_RETENTION_DAYS + 1), ["long_retention"]),
        (_stored(retention_days=90), ["long_retention"]),
        (_stored(retention_days=90, enabled=False), []),
    ],
    ids=["fresh", "at-default", "above-default", "ninety-days", "disabled-long"],
)
async def test_periods_above_the_default_are_flagged(tmp_path, stored, warnings):
    repository = await _repository(tmp_path)
    try:
        if stored is not None:
            await repository.set_system_setting(RETENTION_POLICY_SETTING, stored)
        retention = _service(repository, tmp_path)
        await retention.get_policy()

        assert retention.status()["warnings"] == warnings
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_a_good_policy_clears_a_previous_unreadable_warning(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await repository.set_system_setting(RETENTION_POLICY_SETTING, "{not json")
        retention = _service(repository, tmp_path)
        await retention.get_policy()
        assert retention.status()["warnings"] == ["policy_unreadable"]

        await retention.set_policy(
            enabled=True,
            retention_days=30,
            expected_fingerprint=await retention.policy_fingerprint(
                enabled=True, retention_days=30
            ),
        )

        assert retention.status()["warnings"] == []
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_settings_and_diagnostics_carry_the_warnings(tmp_path):
    repository = await _repository(tmp_path)
    try:
        await repository.set_system_setting(RETENTION_POLICY_SETTING, _stored(retention_days=90))
        retention = _service(repository, tmp_path)
        app = create_api(repository, str(tmp_path), retention=retention)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            settings = await client.get("/api/v1/settings/retention")
            diagnostics = await client.get("/api/v1/diagnostics")

        assert settings.json()["warnings"] == ["long_retention"]
        assert diagnostics.json()["retention"]["warnings"] == ["long_retention"]
    finally:
        await repository.close()
