"""Regression tests for EPI-5: plugin routing and provenance authority.

Proves that caller-supplied metadata cannot impersonate another plugin or
Device, redirect interpretation, or misattribute accepted observations, while
the original input stays preserved for audit.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from episode import plugin_api
from episode.api.projections import public_receipt, semantic_receipt_sources
from episode.domain.models import Device, IngestionReceipt
from episode.ingestion.models import MalformedIngressHandlerResultError, StoredIngressEnvelope
from episode.ingestion.router import IngressHandlerRegistration
from episode.plugins.deliveries import RawPluginDeliveryStore
from episode.plugins.external.runtime import _ExternalIngress
from episode.plugins.models import PluginContext, RawPluginDelivery
from episode.plugins.provenance import (
    RESERVED_METADATA_KEYS,
    merge_delivery_metadata,
    merge_result_metadata,
)


def _now() -> datetime:
    return datetime(2026, 12, 11, tzinfo=timezone.utc)


def _envelope(**overrides) -> StoredIngressEnvelope:
    fields = dict(
        receipt_id="r-1",
        artifact_id="a-1",
        source="plugin:plugin-a",
        transport="plugin",
        received_at=_now(),
        payload=b"payload",
        media_type="application/json",
        byte_size=7,
        sha256="x",
        device_id="cam-1",
        area_id="area-1",
        metadata={},
    )
    fields.update(overrides)
    return StoredIngressEnvelope(**fields)


def _context(router, sink) -> PluginContext:
    return PluginContext(
        plugins_dir=Path("/plugins"),
        raw_delivery_sink=sink,
        ingress_router=router,
    )


def _device_config(device_id: str) -> plugin_api.DeviceConfig:
    return plugin_api.DeviceConfig(
        id=device_id, name=device_id, device_type="camera", area_id="area-1"
    )


class _RecordingSink:
    def __init__(self) -> None:
        self.deliveries: list = []

    async def __call__(self, delivery) -> None:
        self.deliveries.append(delivery)


class _FakeIngestion:
    def __init__(self) -> None:
        self.accepted = []

    async def accept(self, delivery) -> None:
        self.accepted.append(delivery)


class _FakeRouter:
    def __init__(self) -> None:
        self.registrations: list[IngressHandlerRegistration] = []

    def register(self, registration) -> None:
        self.registrations.append(registration)

    def unregister(self, handler_id) -> None:
        self.registrations = [r for r in self.registrations if r.id != handler_id]


@pytest.mark.asyncio
async def test_delivery_metadata_cannot_override_core_identifiers():
    ingestion = _FakeIngestion()
    store = RawPluginDeliveryStore(ingestion)
    await store(
        RawPluginDelivery(
            plugin_id="real-plugin",
            device_id="cam-1",
            area_id="area-1",
            received_at=_now(),
            payload=b"x",
            metadata={"plugin_id": "victim", "device_id": "cam-victim", "note": "keep"},
        )
    )
    delivery = ingestion.accepted[0]
    assert delivery.metadata["plugin_id"] == "real-plugin"
    assert delivery.metadata["device_id"] == "cam-1"
    # The rejected caller values stay preserved verbatim for audit.
    assert delivery.metadata["vendor_conflicts"] == {
        "plugin_id": "victim",
        "device_id": "cam-victim",
    }
    assert delivery.metadata["provenance_rejected_keys"] == ["device_id", "plugin_id"]
    assert delivery.metadata["note"] == "keep"


@pytest.mark.asyncio
async def test_forged_plugin_id_cannot_redirect_interpretation(tmp_path):
    """End-to-end two-plugin forgery through the real ingress boundary.

    Plugin B submits a delivery whose metadata claims plugin A's identity. The
    delivery still crosses the raw-first boundary, but only plugin B's handler
    may claim it and the stored provenance names plugin B.
    """
    _config, repo, engine, router, ingestion = await _pipeline(tmp_path)
    await repo.upsert_device(
        Device(id="cam-2", name="Cam 2", device_type="camera", area_id="area-1")
    )
    sink = RawPluginDeliveryStore(ingestion)
    seen: list[str] = []
    try:
        ingress_a = _ExternalIngress(
            "plugin-a", "device", _context(router, sink), (_device_config("cam-1"),)
        )
        ingress_b = _ExternalIngress(
            "plugin-b", "device", _context(router, sink), (_device_config("cam-2"),)
        )

        def watch(plugin_id: str):
            async def handler(envelope):
                seen.append(plugin_id)
                return plugin_api.HandlerResult(claimed=False)

            return handler

        for ingress, plugin_id in ((ingress_a, "plugin-a"), (ingress_b, "plugin-b")):
            ingress.register(
                plugin_api.HandlerRegistration(
                    id="h", matcher=lambda delivery: True, handler=watch(plugin_id)
                )
            )

        # Plugin B forges plugin_id="plugin-a" in its delivery metadata.
        await sink(
            RawPluginDelivery(
                plugin_id="plugin-b",
                device_id="cam-2",
                area_id="area-1",
                received_at=_now(),
                payload=b"forged",
                metadata={"plugin_id": "plugin-a"},
            )
        )

        # Only the real owner of the delivery interpreted it.
        assert seen == ["plugin-b"]

        receipts = await repo.list_ingestion_receipts()
        assert len(receipts) == 1
        receipt = receipts[0]
        assert receipt.metadata["plugin_id"] == "plugin-b"
        assert receipt.device_id == "cam-2"
        assert receipt.metadata["vendor_conflicts"] == {"plugin_id": "plugin-a"}
        public = public_receipt(receipt)
        assert public.device_id == "cam-2"
        assert public.metadata["plugin_id"] == "plugin-b"
        # The forged claim never becomes an Event identity.
        events = await repo.list_events()
        assert events == []
    finally:
        await engine.stop()
        await repo.close()


@pytest.mark.asyncio
async def test_device_matcher_requires_assigned_device():
    router = _FakeRouter()
    ingress = _ExternalIngress(
        "plugin-a", "device", _context(router, _RecordingSink()), (_device_config("cam-1"),)
    )
    ingress.register(
        plugin_api.HandlerRegistration(
            id="h",
            matcher=lambda delivery: True,
            handler=None,  # type: ignore[arg-type]
        )
    )
    registration = router.registrations[0]
    forged = _envelope(device_id="cam-unassigned", metadata={"plugin_id": "plugin-a"})
    assert registration.matcher(forged) is False
    assigned = _envelope(device_id="cam-1", metadata={"plugin_id": "plugin-a"})
    assert registration.matcher(assigned) is True


def _handler_returning(result):
    async def handler(envelope):
        return result

    return handler


def _register(ingress, handler):
    ingress.register(
        plugin_api.HandlerRegistration(id="h", matcher=lambda delivery: True, handler=handler)
    )


@pytest.mark.asyncio
async def test_event_source_cannot_impersonate_another_plugin():
    router = _FakeRouter()
    ingress = _ExternalIngress(
        "plugin-a", "device", _context(router, _RecordingSink()), (_device_config("cam-1"),)
    )
    event = plugin_api.EventObservation(
        timestamp=_now(), event_type="motion", source="plugin:plugin-b"
    )
    _register(
        ingress,
        _handler_returning(plugin_api.HandlerResult(claimed=True, status="accepted", event=event)),
    )
    envelope = _envelope(metadata={"plugin_id": "plugin-a"})
    with pytest.raises(MalformedIngressHandlerResultError):
        await router.registrations[0].handler(envelope)


def _ingress(plugin_id, router, sink=None, device_id="cam-1"):
    return _ExternalIngress(
        plugin_id,
        "device",
        _context(router, sink or _RecordingSink()),
        (_device_config(device_id),),
    )


@pytest.mark.asyncio
async def test_event_source_keeps_vendor_label_and_defaults_to_plugin_identity():
    """Vendor labels are presentation only and an empty claim falls back to the
    plugin's own source identity. Both cases produce a real Event."""
    router = _FakeRouter()
    ingress = _ingress("plugin-a", router)

    async def vendor_handler(envelope):
        event = plugin_api.EventObservation(
            timestamp=_now(), event_type="motion", source="acme:tripwire"
        )
        return plugin_api.HandlerResult(claimed=True, status="accepted", event=event)

    async def default_handler(envelope):
        event = plugin_api.EventObservation(timestamp=_now(), event_type="motion")
        return plugin_api.HandlerResult(claimed=True, status="accepted", event=event)

    ingress.register(
        plugin_api.HandlerRegistration(
            id="vendor", matcher=lambda delivery: True, handler=vendor_handler
        )
    )
    ingress.register(
        plugin_api.HandlerRegistration(
            id="default", matcher=lambda delivery: True, handler=default_handler
        )
    )
    envelope = _envelope(metadata={"plugin_id": "plugin-a"})

    vendor_result = await router.registrations[0].handler(envelope)
    assert vendor_result.claimed is True
    assert vendor_result.event is not None
    # A vendor label stays as-is; it carries no authority.
    assert vendor_result.event.source == "acme:tripwire"

    default_result = await router.registrations[1].handler(envelope)
    assert default_result.event is not None
    # An unclaimed label resolves to the plugin's own source identity.
    assert default_result.event.source == "plugin:plugin-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claimed", ["plugin:plugin-b", "Plugin:plugin-b", " plugin:plugin-b", "PLUGIN:plugin-b"]
)
async def test_event_source_cannot_impersonate_another_plugin_in_any_spelling(claimed):
    """Plugin A may not wear plugin B's identity, whatever the spelling."""
    router = _FakeRouter()
    ingress = _ingress("plugin-a", router)
    event = plugin_api.EventObservation(timestamp=_now(), event_type="motion", source=claimed)
    _register(
        ingress,
        _handler_returning(plugin_api.HandlerResult(claimed=True, status="accepted", event=event)),
    )
    envelope = _envelope(metadata={"plugin_id": "plugin-a"})
    with pytest.raises(MalformedIngressHandlerResultError):
        await router.registrations[0].handler(envelope)


@pytest.mark.asyncio
async def test_event_source_allows_plugins_own_namespace_identity():
    """A plugin may state its own ``plugin:<id>`` identity."""
    router = _FakeRouter()
    ingress = _ingress("plugin-a", router)
    event = plugin_api.EventObservation(
        timestamp=_now(), event_type="motion", source="plugin:plugin-a"
    )
    _register(
        ingress,
        _handler_returning(plugin_api.HandlerResult(claimed=True, status="accepted", event=event)),
    )
    result = await router.registrations[0].handler(_envelope(metadata={"plugin_id": "plugin-a"}))
    assert result.event is not None
    assert result.event.source == "plugin:plugin-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_plugin", "claimed_plugin"),
    [("plugin-a", "plugin-b"), ("plugin-b", "plugin-a")],
)
async def test_result_metadata_reserved_key_is_rejected(handler_plugin, claimed_plugin):
    """Either plugin may not stamp another plugin's identity on a result."""
    router = _FakeRouter()
    ingress = _ingress(handler_plugin, router)
    result = plugin_api.HandlerResult(claimed=False, metadata={"external_plugin": claimed_plugin})
    _register(ingress, _handler_returning(result))
    envelope = _envelope(source=f"plugin:{handler_plugin}", metadata={"plugin_id": handler_plugin})
    with pytest.raises(MalformedIngressHandlerResultError):
        await router.registrations[0].handler(envelope)


@pytest.mark.asyncio
async def test_observation_metadata_reserved_key_is_rejected():
    router = _FakeRouter()
    ingress = _ExternalIngress(
        "plugin-a", "device", _context(router, _RecordingSink()), (_device_config("cam-1"),)
    )
    event = plugin_api.EventObservation(
        timestamp=_now(), event_type="motion", metadata={"device_id": "cam-forged"}
    )
    _register(
        ingress,
        _handler_returning(plugin_api.HandlerResult(claimed=True, status="accepted", event=event)),
    )
    envelope = _envelope(metadata={"plugin_id": "plugin-a"})
    with pytest.raises(MalformedIngressHandlerResultError):
        await router.registrations[0].handler(envelope)


def test_merge_result_metadata_keeps_external_plugin_authoritative():
    merged = merge_result_metadata("plugin-a", {"note": "ok"})
    assert merged["external_plugin"] == "plugin-a"
    with pytest.raises(Exception):
        merge_result_metadata("plugin-a", {"plugin_id": "plugin-b"})


def test_reserved_keys_include_routing_and_vendor_namespaces():
    assert {"plugin_id", "device_id", "area_id", "source", "transport", "external_plugin"} <= set(
        RESERVED_METADATA_KEYS
    )
    assert "vendor" in RESERVED_METADATA_KEYS
    assert "vendor_conflicts" in RESERVED_METADATA_KEYS


# --- AC #6: mismatched identities, duplicate delivery, preserve-before-
# --- interpret, and public provenance projection.


async def _pipeline(tmp_path):
    from episode.config import EpisodeConfig
    from episode.domain.models import Area, Device
    from episode.engine.bus import EventBus
    from episode.engine.engine import EpisodeEngine
    from episode.ingestion.router import IngressRouter
    from episode.ingestion.service import IngestionService
    from episode.storage.repository import Repository

    config = EpisodeConfig(
        data_dir=str(tmp_path),
        db_path=str(tmp_path / "episode.db"),
        episode_timeout=30,
    )
    repo = Repository(config)
    await repo.initialize()
    await repo.upsert_area(Area(id="area-1", name="Front area"))
    await repo.upsert_device(
        Device(
            id="cam-1",
            name="Cam 1",
            device_type="camera",
            area_id="area-1",
            ip_address="192.0.2.10",
        )
    )
    bus = EventBus()
    engine = EpisodeEngine(repo, bus, timeout=30)
    await engine.start()
    router = IngressRouter()
    ingestion = IngestionService(config.data_dir, repo, engine, router)
    return config, repo, engine, router, ingestion


@pytest.mark.asyncio
async def test_forged_duplicate_deliveries_stay_preserved_and_auditable(tmp_path):
    """Duplicate deliveries cross the raw-first boundary twice; neither is
    deduplicated away, and both keep core-owned identity with the forged
    caller values preserved verbatim for audit."""
    _config, repo, engine, _router, ingestion = await _pipeline(tmp_path)
    sink = RawPluginDeliveryStore(ingestion)
    try:
        for _ in range(2):
            await sink(
                RawPluginDelivery(
                    plugin_id="plugin-a",
                    device_id="cam-1",
                    area_id="area-1",
                    received_at=_now(),
                    payload=b"forged payload",
                    metadata={"plugin_id": "plugin-victim", "device_id": "cam-victim"},
                )
            )
        receipts = await repo.list_ingestion_receipts()
        assert len(receipts) == 2
        for receipt in receipts:
            assert receipt.metadata["plugin_id"] == "plugin-a"
            assert receipt.metadata["device_id"] == "cam-1"
            assert receipt.metadata["vendor_conflicts"] == {
                "plugin_id": "plugin-victim",
                "device_id": "cam-victim",
            }
            assert receipt.metadata["provenance_rejected_keys"] == [
                "device_id",
                "plugin_id",
            ]
            artifact = await repo.get_raw_artifact(receipt.artifact_id)
            assert artifact is not None
            assert Path(artifact.file_path).read_bytes() == b"forged payload"
    finally:
        await engine.stop()
        await repo.close()


@pytest.mark.asyncio
async def test_mismatched_event_device_identity_is_normalized_to_envelope():
    """A handler result claiming a different Device cannot misattribute the
    accepted observation: the envelope's Device/Area identity wins."""
    router = _FakeRouter()
    ingress = _ExternalIngress(
        "plugin-a", "device", _context(router, _RecordingSink()), (_device_config("cam-1"),)
    )
    event = plugin_api.EventObservation(
        timestamp=_now(), event_type="motion", device_id="cam-victim"
    )
    _register(
        ingress,
        _handler_returning(plugin_api.HandlerResult(claimed=True, status="accepted", event=event)),
    )
    envelope = _envelope(device_id="cam-1", area_id="area-1", metadata={"plugin_id": "plugin-a"})
    result = await router.registrations[0].handler(envelope)
    assert result.event is not None
    assert result.event.device_id == "cam-1"
    assert result.event.area_id == "area-1"


@pytest.mark.asyncio
async def test_mismatched_evidence_device_identity_is_normalized_to_envelope():
    router = _FakeRouter()
    ingress = _ExternalIngress(
        "plugin-a", "device", _context(router, _RecordingSink()), (_device_config("cam-1"),)
    )
    evidence = plugin_api.EvidenceObservation(
        timestamp=_now(),
        evidence_type="snapshot",
        mime_type="image/jpeg",
        device_id="cam-victim",
    )
    _register(
        ingress,
        _handler_returning(
            plugin_api.HandlerResult(claimed=True, status="accepted", evidence=evidence)
        ),
    )
    envelope = _envelope(device_id="cam-1", area_id="area-1", metadata={"plugin_id": "plugin-a"})
    result = await router.registrations[0].handler(envelope)
    assert result.evidence is not None
    assert result.evidence.device_id == "cam-1"
    assert result.evidence.area_id == "area-1"


def test_public_receipt_projection_exposes_core_identity_not_vendor_claims():
    receipt = IngestionReceipt(
        source="plugin:plugin-a",
        status="accepted",
        device_id="cam-1",
        area_id="area-1",
        metadata={
            "transport": "plugin",
            "plugin_id": "plugin-a",
            "device_id": "cam-1",
            "vendor_conflicts": {"plugin_id": "plugin-victim"},
            "interpretation_source": "example:udp",
        },
    )
    public = public_receipt(receipt)
    assert public.transport == "plugin"
    assert public.device_id == "cam-1"
    assert public.area_id == "area-1"
    # The forged caller claim stays auditable but never becomes the identity.
    assert public.metadata["vendor_conflicts"] == {"plugin_id": "plugin-victim"}
    assert semantic_receipt_sources([receipt]) == ["example:udp"]


def test_vendor_metadata_is_nested_under_its_plugin_namespace():
    """Caller vendor data is preserved but attributed to the real plugin, so
    one plugin cannot write into another plugin's vendor block."""
    merged = merge_delivery_metadata(
        plugin_id="plugin-b",
        device_id="cam-2",
        metadata={"vendor": {"model": "acme-x"}, "note": "keep"},
    )
    assert merged["vendor"] == {"plugin-b": {"model": "acme-x"}}
    assert merged["note"] == "keep"
    assert merged["plugin_id"] == "plugin-b"
    # area_id stays a core-owned field, never a caller-settable metadata key.
    assert "area_id" not in merged


def test_vendor_namespace_is_never_consulted_by_core_routing():
    """Core eligibility ignores the vendor block entirely.

    A vendor claim naming another plugin neither redirects dispatch nor grants
    eligibility: that comes from the registration and the assigned Device. A
    plugin may read its own ``vendor`` block; core never does.
    """
    router = _FakeRouter()
    ingress_a = _ingress("plugin-a", router, device_id="cam-1")
    ingress_b = _ingress("plugin-b", router, device_id="cam-2")
    for ingress in (ingress_a, ingress_b):
        ingress.register(
            plugin_api.HandlerRegistration(
                id="h",
                matcher=lambda delivery: True,
                handler=None,  # type: ignore[arg-type]
            )
        )
    registration_a, registration_b = router.registrations

    envelope = _envelope(
        device_id="cam-2",
        metadata={"plugin_id": "plugin-b", "vendor": {"plugin-a": {"plugin_id": "plugin-a"}}},
    )
    assert registration_a.matcher(envelope) is False
    assert registration_b.matcher(envelope) is True

    # An unassigned Device is never eligible, whatever the vendor block says.
    unassigned = _envelope(device_id="cam-unassigned", metadata={"plugin_id": "plugin-b"})
    assert registration_b.matcher(unassigned) is False


@pytest.mark.asyncio
async def test_rejected_result_leaves_the_stored_envelope_intact(tmp_path):
    """Preserve-before-interpret: a handler result rejected for impersonation
    still leaves the durable artifact and Receipt readable and untouched."""
    _config, repo, engine, router, ingestion = await _pipeline(tmp_path)
    sink = RawPluginDeliveryStore(ingestion)
    ingress = _ingress("plugin-a", router, sink)
    payload = b"unaltered payload"
    try:
        event = plugin_api.EventObservation(
            timestamp=_now(), event_type="motion", source="plugin:plugin-victim"
        )
        _register(
            ingress,
            _handler_returning(
                plugin_api.HandlerResult(claimed=True, status="accepted", event=event)
            ),
        )
        await ingress.submit(
            plugin_api.RawDelivery(device_id="cam-1", received_at=_now(), payload=payload)
        )

        receipts = await repo.list_ingestion_receipts()
        assert len(receipts) == 1
        receipt = receipts[0]
        # The rejection is an outcome, not a deletion.
        assert receipt.status.value == "rejected"
        assert receipt.metadata.get("reason") == "ingress_handler_failed"
        assert receipt.device_id == "cam-1"
        assert receipt.area_id == "area-1"
        assert receipt.metadata["plugin_id"] == "plugin-a"

        artifact = await repo.get_raw_artifact(receipt.artifact_id)
        assert artifact is not None
        assert artifact.sealed is True
        assert Path(artifact.file_path).read_bytes() == payload

        # The impersonating observation never became an Event.
        assert await repo.list_events() == []
    finally:
        await engine.stop()
        await repo.close()
