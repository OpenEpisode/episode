from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse

from episode.api.context import ApiContext
from episode.api.endpoints.evidence import evidence_router
from episode.api.routes import create_api
from episode.api.thumbnails import ThumbnailCache
from episode.config import EpisodeConfig
from episode.domain.models import Area, Device, Episode, EpisodeState, Evidence
from episode.recording.hls import HLSCaptureState, HLSRecordingBundle
from episode.retention import RetentionService
from episode.storage.repository import Repository


def _bundle(tmp_path: Path) -> HLSRecordingBundle:
    state = HLSCaptureState(
        evidence_id="evidence-hls",
        episode_id="episode-hls",
        device_id="camera-hls",
        area_id="area-hls",
        session_id="session-hls",
        started_at=datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc),
    )
    return HLSRecordingBundle.create(
        tmp_path / "episodes" / state.episode_id / "recordings" / state.evidence_id,
        state,
    )


def _write_playable_bundle(bundle: HLSRecordingBundle) -> None:
    (bundle.root / "init.mp4").write_bytes(b"initialization")
    (bundle.root / "segments" / "segment-000000.m4s").write_bytes(b"fragment-a")
    (bundle.root / "segments" / "segment-000001.m4s").write_bytes(b"fragment-b")
    bundle.playlist_path.write_text(
        "#EXTM3U\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXT-X-PROGRAM-DATE-TIME:2026-08-27T12:00:00.000Z\n"
        "#EXTINF:4.0,\nsegments/segment-000000.m4s\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-08-27T12:00:04.000Z\n"
        "#EXTINF:3.5,\nsegments/segment-000001.m4s\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("playlist_content", "expected_error"),
    [
        (b"", "playlist_header_missing"),
        (b"#EXTM3U\n#EXT-X-ENDLIST\n", "playlist_initialization_reference_missing"),
        (
            b'#EXTM3U\n#EXTINF:4.0,\nsegments/segment-000000.m4s\n#EXT-X-MAP:URI="init.mp4"\n',
            "playlist_initialization_reference_missing",
        ),
    ],
)
def test_invalid_playlist_is_incomplete_and_is_not_repaired(
    tmp_path, playlist_content, expected_error
):
    bundle = _bundle(tmp_path)
    (bundle.root / "init.mp4").write_bytes(b"initialization")
    (bundle.root / "segments" / "segment-000000.m4s").write_bytes(b"fragment")
    bundle.playlist_path.write_bytes(playlist_content)

    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))

    assert bundle.playlist_path.read_bytes() == playlist_content
    assert manifest["state"] == "incomplete"
    assert manifest["entrypoint"] is None
    assert manifest["playlist_validation"]["valid"] is False
    assert manifest["playlist_validation"]["error"] == expected_error
    assert manifest["playlist_validation"]["referenced_fragment_count"] == 0
    assert (bundle.root / "init.mp4").exists()
    assert (bundle.root / "segments" / "segment-000000.m4s").exists()


def test_valid_fmp4_playlist_is_completed_with_endlist(tmp_path):
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)

    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))

    assert manifest["state"] == "complete"
    assert manifest["entrypoint"] == "index.m3u8"
    assert manifest["playlist_validation"]["valid"] is True
    assert manifest["playlist_validation"]["referenced_fragment_count"] == 2
    assert "#EXT-X-ENDLIST" in bundle.playlist_path.read_text(encoding="utf-8")


def test_live_playback_waits_for_complete_initialization_and_media_components(tmp_path):
    bundle = _bundle(tmp_path)
    assert bundle.live_playback_ready() is False

    bundle.playlist_path.write_text("#EXTM3U\n", encoding="utf-8")
    assert bundle.live_playback_ready() is False

    (bundle.root / "init.mp4").write_bytes(b"initialization")
    bundle.playlist_path.write_text(
        '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4.0,\nsegments/segment-000000.m4s\n',
        encoding="utf-8",
    )
    assert bundle.live_playback_ready() is False

    (bundle.root / "segments" / "segment-000000.m4s").write_bytes(b"fragment")
    assert bundle.live_playback_ready() is True

    (bundle.root / "segments" / "segment-000000.m4s").write_bytes(b"")
    assert bundle.live_playback_ready() is False


def test_uncommitted_temporary_components_are_preserved_as_incomplete(tmp_path):
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    temporary_segment = bundle.root / "segments" / "segment-000002.m4s.tmp"
    temporary_segment.write_bytes(b"partial fragment")

    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))

    assert manifest["state"] == "incomplete"
    assert manifest["entrypoint"] == "index.m3u8"
    assert manifest["playlist_validation"]["valid"] is True
    assert manifest["playlist_validation"]["temporary_components_preserved"] is True
    incomplete = next(item for item in manifest["components"] if item["kind"] == "incomplete")
    assert incomplete["path"] == "incomplete/segment-000002.m4s.tmp"
    assert incomplete["byte_size"] == len(b"partial fragment")
    assert not temporary_segment.exists()


def test_preserved_partial_components_stay_incomplete_after_retry_and_reload(tmp_path):
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    temporary_segment = bundle.root / "segments" / "segment-000002.m4s.tmp"
    temporary_segment.write_bytes(b"partial fragment")

    first = bundle.prepare_finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    assert first["state"] == "incomplete"
    assert bundle.state.incomplete is True
    assert bundle.capture_state_path.exists()

    reloaded = HLSRecordingBundle.load(bundle.capture_state_path)
    second = reloaded.prepare_finalize(
        ended_at=datetime(2026, 8, 27, 12, 0, 9, tzinfo=timezone.utc)
    )

    assert second["state"] == "incomplete"
    assert second["playlist_validation"]["temporary_components_preserved"] is True
    assert second["playlist_validation"]["preserved_temporary_component_count"] == 1
    assert second["components"] == first["components"]


def test_incomplete_marker_write_failure_is_retryable(tmp_path, monkeypatch):
    bundle = _bundle(tmp_path)
    original_write = bundle.write_capture_state
    attempts = 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("capture state unavailable")
        original_write()

    monkeypatch.setattr(bundle, "write_capture_state", fail_once)
    assert json.loads(bundle.capture_state_path.read_text())["incomplete"] is False
    with pytest.raises(OSError, match="capture state unavailable"):
        bundle.mark_incomplete("partial_output")

    assert bundle.state.incomplete is True
    assert json.loads(bundle.capture_state_path.read_text())["incomplete"] is False

    bundle.mark_incomplete("partial_output")

    assert json.loads(bundle.capture_state_path.read_text())["incomplete"] is True
    assert HLSRecordingBundle.load(bundle.capture_state_path).state.incomplete is True


def test_component_manifest_inventories_immutable_hls_fragments(tmp_path):
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)

    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))

    assert manifest["format"] == "episode.recording-bundle"
    assert manifest["fragment_count"] == 2
    assert not bundle.capture_state_path.exists()
    fragments = {
        item["path"]: item for item in manifest["components"] if item["kind"] == "media_segment"
    }
    first = fragments["segments/segment-000000.m4s"]
    assert first["sequence"] == 0
    assert first["duration_seconds"] == 4.0
    assert first["started_at"] == "2026-08-27T12:00:00.000Z"
    assert first["sha256"] == hashlib.sha256(b"fragment-a").hexdigest()
    assert json.loads(bundle.component_manifest_path.read_text()) == manifest


@pytest.mark.asyncio
async def test_recording_route_serves_only_bundle_components(tmp_path):
    config = EpisodeConfig(data_dir=str(tmp_path))
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="area-hls", name="Area"))
    await repository.upsert_device(Device(id="camera-hls", name="Camera", area_id="area-hls"))
    await repository.create_episode(
        Episode(
            id="episode-hls",
            primary_area_id="area-hls",
            state=EpisodeState.CLOSED,
        )
    )
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=bundle.state.started_at,
        evidence_type="recording",
        file_path=str(bundle.playlist_path),
        mime_type="application/vnd.apple.mpegurl",
        episode_id="episode-hls",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
        },
    )
    await repository.create_evidence(evidence)
    app = create_api(repository, str(tmp_path))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            entrypoint = await client.get(
                "/api/v1/evidence/evidence-hls/file",
                follow_redirects=False,
            )
            playlist = await client.get("/api/v1/recordings/evidence-hls/index.m3u8")
            fragment = await client.get(
                "/api/v1/recordings/evidence-hls/segments/segment-000000.m4s"
            )
            capture_state = await client.get("/api/v1/recordings/evidence-hls/capture.json")
        assert entrypoint.status_code == 307
        assert entrypoint.headers["location"] == ("/api/v1/recordings/evidence-hls/index.m3u8")
        assert playlist.status_code == 200
        assert playlist.headers["cache-control"] == "no-store"
        assert fragment.content == b"fragment-a"
        assert "immutable" in fragment.headers["cache-control"]
        assert capture_state.status_code == 404
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_invalid_hls_evidence_serves_its_manifest_not_a_playlist_redirect(tmp_path):
    bundle = _bundle(tmp_path)
    (bundle.root / "segments" / "segment-000000.m4s").write_bytes(b"unreferenced fragment")
    bundle.playlist_path.write_bytes(b"")
    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=bundle.state.started_at,
        evidence_type="incomplete_recording",
        file_path=str(bundle.component_manifest_path),
        mime_type="application/json",
        original_filename="manifest.json",
        episode_id="episode-hls",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
            "playlist_validation": manifest["playlist_validation"],
        },
    )

    class EvidenceRepository:
        async def get_evidence(self, evidence_id):
            return evidence if evidence_id == evidence.id else None

    repository = EvidenceRepository()
    router = evidence_router(ApiContext(repository=repository, data_dir=str(tmp_path)))
    endpoints = {
        route.path: route.endpoint for route in router.routes if hasattr(route, "endpoint")
    }

    response = await endpoints["/api/v1/evidence/{evidence_id}/file"]("evidence-hls")
    assert isinstance(response, FileResponse)
    assert response.path == str(bundle.component_manifest_path)
    assert response.media_type == "application/json"
    with pytest.raises(HTTPException, match="Recording playlist failed validation") as error:
        await endpoints["/api/v1/recordings/{evidence_id}/{component_path:path}"](
            "evidence-hls",
            "index.m3u8",
        )
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_startup_reconciliation_keeps_hls_entrypoint_inside_bundle(tmp_path):
    config = EpisodeConfig(data_dir=str(tmp_path))
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="area-hls", name="Area"))
    await repository.upsert_device(Device(id="camera-hls", name="Camera", area_id="area-hls"))
    await repository.create_episode(
        Episode(
            id="episode-hls",
            primary_area_id="area-hls",
            state=EpisodeState.FINALIZING,
        )
    )
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=bundle.state.started_at,
        evidence_type="recording",
        file_path=str(bundle.playlist_path),
        mime_type="application/vnd.apple.mpegurl",
        episode_id="episode-hls",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
        },
    )
    await repository.create_evidence(evidence)
    await repository.close()

    restarted = Repository(config)
    await restarted.initialize()
    try:
        recovered = await restarted.get_evidence(evidence.id)
        assert recovered.file_path == str(bundle.playlist_path)
        assert bundle.playlist_path.exists()
        assert (bundle.root / "segments" / "segment-000000.m4s").exists()
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_startup_reconciliation_repairs_flattened_hls_entrypoint(tmp_path):
    config = EpisodeConfig(data_dir=str(tmp_path))
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="area-hls", name="Area"))
    await repository.upsert_device(Device(id="camera-hls", name="Camera", area_id="area-hls"))
    await repository.create_episode(
        Episode(
            id="episode-hls",
            primary_area_id="area-hls",
            state=EpisodeState.FINALIZING,
        )
    )
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=bundle.state.started_at,
        evidence_type="recording",
        file_path=str(bundle.playlist_path),
        mime_type="application/vnd.apple.mpegurl",
        episode_id="episode-hls",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
        },
    )
    await repository.create_evidence(evidence)
    flattened = bundle.root.parent / "index.m3u8"
    bundle.playlist_path.replace(flattened)
    await repository._conn.execute(
        "UPDATE evidence SET file_path = ? WHERE id = ?",
        (str(flattened), evidence.id),
    )
    await repository._provenance.update_artifact_path(evidence.artifact_id, str(flattened))
    await repository._conn.commit()
    await repository.close()

    restarted = Repository(config)
    await restarted.initialize()
    try:
        recovered = await restarted.get_evidence(evidence.id)
        assert recovered.file_path == str(bundle.playlist_path)
        assert bundle.playlist_path.exists()
        assert not flattened.exists()

        app = create_api(restarted, str(tmp_path))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            fragment = await client.get(
                "/api/v1/recordings/evidence-hls/segments/segment-000000.m4s"
            )
            component_manifest = await client.get("/api/v1/recordings/evidence-hls/manifest.json")
        assert fragment.content == b"fragment-a"
        assert component_manifest.status_code == 200
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_linking_incomplete_hls_evidence_keeps_whole_bundle_in_recordings(
    tmp_path,
):
    repository = Repository(EpisodeConfig(data_dir=str(tmp_path)))
    await repository.initialize()
    await repository.upsert_area(Area(id="area-hls", name="Area"))
    await repository.upsert_device(Device(id="camera-hls", name="Camera", area_id="area-hls"))
    await repository.create_episode(
        Episode(
            id="episode-hls",
            primary_area_id="area-hls",
            state=EpisodeState.ACTIVE,
        )
    )
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    manifest = bundle.finalize(ended_at=datetime(2026, 8, 27, 12, 0, 8, tzinfo=timezone.utc))
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=bundle.state.started_at,
        evidence_type="incomplete_recording",
        file_path=str(bundle.playlist_path),
        mime_type="application/vnd.apple.mpegurl",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
        },
    )
    try:
        await repository.create_evidence(evidence)
        await repository.add_evidence_to_episode(evidence.id, "episode-hls")
        linked = await repository.get_evidence(evidence.id)
        assert linked.file_path == str(bundle.playlist_path)
        assert bundle.component_manifest_path.exists()
        assert (bundle.root / "segments" / "segment-000000.m4s").exists()
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_retention_removes_complete_hls_bundle_and_keeps_tombstone(tmp_path):
    config = EpisodeConfig(data_dir=str(tmp_path))
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="area-hls", name="Area"))
    await repository.upsert_device(Device(id="camera-hls", name="Camera", area_id="area-hls"))
    await repository.create_episode(
        Episode(
            id="episode-hls",
            primary_area_id="area-hls",
            state=EpisodeState.CLOSED,
        )
    )
    bundle = _bundle(tmp_path)
    _write_playable_bundle(bundle)
    ended_at = datetime.now(tz=timezone.utc) - timedelta(days=40)
    manifest = bundle.finalize(ended_at=ended_at)
    evidence = Evidence(
        id="evidence-hls",
        device_id="camera-hls",
        area_id="area-hls",
        timestamp=ended_at,
        evidence_type="recording",
        file_path=str(bundle.playlist_path),
        mime_type="application/vnd.apple.mpegurl",
        episode_id="episode-hls",
        metadata={
            "format": "hls-fmp4",
            "started_at": bundle.state.started_at.isoformat(),
            "recording_session_id": "session-hls",
            "fragment_count": 2,
            "bundle_bytes": manifest["total_bytes"],
            "component_manifest_sha256": bundle.component_manifest_sha256(),
        },
    )
    await repository.create_evidence(evidence)
    retention = RetentionService(
        repository,
        str(tmp_path),
        ThumbnailCache(tmp_path / "cache"),
    )
    await retention.set_policy(
        enabled=True,
        retention_days=30,
        expected_fingerprint=await retention.policy_fingerprint(enabled=True, retention_days=30),
    )

    assert not bundle.root.exists()
    retained = await repository.get_evidence(evidence.id)
    assert retained.availability == "expired"
    assert retained.metadata["fragment_count"] == 2
    assert retained.metadata["component_manifest_sha256"]
    await repository.close()
