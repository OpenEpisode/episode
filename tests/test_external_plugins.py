from __future__ import annotations

import asyncio
import hashlib
import json
import os
import py_compile
import shutil
import socket
import sys
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_ingestion import _pipeline, _router_envelope, _wait_for

from episode import plugin_api
from episode.config import EpisodeConfig, ExternalPluginConfig
from episode.domain.models import Area, Device, ReceiptStatus
from episode.engine.bus import EventBus
from episode.engine.engine import EpisodeEngine
from episode.fencing import StaleGenerationError
from episode.ingestion.models import IngressDelivery, StoredIngressEnvelope
from episode.ingestion.router import IngressRouter
from episode.ingestion.service import IngestionService
from episode.media import MediaRegistry
from episode.plugins.deliveries import RawPluginDeliveryStore
from episode.plugins.external import discover_external_plugins, external_plugin_catalog
from episode.plugins.external.manifest import parse_manifest
from episode.plugins.external.runtime import _ExternalIngress, _ExternalMedia
from episode.plugins.manager import PluginManager
from episode.plugins.models import PluginContext, PluginState
from episode.storage.repository import Repository

EXAMPLE_PLUGIN = Path(__file__).parents[1] / "examples" / "plugins" / "udp-sensor"


def _install_example(tmp_path: Path) -> Path:
    plugins_dir = tmp_path / "plugins"
    shutil.copytree(EXAMPLE_PLUGIN, plugins_dir / "udp-sensor")
    return plugins_dir


def test_unconfigured_external_plugins_are_not_discovered_or_imported(tmp_path, monkeypatch):
    plugins_dir = _install_example(tmp_path)

    def unexpected_parse(_root):
        raise AssertionError("unconfigured manifests should not be inspected")

    monkeypatch.setattr("episode.plugins.external.discovery.parse_manifest", unexpected_parse)

    assert discover_external_plugins(plugins_dir, []) == []
    assert not any(name.startswith("_episode_external_example_udp_sensor") for name in sys.modules)


def test_missing_and_incompatible_plugins_report_safe_states(tmp_path):
    plugins_dir = _install_example(tmp_path)
    manifest_path = plugins_dir / "udp-sensor" / "episode-plugin.json"
    manifest_path.write_text(
        manifest_path.read_text().replace('"plugin_api": "1"', '"plugin_api": "99"')
    )
    configured = ExternalPluginConfig(id="example-udp-sensor", device_ids=["sensor"])

    incompatible = discover_external_plugins(plugins_dir, [configured])[0]
    missing = discover_external_plugins(
        plugins_dir,
        [ExternalPluginConfig(id="not-installed")],
    )[0]

    assert incompatible.unavailable_state == PluginState.INCOMPATIBLE
    assert "requires API 99" in incompatible.unavailable_error
    assert missing.unavailable_state == PluginState.NOT_INSTALLED
    assert "episode-plugin.json" in missing.unavailable_error
    expected_fields = (
        "id",
        "name",
        "device_type",
        "area_id",
        "ip_address",
        "username",
        "password",
        "configs.example-udp-sensor",
    )
    assert incompatible.inventory_fields == expected_fields
    assert missing.inventory_fields == (
        "id",
        "name",
        "device_type",
        "area_id",
        "ip_address",
        "username",
        "password",
        "configs.not-installed",
    )
    assert not any(name.startswith("_episode_external_example_udp_sensor") for name in sys.modules)


def test_external_catalog_reads_targeting_without_importing_code(tmp_path):
    plugins_dir = _install_example(tmp_path)
    manifest_path = plugins_dir / "udp-sensor" / "episode-plugin.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["manufacturer_scope"] = ["Acme Security"]
    manifest["device_types"] = ["sensor"]
    manifest_path.write_text(json.dumps(manifest))

    catalog = external_plugin_catalog(plugins_dir)

    assert catalog == [
        {
            "id": "example-udp-sensor",
            "name": "Example UDP Sensor",
            "type": "example-udp-sensor",
            "kind": "device",
            "capabilities": ["events"],
            "manufacturer_scope": ["Acme Security"],
            "manufacturer_scope_kind": "targeted",
            "device_types": ["sensor"],
            "configured": False,
            "available": True,
            "selection_required": True,
            "activation_required": True,
        }
    ]
    assert not any(name.startswith("_episode_external_example_udp_sensor") for name in sys.modules)


def test_external_catalog_treats_legacy_targeting_as_unspecified(tmp_path):
    plugins_dir = _install_example(tmp_path)

    catalog = external_plugin_catalog(plugins_dir)

    assert catalog[0]["manufacturer_scope_kind"] == "unspecified"
    assert catalog[0]["manufacturer_scope"] == []


def test_external_catalog_rejects_manifest_symlink_escape(tmp_path):
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "symlinked-manifest"
    plugin_root.mkdir(parents=True)
    outside_manifest = tmp_path / "episode-plugin.json"
    outside_manifest.write_text((EXAMPLE_PLUGIN / "episode-plugin.json").read_text())
    (plugin_root / "episode-plugin.json").symlink_to(outside_manifest)

    assert external_plugin_catalog(plugins_dir) == []


def test_external_manifest_rejects_empty_targeting_scope(tmp_path):
    plugins_dir = _install_example(tmp_path)
    manifest_path = plugins_dir / "udp-sensor" / "episode-plugin.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["manufacturer_scope"] = []
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match="manufacturer_scope"):
        parse_manifest(plugins_dir / "udp-sensor")


def test_external_plugin_directory_cannot_escape_plugins_root(tmp_path):
    outside = tmp_path / "outside"
    shutil.copytree(EXAMPLE_PLUGIN, outside)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "example-udp-sensor").symlink_to(outside, target_is_directory=True)

    registration = discover_external_plugins(
        plugins_dir,
        [ExternalPluginConfig(id="example-udp-sensor", device_ids=["sensor"])],
    )[0]

    assert registration.unavailable_state == PluginState.INCOMPLETE
    assert "escapes the configured plugin root" in registration.unavailable_error
    assert not any(name.startswith("_episode_external_example_udp_sensor") for name in sys.modules)


def test_external_plugin_configuration_rejects_duplicate_ids():
    with pytest.raises(ValueError, match="duplicate ids"):
        EpisodeConfig(
            plugins=[
                {"id": "example"},
                {"id": "example"},
            ]
        )


def test_external_media_registration_is_scoped_and_removed_on_close(tmp_path):
    registry = MediaRegistry()
    assigned = plugin_api.DeviceConfig(
        id="assigned-camera",
        name="Assigned camera",
        device_type="camera",
        area_id="garden",
    )
    media = _ExternalMedia(
        "camera-plugin",
        PluginContext(tmp_path, media_registry=registry),
        (assigned,),
    )
    source = plugin_api.MediaSource(
        device_id=assigned.id,
        stream_uri="rtsp://192.0.2.20/live",
    )

    media.register(source)
    assert registry.get(assigned.id).stream_uri == source.stream_uri
    with pytest.raises(ValueError, match="not assigned"):
        media.register(
            plugin_api.MediaSource(
                device_id="unassigned-camera",
                stream_uri="rtsp://192.0.2.21/live",
            )
        )

    media.close()
    assert registry.get(assigned.id) is None


def test_external_media_can_advertise_multiple_selectable_sources(tmp_path):
    registry = MediaRegistry()
    assigned = plugin_api.DeviceConfig(
        id="assigned-camera",
        name="Assigned camera",
        device_type="camera",
        area_id="garden",
    )
    media = _ExternalMedia(
        "camera-plugin",
        PluginContext(tmp_path, media_registry=registry),
        (assigned,),
    )
    media.register(
        plugin_api.MediaSource(
            device_id=assigned.id,
            stream_uri="rtsp://192.0.2.20/main",
            video_source=plugin_api.VideoSourceInfo(
                id="primary",
                name="Primary stream",
                protocol="rtsp",
                metadata_kind="configured",
                width=2560,
                height=1440,
                default=True,
            ),
        )
    )
    media.register(
        plugin_api.MediaSource(
            device_id=assigned.id,
            stream_uri="rtsp://192.0.2.20/low-bandwidth",
            video_source=plugin_api.VideoSourceInfo(
                id="low-bandwidth",
                name="Low bandwidth",
                protocol="rtsp",
            ),
        )
    )

    choices = registry.video_sources(assigned.id)
    assert [choice.name for choice in choices] == ["Primary stream", "Low bandwidth"]
    assert choices[0].id == "external:camera-plugin:primary"
    assert registry.get(assigned.id).stream_uri.endswith("/main")
    assert registry.get(
        assigned.id, source_id="external:camera-plugin:low-bandwidth"
    ).stream_uri.endswith("/low-bandwidth")

    media.close()
    assert registry.video_sources(assigned.id) == ()


def test_public_video_source_info_rejects_urls_in_public_metadata():
    with pytest.raises(ValueError, match="cannot contain.*URL"):
        plugin_api.VideoSourceInfo(id="main", name="rtsp://user:secret@camera/live")


@pytest.mark.asyncio
async def test_external_plugin_preserves_udp_delivery_then_creates_episode(tmp_path):
    plugins_dir = _install_example(tmp_path)
    config = EpisodeConfig(data_dir=str(tmp_path / "data"), episode_timeout=30)
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="garden", name="Garden"))
    sensor = Device(
        id="garden-tripwire",
        name="Garden tripwire",
        device_type="sensor",
        area_id="garden",
    )
    unrelated = Device(
        id="private-camera",
        name="Private camera",
        device_type="camera",
        area_id="garden",
        username="private-user",
        password="private-password",
    )
    await repository.upsert_device(sensor)
    await repository.upsert_device(unrelated)
    engine = EpisodeEngine(repository, EventBus(), timeout=30)
    await engine.start()
    router = IngressRouter()
    ingestion = IngestionService(config.data_dir, repository, engine, router)
    configured = ExternalPluginConfig(
        id="example-udp-sensor",
        device_ids=[sensor.id],
        settings={"host": "127.0.0.1", "port": 0},
    )
    registrations = discover_external_plugins(plugins_dir, [configured])
    context = PluginContext(
        plugins_dir=plugins_dir,
        configured_devices=(asdict(sensor), asdict(unrelated)),
        raw_delivery_sink=RawPluginDeliveryStore(ingestion),
        ingress_router=router,
    )
    manager = PluginManager(registrations, context)

    try:
        assert not any(
            name.startswith("_episode_external_example_udp_sensor") for name in sys.modules
        )
        await manager.start()
        status = manager.statuses()[0]
        assert status["state"] == PluginState.READY
        assert status["version"] == "0.1.0"
        assert status["integration"]["capabilities"] == ["events"]
        assert any(name.startswith("_episode_external_example_udp_sensor") for name in sys.modules)
        host, port = status["metrics"]["listen_address"]

        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sender.sendto(b"tripwire:active", (host, port))
        finally:
            sender.close()

        events = []
        receipts = []
        for _attempt in range(100):
            episodes = await repository.list_episodes()
            if episodes:
                events = await repository.list_events(episode_id=episodes[0].id)
                receipts = await repository.list_ingestion_receipts(episode_id=episodes[0].id)
                if events and receipts:
                    break
            await asyncio.sleep(0.01)
        assert len(episodes) == 1
        assert len(events) == 1
        assert events[0].device_id == sensor.id
        assert events[0].area_id == "garden"
        assert events[0].event_type == "tripwire"
        assert events[0].source == "example:udp"
        assert len(receipts) == 1
        assert receipts[0].status == ReceiptStatus.ACCEPTED
        artifact = await repository.get_raw_artifact(receipts[0].artifact_id)
        assert artifact is not None
        assert artifact.sealed
        assert Path(artifact.file_path).read_bytes() == b"tripwire:active"
    finally:
        await manager.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_external_ingress_plugin_can_interpret_shared_preserved_delivery(tmp_path):
    plugin_root = tmp_path / "plugins" / "shared-example"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "shared-example",
                "name": "Shared example",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "plugin.py:create_plugin",
                "capabilities": ["events"],
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        """from episode.plugin_api import (EventObservation, HandlerRegistration,
HandlerResult, PluginState, PluginStatus)

class Plugin:
    def __init__(self, context):
        assert context.devices == ()
        self.context = context
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="shared", matcher=lambda item: item.transport == "http",
            handler=self.handle))
    async def handle(self, delivery):
        return HandlerResult(claimed=True, event=EventObservation(
            timestamp=delivery.received_at, event_type="contact",
            device_id=delivery.payload.decode(), source="example:shared"))
    async def stop(self):
        self.context.ingress.unregister("shared")
    def status(self):
        return PluginStatus(state=PluginState.READY)

def create_plugin(context):
    return Plugin(context)
"""
    )
    config = EpisodeConfig(data_dir=str(tmp_path / "data"), episode_timeout=30)
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="hall", name="Hall"))
    sensor = Device(id="hall-contact", name="Hall contact", area_id="hall")
    await repository.upsert_device(sensor)
    engine = EpisodeEngine(repository, EventBus(), timeout=30)
    await engine.start()
    router = IngressRouter()
    ingestion = IngestionService(config.data_dir, repository, engine, router)
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="shared-example")],
    )
    manager = PluginManager(
        registrations,
        PluginContext(
            plugins_dir=tmp_path / "plugins",
            configured_devices=(asdict(sensor),),
            raw_delivery_sink=RawPluginDeliveryStore(ingestion),
            ingress_router=router,
        ),
    )
    raw = sensor.id.encode()
    try:
        await manager.start()
        outcome = await ingestion.accept(
            IngressDelivery(
                source="http:test",
                transport="http",
                received_at=datetime.now(tz=timezone.utc),
                payload=raw,
            )
        )
        assert outcome.canonical_event is not None
        assert outcome.canonical_event.event.device_id == sensor.id
        assert outcome.canonical_event.event.event_type == "contact"
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert artifact is not None
        assert Path(artifact.file_path).read_bytes() == raw
    finally:
        await manager.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_status", "expected_events", "expected_evidence", "malformed"),
    [
        ("accepted_without_observation", ReceiptStatus.ACCEPTED, 0, 0, False),
        ("accepted_event", ReceiptStatus.ACCEPTED, 1, 0, False),
        ("accepted_evidence", ReceiptStatus.ACCEPTED, 0, 1, False),
        ("ignored", ReceiptStatus.IGNORED, 0, 0, False),
        ("rejected", ReceiptStatus.REJECTED, 0, 0, False),
        ("unmatched", ReceiptStatus.UNMATCHED, 0, 0, False),
        ("abstention", ReceiptStatus.ACCEPTED, 0, 0, False),
        ("nonmatch", ReceiptStatus.ACCEPTED, 0, 0, False),
        ("unsupported_result", ReceiptStatus.REJECTED, 0, 0, True),
        ("unsupported_status", ReceiptStatus.REJECTED, 0, 0, True),
        ("wrong_observation", ReceiptStatus.REJECTED, 0, 0, True),
        ("internal_event_observation", ReceiptStatus.REJECTED, 0, 0, True),
        ("internal_evidence_observation", ReceiptStatus.REJECTED, 0, 0, True),
        ("both_observations", ReceiptStatus.REJECTED, 0, 0, True),
        ("unclaimed_observation", ReceiptStatus.REJECTED, 0, 0, True),
        ("ignored_with_event", ReceiptStatus.REJECTED, 0, 0, True),
        ("rejected_with_event", ReceiptStatus.REJECTED, 0, 0, True),
        ("unmatched_with_event", ReceiptStatus.REJECTED, 0, 0, True),
    ],
)
async def test_external_ingress_result_matrix_is_enforced_at_facade(
    tmp_path,
    monkeypatch,
    case,
    expected_status,
    expected_events,
    expected_evidence,
    malformed,
):
    plugin_root = tmp_path / "plugins" / "result-matrix"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "result-matrix",
                "name": "Result matrix",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        """from episode.plugin_api import (
    EventObservation, EvidenceObservation, HandlerRegistration, HandlerResult,
    PluginState, PluginStatus, ReceiptStatus,
)
from episode.ingestion.models import (
    EventObservation as InternalEventObservation,
    EvidenceObservation as InternalEvidenceObservation,
)

class Plugin:
    def __init__(self, context):
        self.context = context
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="outcomes",
            matcher=lambda delivery: delivery.payload != b"nonmatch",
            handler=self.handle,
        ))
    async def handle(self, delivery):
        case = delivery.payload.decode()
        event = EventObservation(
            timestamp=delivery.received_at,
            event_type=case,
            source="example:matrix",
            device_id="camera",
        )
        evidence = EvidenceObservation(
            timestamp=delivery.received_at,
            evidence_type="snapshot",
            mime_type="image/jpeg",
            source="example:matrix",
            device_id="camera",
        )
        if case == "unsupported_result":
            return {"claimed": True}
        if case == "accepted_without_observation":
            return HandlerResult(claimed=True)
        if case == "accepted_event":
            return HandlerResult(claimed=True, event=event)
        if case == "accepted_evidence":
            return HandlerResult(claimed=True, evidence=evidence)
        if case == "ignored":
            return HandlerResult(claimed=True, status=ReceiptStatus.IGNORED)
        if case == "rejected":
            return HandlerResult(claimed=True, status=ReceiptStatus.REJECTED)
        if case == "unmatched":
            return HandlerResult(claimed=True, status=ReceiptStatus.UNMATCHED)
        if case == "unsupported_status":
            return HandlerResult(claimed=True, status="unsupported")
        if case == "wrong_observation":
            return HandlerResult(claimed=True, event=object())
        if case == "internal_event_observation":
            return HandlerResult(claimed=True, event=InternalEventObservation(
                timestamp=delivery.received_at,
                event_type="contact",
                event_state="active",
                source="internal:observation",
                device_id="camera",
            ))
        if case == "internal_evidence_observation":
            return HandlerResult(claimed=True, evidence=InternalEvidenceObservation(
                timestamp=delivery.received_at,
                evidence_type="snapshot",
                source="internal:observation",
                mime_type="image/jpeg",
                device_id="camera",
            ))
        if case == "both_observations":
            return HandlerResult(claimed=True, event=event, evidence=evidence)
        if case == "unclaimed_observation":
            return HandlerResult(event=event)
        if case == "ignored_with_event":
            return HandlerResult(claimed=True, status=ReceiptStatus.IGNORED, event=event)
        if case == "rejected_with_event":
            return HandlerResult(claimed=True, status=ReceiptStatus.REJECTED, event=event)
        if case == "unmatched_with_event":
            return HandlerResult(claimed=True, status=ReceiptStatus.UNMATCHED, event=event)
        return HandlerResult()
    async def stop(self):
        self.context.ingress.unregister("outcomes")
    def status(self):
        return PluginStatus(state=PluginState.READY)

def create_plugin(context):
    return Plugin(context)
"""
    )

    config = EpisodeConfig(data_dir=str(tmp_path / "data"), episode_timeout=30)
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="hall", name="Hall"))
    camera = Device(id="camera", name="Camera", device_type="camera", area_id="hall")
    await repository.upsert_device(camera)
    engine = EpisodeEngine(repository, EventBus(), timeout=30)
    await engine.start()
    engine_calls = {"event": 0, "evidence": 0}
    ingest_event = engine.ingest_event
    ingest_evidence = engine.ingest_evidence

    async def count_event(*args, **kwargs):
        engine_calls["event"] += 1
        return await ingest_event(*args, **kwargs)

    async def count_evidence(*args, **kwargs):
        engine_calls["evidence"] += 1
        return await ingest_evidence(*args, **kwargs)

    monkeypatch.setattr(engine, "ingest_event", count_event)
    monkeypatch.setattr(engine, "ingest_evidence", count_evidence)

    router = IngressRouter()
    ingestion = IngestionService(config.data_dir, repository, engine, router)
    dispatch = router.dispatch

    async def verify_raw_first(envelope, **kwargs):
        stored_receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        stored_artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert stored_receipt is not None
        assert stored_receipt.status == ReceiptStatus.ACCEPTED
        assert stored_receipt.artifact_id == envelope.artifact_id
        assert stored_artifact is not None and stored_artifact.sealed
        assert stored_artifact.sha256 == hashlib.sha256(payload).hexdigest()
        assert Path(stored_artifact.file_path).read_bytes() == payload == envelope.payload
        return await dispatch(envelope, **kwargs)

    monkeypatch.setattr(router, "dispatch", verify_raw_first)
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="result-matrix")],
    )
    manager = PluginManager(
        registrations,
        PluginContext(
            plugins_dir=tmp_path / "plugins",
            configured_devices=(asdict(camera),),
            raw_delivery_sink=RawPluginDeliveryStore(ingestion),
            ingress_router=router,
        ),
    )
    payload = case.encode()
    try:
        await manager.start()
        outcome = await ingestion.accept(
            IngressDelivery(
                source="http:result-matrix",
                transport="http",
                received_at=datetime.now(tz=timezone.utc),
                payload=payload,
            )
        )

        receipt = await repository.get_ingestion_receipt(outcome.receipt.id)
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert receipt is not None
        assert artifact is not None and artifact.sealed
        assert receipt.artifact_id == artifact.id
        assert receipt.status == expected_status
        assert artifact.sha256 == hashlib.sha256(payload).hexdigest()
        assert Path(artifact.file_path).read_bytes() == payload
        assert engine_calls == {"event": expected_events, "evidence": expected_evidence}
        assert len(await repository.list_events()) == expected_events
        assert len(await repository.list_evidence()) == expected_evidence
        assert len(await repository.list_episodes()) == expected_events
        if malformed:
            assert receipt.metadata["reason"] == "ingress_handler_failed"
            diagnostic = receipt.metadata["ingress_handlers"][0]
            assert diagnostic == {
                "id": "external:result-matrix:outcomes",
                "state": "malformed",
                "error": "Malformed handler result.",
            }
            assert outcome.canonical_event is None
            assert outcome.evidence is None
        elif case == "nonmatch":
            assert receipt.metadata["ingress_handlers"] == []
        else:
            assert outcome.dispatches[0].state in {"claimed", "observed"}
    finally:
        await manager.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_external_plugin_missing_dependency_fails_without_remaining_imported(tmp_path):
    plugin_root = tmp_path / "plugins" / "missing-dependency"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "missing-dependency",
                "name": "Missing dependency",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        "import dependency_that_episode_does_not_install\n\n"
        "def create_plugin(context):\n    raise AssertionError('unreachable')\n"
    )
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="missing-dependency")],
    )

    async def raw_delivery_sink(_delivery):
        raise AssertionError("unreachable")

    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=raw_delivery_sink,
            ingress_router=IngressRouter(),
        ),
    )

    await manager.start()

    status = manager.statuses()[0]
    assert status["state"] == PluginState.FAILED
    assert status["error"] == "Plugin startup failed. See the Episode log for details."
    assert not any(name.startswith("_episode_external_missing_dependency") for name in sys.modules)


@pytest.mark.asyncio
async def test_external_plugin_startup_timeout_removes_registered_resources(tmp_path):
    plugin_root = tmp_path / "plugins" / "partial-external"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "partial-external",
                "name": "Partial external",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "device",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        """import asyncio
from episode.plugin_api import (
    HandlerRegistration, HandlerResult, MediaSource, PluginState, PluginStatus,
)

async def handle(delivery):
    return HandlerResult()

class Plugin:
    def __init__(self, context):
        self.context = context
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="events", matcher=lambda delivery: True,
            handler=handle))
        self.context.media.register(MediaSource(
            device_id=self.context.devices[0].id,
            stream_uri="rtsp://192.0.2.10/live"))
        await asyncio.Event().wait()
    async def stop(self):
        pass
    def status(self):
        return PluginStatus(state=PluginState.READY)

def create_plugin(context):
    return Plugin(context)
"""
    )
    camera = Device(id="camera", name="Camera", device_type="camera", area_id="garden")
    router = IngressRouter()
    media = MediaRegistry()
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="partial-external", device_ids=[camera.id])],
    )
    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            configured_devices=(asdict(camera),),
            raw_delivery_sink=lambda _delivery: None,
            ingress_router=router,
            media_registry=media,
        ),
        startup_timeout=0.01,
    )

    await manager.start()

    status = manager.statuses()[0]
    assert status["state"] == PluginState.FAILED
    assert status["error"] == "Plugin startup timed out after 0.01s."
    assert router.status("external:partial-external:events") is None
    assert media.get(camera.id) is None


@pytest.mark.asyncio
async def test_external_plugin_factory_failure_removes_registered_resources(tmp_path):
    plugin_root = tmp_path / "plugins" / "failed-factory"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "failed-factory",
                "name": "Failed factory",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "device",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        """from episode.plugin_api import HandlerRegistration, MediaSource

async def handle(delivery):
    raise AssertionError("unreachable")

def create_plugin(context):
    context.ingress.register(HandlerRegistration(
        id="events", matcher=lambda delivery: True, handler=handle))
    context.media.register(MediaSource(
        device_id=context.devices[0].id, stream_uri="rtsp://192.0.2.10/live"))
    raise RuntimeError("factory failed")
"""
    )
    camera = Device(id="camera", name="Camera", device_type="camera", area_id="garden")
    router = IngressRouter()
    media = MediaRegistry()
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="failed-factory", device_ids=[camera.id])],
    )

    async def raw_delivery_sink(_delivery):
        raise AssertionError("unreachable")

    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            configured_devices=(asdict(camera),),
            raw_delivery_sink=raw_delivery_sink,
            ingress_router=router,
            media_registry=media,
        ),
    )

    await manager.start()

    assert manager.statuses()[0]["state"] == PluginState.FAILED
    assert router.status("external:failed-factory:events") is None
    assert media.get(camera.id) is None


@pytest.mark.asyncio
async def test_external_plugin_system_exit_is_isolated_and_module_removed(tmp_path):
    plugin_root = tmp_path / "plugins" / "terminating-plugin"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "terminating-plugin",
                "name": "Terminating plugin",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text("raise SystemExit(12)\n")
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="terminating-plugin")],
    )

    async def raw_delivery_sink(_delivery):
        raise AssertionError("unreachable")

    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=raw_delivery_sink,
            ingress_router=IngressRouter(),
        ),
    )

    await manager.start()

    assert manager.statuses()[0]["state"] == PluginState.FAILED
    assert not any(name.startswith("_episode_external_terminating_plugin") for name in sys.modules)


# --- EPI-7: generation fencing, drain-or-cancel, and reload hygiene ---------


def test_stale_generation_media_adapter_actions_are_fenced(tmp_path):
    # EPI-7 AC #1: a stopped generation's media adapter cannot mutate core
    # state; every action raises a bounded documented error with no side effect.
    registry = MediaRegistry()
    camera = plugin_api.DeviceConfig(
        id="camera",
        name="Camera",
        device_type="camera",
        area_id="garden",
    )
    media = _ExternalMedia(
        "camera-plugin",
        PluginContext(tmp_path, media_registry=registry),
        (camera,),
        generation="gen-fenced",
    )
    media.register(plugin_api.MediaSource(device_id="camera", stream_uri="rtsp://192.0.2.30/live"))
    assert registry.get("camera") is not None

    media.close()
    media.close()  # idempotent
    assert registry.get("camera") is None

    with pytest.raises(StaleGenerationError):
        media.register(
            plugin_api.MediaSource(device_id="camera", stream_uri="rtsp://192.0.2.30/live")
        )
    with pytest.raises(StaleGenerationError):
        media.unregister("camera")


@pytest.mark.asyncio
async def test_stale_generation_ingress_adapter_actions_are_fenced(tmp_path):
    # EPI-7 AC #1: a stopped generation's ingress adapter cannot submit
    # deliveries or mutate registrations, media, or diagnostics.
    router = IngressRouter()
    adapter = _ExternalIngress(
        "fenced",
        "ingress",
        PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=lambda _delivery: None,
            ingress_router=router,
        ),
        (),
        generation="gen-fenced",
    )

    async def handle(_delivery):
        return plugin_api.HandlerResult(claimed=True)

    adapter.register(
        plugin_api.HandlerRegistration(id="h", matcher=lambda _delivery: True, handler=handle)
    )
    assert router.status("external:fenced:h") is not None

    adapter.close()
    adapter.close()  # idempotent
    assert router.status("external:fenced:h") is None

    with pytest.raises(StaleGenerationError):
        adapter.register(
            plugin_api.HandlerRegistration(id="h2", matcher=lambda _delivery: True, handler=handle)
        )
    with pytest.raises(StaleGenerationError):
        adapter.unregister("h")
    with pytest.raises(StaleGenerationError):
        await adapter.submit(
            plugin_api.RawDelivery(
                device_id="camera",
                received_at=datetime.now(tz=timezone.utc),
                payload=b"x",
            )
        )
    with pytest.raises(StaleGenerationError):
        adapter.status("h")
    report = await adapter.drain(timeout=0.05)
    assert (report.drained, report.cancelled) == (0, 0)


def test_same_id_replacement_survives_delayed_old_generation_cleanup(tmp_path):
    # EPI-7 AC #1: deterministic handler ids allow same-id replacement, but a
    # delayed cleanup from the replaced generation cannot remove the new
    # generation's registration.
    router = IngressRouter()

    def context() -> PluginContext:
        return PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=lambda _delivery: None,
            ingress_router=router,
        )

    old = _ExternalIngress("replaced", "ingress", context(), (), generation="gen-old")
    new = _ExternalIngress("replaced", "ingress", context(), (), generation="gen-new")

    async def handle(_delivery):
        return plugin_api.HandlerResult(claimed=True)

    registration = plugin_api.HandlerRegistration(
        id="h", matcher=lambda _delivery: True, handler=handle
    )
    old.register(registration)
    # Simulate a replacement that took over the deterministic handler id while
    # the old generation had not yet run its cleanup.
    router.unregister("external:replaced:h", owner="gen-old")
    new.register(registration)
    assert router.status("external:replaced:h") is not None
    # EPI-7 AC #6 (review follow-up): the replacement must not wipe the
    # retired generation's counters.
    retired = router.retired_status("external:replaced:h")
    assert retired is not None
    assert retired["generation"] == "gen-old"

    with pytest.raises(StaleGenerationError):
        old.unregister("h")
    with pytest.raises(StaleGenerationError):
        old.status("h")
    with pytest.raises(StaleGenerationError):
        old.register(registration)
    old.close()  # delayed cleanup: must not touch the new generation
    assert router.status("external:replaced:h") is not None

    new.unregister("h")
    assert router.status("external:replaced:h") is None
    retired_new = router.retired_status("external:replaced:h")
    assert retired_new is not None
    assert retired_new["generation"] == "gen-new"


def test_delayed_media_cleanup_cannot_remove_new_generation_sources(tmp_path):
    # EPI-7 AC #1: media sources are recorded under their owning generation,
    # so a delayed cleanup from a replaced generation removes nothing.
    registry = MediaRegistry()
    camera = plugin_api.DeviceConfig(
        id="camera",
        name="Camera",
        device_type="camera",
        area_id="garden",
    )

    def adapter(generation: str) -> _ExternalMedia:
        return _ExternalMedia(
            "camera-plugin",
            PluginContext(tmp_path, media_registry=registry),
            (camera,),
            generation=generation,
        )

    old = adapter("gen-old")
    new = adapter("gen-new")
    old.register(plugin_api.MediaSource(device_id="camera", stream_uri="rtsp://192.0.2.40/old"))
    new.register(plugin_api.MediaSource(device_id="camera", stream_uri="rtsp://192.0.2.40/new"))
    assert registry.get("camera") is not None
    assert registry.get("camera").stream_uri.endswith("/new")

    current = registry.get("camera")
    assert current is not None and current.stream_uri.endswith("/new")

    with pytest.raises(StaleGenerationError):
        old.unregister("camera")
    with pytest.raises(StaleGenerationError):
        old.register(
            plugin_api.MediaSource(device_id="camera", stream_uri="rtsp://192.0.2.40/late")
        )

    old.close()
    assert registry.get("camera").stream_uri.endswith("/new")
    new.close()
    assert registry.get("camera") is None


def test_failed_two_profile_media_replacement_restores_each_source(tmp_path):
    registry = MediaRegistry()
    camera = plugin_api.DeviceConfig(
        id="camera",
        name="Camera",
        device_type="camera",
        area_id="garden",
    )

    def adapter(generation: str) -> _ExternalMedia:
        return _ExternalMedia(
            "camera-plugin",
            PluginContext(tmp_path, media_registry=registry),
            (camera,),
            generation=generation,
        )

    def source(source_id: str, uri: str) -> plugin_api.MediaSource:
        return plugin_api.MediaSource(
            device_id="camera",
            stream_uri=uri,
            video_source=plugin_api.VideoSourceInfo(id=source_id, name=source_id),
        )

    old = adapter("gen-old")
    old.register(source("main", "rtsp://192.0.2.40/old-main"))
    old.register(source("sub", "rtsp://192.0.2.40/old-sub"))
    replacement = adapter("gen-new")
    replacement.begin_start()
    replacement.register(source("main", "rtsp://192.0.2.40/new-main"))
    replacement.register(source("sub", "rtsp://192.0.2.40/new-sub"))
    assert registry.get("camera", source_id="external:camera-plugin:main").stream_uri.endswith(
        "old-main"
    )
    replacement.close()

    assert registry.get("camera", source_id="external:camera-plugin:main").stream_uri.endswith(
        "old-main"
    )
    assert registry.get("camera", source_id="external:camera-plugin:sub").stream_uri.endswith(
        "old-sub"
    )
    old.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "source"),
    [
        ("plugin.py", "create_plugin = 'not-callable'\n"),
        ("__init__.py", "def __getattr__(name):\n    raise RuntimeError('factory unavailable')\n"),
    ],
)
async def test_invalid_entrypoint_symbol_purges_generation_modules(tmp_path, entrypoint, source):
    # EPI-7 AC #7: a non-callable entrypoint symbol is a factory failure; the
    # generation's module must be purged so a retry loads fresh code.
    plugin_root = tmp_path / "plugins" / "not-callable"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "not-callable",
                "name": "Not callable",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": f"{entrypoint}:create_plugin",
            }
        )
    )
    (plugin_root / entrypoint).write_text(source)
    finders = list(sys.meta_path)
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="not-callable")],
    )

    def raw_delivery_sink(_delivery):
        raise AssertionError("unreachable")

    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=raw_delivery_sink,
            ingress_router=IngressRouter(),
        ),
    )

    await manager.start()

    assert manager.statuses()[0]["state"] == PluginState.FAILED
    assert sys.meta_path == finders
    assert not any(name.startswith("_episode_external_not_callable") for name in sys.modules)


@pytest.mark.asyncio
async def test_package_submodules_are_purged_and_reload_runs_fresh_code(tmp_path):
    # EPI-7 AC #7: generation-owned helper submodules are cleaned with the
    # entrypoint module, so a reload executes fresh code instead of reusing
    # stale submodule state.
    plugin_root = tmp_path / "plugins" / "reload-pkg"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "reload-pkg",
                "name": "Reload package",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "__init__.py:create_plugin",
                "capabilities": ["events"],
            }
        )
    )
    (plugin_root / "helper.py").write_text("MARKER = 'first'\n")
    (plugin_root / "__init__.py").write_text(
        """from . import helper
from episode.plugin_api import PluginState, PluginStatus

class Plugin:
    def __init__(self, context):
        self.context = context
    async def start(self):
        pass
    async def stop(self):
        pass
    def status(self):
        metrics = {"marker": helper.MARKER, "entry": "start"}
        return PluginStatus(state=PluginState.READY, metrics=metrics)

def create_plugin(context):
    return Plugin(context)
"""
    )
    prefix = "_episode_external_reload_pkg"

    def manager_for() -> PluginManager:
        registrations = discover_external_plugins(
            tmp_path / "plugins",
            [ExternalPluginConfig(id="reload-pkg")],
        )
        return PluginManager(
            registrations,
            PluginContext(
                tmp_path / "plugins",
                raw_delivery_sink=lambda _delivery: None,
                ingress_router=IngressRouter(),
            ),
        )

    # Create real timestamp caches even when pytest disables bytecode writes.
    paths = (plugin_root / "__init__.py", plugin_root / "helper.py")
    caches = {}
    stamp = 1_700_000_000
    for path in paths:
        os.utime(path, (stamp, stamp))
        cache = Path(
            py_compile.compile(
                str(path), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
            )
        )
        caches[cache] = cache.read_bytes()
    finders = list(sys.meta_path)
    manager = manager_for()
    await manager.start()
    assert manager.statuses()[0]["metrics"]["marker"] == "first"
    loaded = [name for name in sys.modules if name.startswith(prefix)]
    # The entrypoint package plus at least one dotted helper submodule.
    assert len(loaded) > 1 and any("." in name for name in loaded)

    await manager.stop()
    assert not any(name.startswith(prefix) for name in sys.modules)

    assert sys.meta_path == finders
    entry, helper = paths
    entry.write_text(entry.read_text().replace('"start"', '"fresh"'))
    helper.write_text("MARKER = 'other'\n")
    for path in paths:
        os.utime(path, (stamp, stamp))
    replacement = manager_for()
    await replacement.start()
    assert replacement.statuses()[0]["metrics"]["marker"] == "other"
    assert replacement.statuses()[0]["metrics"]["entry"] == "fresh"
    await replacement.stop()
    assert sys.meta_path == finders
    assert all(path.read_bytes() == data for path, data in caches.items())
    assert not any(name.startswith(prefix) for name in sys.modules)


@pytest.mark.asyncio
async def test_stop_during_dispatch_cancels_in_flight_handler_without_leaks(tmp_path):
    # EPI-7 AC #3/#4: stop drains in-flight dispatches to a bounded,
    # per-plugin configured deadline, cancels the remainder, releases the
    # generation, and leaks no tasks, registrations, or modules.
    plugin_root = tmp_path / "plugins" / "stop-blocking"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "stop-blocking",
                "name": "Stop blocking",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "plugin.py:create_plugin",
                "capabilities": ["events"],
            }
        )
    )
    (plugin_root / "plugin.py").write_text(
        """import asyncio
from episode.plugin_api import (
    HandlerRegistration, HandlerResult, PluginState, PluginStatus,
)

class Plugin:
    def __init__(self, context):
        self.context = context
        self.handled = 0
        self.gate = asyncio.Event()
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="slow", matcher=lambda delivery: True, handler=self.handle))
    async def handle(self, delivery):
        self.handled += 1
        await self.gate.wait()
        return HandlerResult(claimed=True)
    async def stop(self):
        pass
    def status(self):
        return PluginStatus(state=PluginState.READY, metrics={"handled": self.handled})

def create_plugin(context):
    return Plugin(context)
"""
    )
    router = IngressRouter()
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="stop-blocking", drain_timeout=0.05)],
    )
    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            raw_delivery_sink=lambda _delivery: None,
            ingress_router=router,
        ),
    )
    await manager.start()
    baseline = asyncio.all_tasks()
    dispatch_task = asyncio.create_task(
        router.dispatch(
            StoredIngressEnvelope(
                receipt_id="receipt",
                artifact_id="artifact",
                source="test",
                transport="http",
                received_at=datetime.now(tz=timezone.utc),
                payload=b"blocked",
                media_type="application/octet-stream",
            )
        )
    )
    for _ in range(200):
        if manager.statuses()[0]["metrics"]["handled"] == 1:
            break
        await asyncio.sleep(0.005)
    else:
        raise AssertionError("handler never started")

    await manager.stop()
    results = await dispatch_task

    assert [result.state for result in results] == ["cancelled"]
    assert results[0].result is None
    assert router.status("external:stop-blocking:slow") is None
    retired = router.retired_status("external:stop-blocking:slow")
    assert retired is not None
    assert retired["cancelled"] == 1
    assert asyncio.all_tasks() == baseline
    assert not any(name.startswith("_episode_external_stop_blocking") for name in sys.modules)


def _lifecycle_manager(tmp_path, plugin_id, plugin_source, *, drain_timeout=5.0):
    """Build a manager for a one-handler device plugin whose lifecycle is scripted."""
    plugin_root = tmp_path / "plugins" / plugin_id
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": plugin_id,
                "name": plugin_id,
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "device",
                "entrypoint": "plugin.py:create_plugin",
            }
        )
    )
    (plugin_root / "plugin.py").write_text(plugin_source)
    camera = Device(id="camera", name="Camera", device_type="camera", area_id="garden")
    router = IngressRouter()
    media = MediaRegistry()
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id=plugin_id, device_ids=[camera.id], drain_timeout=drain_timeout)],
    )
    manager = PluginManager(
        registrations,
        PluginContext(
            tmp_path / "plugins",
            configured_devices=(asdict(camera),),
            raw_delivery_sink=lambda _delivery: None,
            ingress_router=router,
            media_registry=media,
        ),
    )
    return manager, router, media, camera


def _plugin_source(*, start_body="", stop_body="pass"):
    return f"""import asyncio
from episode.plugin_api import (
    HandlerRegistration, HandlerResult, MediaSource, PluginState, PluginStatus,
)

class Plugin:
    def __init__(self, context):
        self.context = context
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="events", matcher=lambda delivery: True, handler=self.handle))
        self.context.media.register(MediaSource(
            device_id=self.context.devices[0].id, stream_uri="rtsp://192.0.2.10/live"))
{start_body}
    async def handle(self, delivery):
        return HandlerResult(claimed=True)
    async def stop(self):
        {stop_body}
    def status(self):
        return PluginStatus(state=PluginState.READY)

def create_plugin(context):
    return Plugin(context)
"""


@pytest.mark.asyncio
async def test_start_failure_after_partial_acquisition_releases_the_generation(tmp_path):
    # EPI-7 AC #4/#5: a start() that fails after registering ingress and media
    # leaves no registration, media source, or module behind.
    manager, router, media, camera = _lifecycle_manager(
        tmp_path,
        "start-raises",
        _plugin_source(start_body='        raise RuntimeError("start failed")'),
    )

    await manager.start()

    status = manager.statuses()[0]
    assert status["state"] == PluginState.FAILED
    assert router.status("external:start-raises:events") is None
    assert media.get(camera.id) is None
    assert not any(name.startswith("_episode_external_start_raises") for name in sys.modules)


@pytest.mark.asyncio
async def test_stop_failure_still_releases_the_generation(tmp_path):
    # EPI-7 AC #7: a plugin whose stop() raises cannot keep the generation's
    # registrations, media, or modules alive.
    manager, router, media, camera = _lifecycle_manager(
        tmp_path,
        "stop-raises",
        _plugin_source(stop_body='raise RuntimeError("stop failed")'),
    )
    await manager.start()
    assert router.status("external:stop-raises:events") is not None
    assert media.get(camera.id) is not None

    await manager.stop()

    assert router.status("external:stop-raises:events") is None
    assert media.get(camera.id) is None
    assert not any(name.startswith("_episode_external_stop_raises") for name in sys.modules)


@pytest.mark.asyncio
async def test_cancelled_stop_still_releases_the_generation(tmp_path):
    # EPI-7 AC #5: close is cancellation-safe, so an interrupted stop finishes
    # releasing the generation before the cancellation propagates.
    manager, router, media, camera = _lifecycle_manager(
        tmp_path,
        "stop-cancelled",
        _plugin_source(stop_body="await asyncio.Event().wait()"),
    )
    await manager.start()
    stopping = asyncio.create_task(manager.stop())
    await asyncio.sleep(0.05)
    stopping.cancel()

    with pytest.raises(asyncio.CancelledError):
        await stopping

    assert router.status("external:stop-cancelled:events") is None
    assert media.get(camera.id) is None
    assert not any(name.startswith("_episode_external_stop_cancelled") for name in sys.modules)


@pytest.mark.asyncio
async def test_stop_drains_with_the_configured_timeout(tmp_path, monkeypatch):
    # EPI-7 maintainer decision: the drain bound is the plugin's configured
    # drain_timeout, not a fixed constant.
    seen: list[float] = []
    original = _ExternalIngress.drain

    async def recording_drain(self, timeout):
        seen.append(timeout)
        return await original(self, timeout)

    monkeypatch.setattr(_ExternalIngress, "drain", recording_drain)
    manager, _router, _media, _camera = _lifecycle_manager(
        tmp_path, "drain-configured", _plugin_source(), drain_timeout=7.5
    )
    await manager.start()

    await manager.stop()

    assert seen == [7.5]


def test_fenced_generation_rejects_admission_without_running_matchers(tmp_path):
    router = IngressRouter()
    media = MediaRegistry()
    sent = []
    device = plugin_api.DeviceConfig(
        id="camera", name="Camera", device_type="camera", area_id="garden"
    )
    ingress = _ExternalIngress(
        "fenced",
        "device",
        PluginContext(
            tmp_path,
            raw_delivery_sink=lambda delivery: sent.append(delivery),
            ingress_router=router,
            media_registry=media,
        ),
        (device,),
        generation="fenced-generation",
    )
    matched = []

    async def handler(_delivery):
        return plugin_api.HandlerResult(claimed=False)

    ingress.register(
        plugin_api.HandlerRegistration(
            id="events",
            matcher=lambda _delivery: matched.append(True) or True,
            handler=handler,
        )
    )
    ingress.begin_shutdown()
    with pytest.raises(StaleGenerationError):
        asyncio.run(
            ingress.submit(
                plugin_api.RawDelivery(
                    device_id="camera",
                    received_at=datetime.now(timezone.utc),
                    payload=b"late",
                )
            )
        )
    with pytest.raises(StaleGenerationError):
        ingress.register(
            plugin_api.HandlerRegistration(id="late", matcher=lambda _item: False, handler=handler)
        )
    assert asyncio.run(router.dispatch(_router_envelope())) == ()
    assert matched == []
    ingress.unregister("events")
    ingress.close()


@pytest.mark.asyncio
async def test_failed_replacement_preserves_active_package_modules(tmp_path):
    plugin_root = tmp_path / "plugins" / "overlap-package"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "overlap-package",
                "name": "Overlap package",
                "version": "1.0.0",
                "plugin_api": "1",
                "kind": "ingress",
                "entrypoint": "__init__.py:create_plugin",
            }
        )
    )
    (plugin_root / "helper.py").write_text("MARKER = 'active'\n")
    (plugin_root / "__init__.py").write_text(
        """from . import helper
from episode.plugin_api import HandlerRegistration, HandlerResult, PluginState, PluginStatus

class Plugin:
    def __init__(self, context): self.context = context
    async def start(self):
        self.context.ingress.register(
            HandlerRegistration(id='events', matcher=lambda _: True, handler=self.handle)
        )
    async def handle(self, _delivery): return HandlerResult(claimed=False)
    async def stop(self): pass
    def status(self):
        return PluginStatus(state=PluginState.READY, metrics={'marker': helper.MARKER})

def create_plugin(context): return Plugin(context)
"""
    )
    registration = discover_external_plugins(
        tmp_path / "plugins", [ExternalPluginConfig(id="overlap-package")]
    )[0]
    context = PluginContext(
        tmp_path / "plugins", ingress_router=IngressRouter(), raw_delivery_sink=lambda _: None
    )
    active = registration.factory(context)
    await active.start()
    active_modules = tuple(
        name for name in sys.modules if name.startswith("_episode_external_overlap_package")
    )
    replacement = registration.factory(context)
    with pytest.raises(ValueError):
        await replacement.start()
    assert all(name in sys.modules for name in active_modules)
    assert context.ingress_router.status("external:overlap-package:events") is not None
    await active.stop()


@pytest.mark.asyncio
async def test_manager_deadline_fences_and_cancels_before_return(tmp_path):
    manager, router, media, _camera = _lifecycle_manager(
        tmp_path,
        "deadline-fence",
        _plugin_source(stop_body="await asyncio.Event().wait()").replace(
            "return HandlerResult(claimed=True)",
            "await asyncio.Event().wait()\n        return HandlerResult(claimed=True)",
        ),
        drain_timeout=10.0,
    )
    manager._shutdown_timeout = 0.2
    await manager.start()
    dispatch = asyncio.create_task(
        router.dispatch(
            replace(
                _router_envelope(),
                transport="plugin",
                device_id="camera",
                metadata={"plugin_id": "deadline-fence"},
            )
        )
    )
    await _wait_for(
        lambda: (router.status("external:deadline-fence:events") or {}).get("queued") == 1
    )
    await manager.stop()
    assert router.status("external:deadline-fence:events") is None
    assert media.get("camera") is None
    await asyncio.sleep(0)
    assert dispatch.done()
    assert dispatch.result()[0].state == "cancelled"


@pytest.mark.asyncio
async def test_manager_cleanup_reserve_waits_for_durable_receipt(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    template = _plugin_source().replace(
        "return HandlerResult(claimed=True)",
        "self.entered.set()\n        await self.release.wait()\n"
        "        return HandlerResult(claimed=True)",
    )
    probe, _unused_router, _unused_media, _camera = _lifecycle_manager(
        tmp_path, "durable-reserve", template, drain_timeout=9
    )
    context = replace(
        probe._context,
        ingress_router=router,
        raw_delivery_sink=RawPluginDeliveryStore(ingestion),
    )
    manager = PluginManager(probe._registrations, context, shutdown_timeout=0.45)
    await manager.start()
    plugin = manager._plugins[0][1]._plugin
    plugin.entered = asyncio.Event()
    plugin.release = asyncio.Event()
    writes = []
    save = repository.update_ingestion_receipt

    async def delayed_save(*args, **kwargs):
        await asyncio.sleep(0.025)
        await save(*args, **kwargs)
        writes.append(kwargs["metadata"]["ingress_handlers"])

    repository.update_ingestion_receipt = delayed_save
    job = asyncio.create_task(
        ingestion.accept(
            IngressDelivery(
                source="plugin:durable-reserve",
                transport="plugin",
                received_at=datetime.now(timezone.utc),
                payload=b"durable outcome",
                device_id="camera",
                metadata={"plugin_id": "durable-reserve"},
            )
        )
    )
    try:
        await asyncio.wait_for(plugin.entered.wait(), 1)
        await manager.stop()
        assert writes == [
            [
                {
                    "id": "external:durable-reserve:events",
                    "state": "cancelled",
                    "error": "Handler dispatch was cancelled.",
                }
            ]
        ]
        assert job.done()
    finally:
        plugin.release.set()
        await manager.stop()
        await engine.stop()
        await repository.close()
