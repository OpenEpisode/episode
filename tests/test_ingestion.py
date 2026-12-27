from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from episode.config import EpisodeConfig
from episode.connectors.http_ingress import HTTPIngressConnector
from episode.domain.models import Area, Device, ReceiptStatus
from episode.engine.bus import EventBus
from episode.engine.engine import EpisodeEngine
from episode.fencing import StaleGenerationError
from episode.ingestion.models import (
    EventObservation,
    EvidenceObservation,
    FileIngressDelivery,
    IngressDelivery,
    IngressHandlerResult,
    StoredIngressEnvelope,
)
from episode.ingestion.router import IngressHandlerRegistration, IngressRouter
from episode.ingestion.service import IngestionService
from episode.plugins.hikvision.alarm_server.plugin import HikvisionAlarmPlugin
from episode.plugins.models import PluginContext
from episode.storage.repository import Repository


async def _pipeline(tmp_path):
    config = EpisodeConfig(data_dir=str(tmp_path / "data"), episode_timeout=30)
    repository = Repository(config)
    await repository.initialize()
    await repository.upsert_area(Area(id="gate", name="Front gate"))
    await repository.upsert_device(
        Device(
            id="gate-camera",
            name="Gate camera",
            device_type="camera",
            area_id="gate",
            ip_address="192.0.2.10",
        )
    )
    bus = EventBus()
    engine = EpisodeEngine(repository, bus, timeout=30)
    await engine.start()
    router = IngressRouter()
    ingestion = IngestionService(config.data_dir, repository, engine, router)
    return config, repository, engine, router, ingestion


@pytest.mark.asyncio
async def test_delivery_is_durable_before_handler_runs(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    observed: list[str] = []

    async def verify_durable(envelope: StoredIngressEnvelope) -> IngressHandlerResult:
        receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert receipt is not None
        assert artifact is not None
        assert artifact.sealed
        assert Path(artifact.file_path).read_bytes() == b"unaltered payload"
        observed.append(receipt.id)
        return IngressHandlerResult(claimed=True)

    router.register(
        IngressHandlerRegistration(
            id="durability-check",
            matcher=lambda _envelope: True,
            handler=verify_durable,
        )
    )
    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:raw",
                transport="test",
                received_at=datetime.now(tz=timezone.utc),
                payload=b"unaltered payload",
            )
        )
        assert observed == [outcome.receipt.id]
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_cancelled_accept_persists_one_handler_outcome(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    entered = asyncio.Event()
    receipt_id = None

    async def blocked(envelope):
        nonlocal receipt_id
        receipt_id = envelope.receipt_id
        entered.set()
        await asyncio.Event().wait()

    router.register(IngressHandlerRegistration("blocked", blocked, lambda _item: True))
    job = asyncio.create_task(
        ingestion.accept(
            IngressDelivery(
                source="test:cancel",
                transport="test",
                received_at=datetime.now(tz=timezone.utc),
                payload=b"preserve cancellation",
            )
        )
    )
    try:
        await entered.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        receipt = await repository.get_ingestion_receipt(receipt_id)
        assert receipt is not None
        assert receipt.status == ReceiptStatus.REJECTED
        assert receipt.metadata["reason"] == "ingress_handler_cancelled"
        assert receipt.metadata["ingress_handlers"] == [
            {
                "id": "blocked",
                "state": "cancelled",
                "error": "Handler dispatch was cancelled.",
            }
        ]
        artifact = await repository.get_raw_artifact(receipt.artifact_id)
        assert (
            artifact is not None
            and Path(artifact.file_path).read_bytes() == b"preserve cancellation"
        )
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_repeated_cancel_preserves_finished_and_cancelled_handlers(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    entered = asyncio.Event()
    receipt_id = None

    async def fast(_envelope):
        return IngressHandlerResult(claimed=False)

    async def blocked(envelope):
        nonlocal receipt_id
        receipt_id = envelope.receipt_id
        entered.set()
        await asyncio.Event().wait()

    router.register(IngressHandlerRegistration("fast", fast, lambda _item: True))
    router.register(IngressHandlerRegistration("blocked", blocked, lambda _item: True))
    job = asyncio.create_task(
        ingestion.accept(
            IngressDelivery(
                source="test:repeat-cancel",
                transport="test",
                received_at=datetime.now(tz=timezone.utc),
                payload=b"preserve sibling outcome",
            )
        )
    )
    try:
        await entered.wait()
        job.cancel()
        await asyncio.sleep(0)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        receipt = await repository.get_ingestion_receipt(receipt_id)
        assert receipt is not None
        assert receipt.metadata["ingress_handlers"] == [
            {"id": "fast", "state": "observed"},
            {
                "id": "blocked",
                "state": "cancelled",
                "error": "Handler dispatch was cancelled.",
            },
        ]
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_draft_device_preserves_delivery_without_creating_event(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    device = await repository.get_device("gate-camera")
    device.setup_state = "needs_setup"
    await repository.upsert_device(device)
    observed_at = datetime.now(tz=timezone.utc)

    async def interpret(_envelope):
        return IngressHandlerResult(
            claimed=True,
            event=EventObservation(
                timestamp=observed_at,
                event_type="motion_detection",
                event_state="active",
                source="test:camera",
                device_id="gate-camera",
                area_id="gate",
            ),
        )

    router.register(IngressHandlerRegistration("test-camera", interpret, lambda _item: True))
    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:camera",
                transport="test",
                received_at=observed_at,
                payload=b"exact draft delivery",
            )
        )
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert Path(artifact.file_path).read_bytes() == b"exact draft delivery"
        assert outcome.receipt.status == ReceiptStatus.UNMATCHED
        assert outcome.receipt.metadata["reason"] == "device_needs_setup"
        assert outcome.canonical_event is None
        assert await repository.list_events() == []
        assert await repository.list_episodes() == []
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_draft_device_preserves_uploaded_file_without_creating_evidence(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    device = await repository.get_device("gate-camera")
    device.setup_state = "needs_setup"
    await repository.upsert_device(device)
    observed_at = datetime.now(tz=timezone.utc)
    upload = tmp_path / "camera-upload.jpg"
    upload.write_bytes(b"exact JPEG delivery")

    async def interpret(_envelope):
        return IngressHandlerResult(
            claimed=True,
            evidence=EvidenceObservation(
                timestamp=observed_at,
                evidence_type="snapshot",
                source="test:ftp",
                mime_type="image/jpeg",
                device_id="gate-camera",
                area_id="gate",
            ),
        )

    router.register(IngressHandlerRegistration("test-ftp", interpret, lambda _item: True))
    try:
        outcome = await ingestion.accept_file(
            FileIngressDelivery(
                source="test:ftp",
                transport="ftp",
                received_at=observed_at,
                file_path=upload,
                media_type="image/jpeg",
            )
        )
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert Path(artifact.file_path).read_bytes() == b"exact JPEG delivery"
        assert outcome.receipt.status == ReceiptStatus.UNMATCHED
        assert outcome.receipt.metadata["reason"] == "device_needs_setup"
        assert outcome.evidence is None
        assert await repository.list_evidence() == []
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_status", "expected_reason", "expected_engine_calls"),
    [
        ("accepted_without_observation", ReceiptStatus.ACCEPTED, None, (0, 0)),
        ("accepted_event", ReceiptStatus.ACCEPTED, None, (1, 0)),
        ("accepted_evidence", ReceiptStatus.ACCEPTED, None, (0, 1)),
        ("ignored", ReceiptStatus.IGNORED, None, (0, 0)),
        ("rejected", ReceiptStatus.REJECTED, None, (0, 0)),
        ("unmatched", ReceiptStatus.UNMATCHED, None, (0, 0)),
        ("nonmatch", ReceiptStatus.ACCEPTED, None, (0, 0)),
        ("abstention", ReceiptStatus.ACCEPTED, None, (0, 0)),
        ("unresolved_event", ReceiptStatus.UNMATCHED, "device_not_resolved", (0, 0)),
        ("needs_setup_event", ReceiptStatus.UNMATCHED, "device_needs_setup", (0, 0)),
    ],
)
async def test_handler_result_matrix_preserves_receipt_and_artifact(
    tmp_path,
    monkeypatch,
    case,
    expected_status,
    expected_reason,
    expected_engine_calls,
):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    timestamp = datetime.now(tz=timezone.utc)
    payload = f"exact raw bytes for {case}".encode()
    digest = hashlib.sha256(payload).hexdigest()
    calls = {"event": 0, "evidence": 0}
    observed_during_handler = []
    if case == "needs_setup_event":
        device = await repository.get_device("gate-camera")
        device.setup_state = "needs_setup"
        await repository.upsert_device(device)

    ingest_event = engine.ingest_event
    ingest_evidence = engine.ingest_evidence

    async def count_event(*args, **kwargs):
        calls["event"] += 1
        return await ingest_event(*args, **kwargs)

    async def count_evidence(*args, **kwargs):
        calls["evidence"] += 1
        return await ingest_evidence(*args, **kwargs)

    monkeypatch.setattr(engine, "ingest_event", count_event)
    monkeypatch.setattr(engine, "ingest_evidence", count_evidence)

    async def interpret(envelope):
        stored_receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        stored_artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert stored_receipt is not None
        assert stored_receipt.artifact_id == envelope.artifact_id
        assert stored_receipt.status == ReceiptStatus.ACCEPTED
        assert stored_artifact is not None and stored_artifact.sealed
        assert stored_artifact.byte_size == len(payload)
        assert stored_artifact.sha256 == digest == envelope.sha256
        assert Path(stored_artifact.file_path).read_bytes() == payload == envelope.payload
        observed_during_handler.append(stored_receipt.id)

        if case in {"accepted_event", "unresolved_event", "needs_setup_event"}:
            return IngressHandlerResult(
                claimed=True,
                event=EventObservation(
                    timestamp=timestamp,
                    event_type="motion_detection",
                    event_state="active",
                    source="test:result-matrix",
                    device_id="missing-device" if case == "unresolved_event" else "gate-camera",
                ),
            )
        if case == "accepted_evidence":
            return IngressHandlerResult(
                claimed=True,
                evidence=EvidenceObservation(
                    timestamp=timestamp,
                    evidence_type="snapshot",
                    source="test:result-matrix",
                    mime_type="image/jpeg",
                    device_id="gate-camera",
                ),
            )
        if case == "ignored":
            return IngressHandlerResult(claimed=True, status=ReceiptStatus.IGNORED)
        if case == "rejected":
            return IngressHandlerResult(claimed=True, status=ReceiptStatus.REJECTED)
        if case == "unmatched":
            return IngressHandlerResult(claimed=True, status=ReceiptStatus.UNMATCHED)
        if case == "abstention":
            return IngressHandlerResult()
        return IngressHandlerResult(claimed=True)

    dispatch = router.dispatch

    async def verify_durable_before_dispatch(envelope, **kwargs):
        stored_receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        stored_artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert stored_receipt is not None
        assert stored_receipt.artifact_id == envelope.artifact_id
        assert stored_receipt.status == ReceiptStatus.ACCEPTED
        assert stored_artifact is not None and stored_artifact.sealed
        assert stored_artifact.sha256 == digest
        assert Path(stored_artifact.file_path).read_bytes() == payload
        return await dispatch(envelope, **kwargs)

    monkeypatch.setattr(router, "dispatch", verify_durable_before_dispatch)
    router.register(
        IngressHandlerRegistration(
            id="result-matrix",
            handler=interpret,
            matcher=lambda _envelope: case != "nonmatch",
        )
    )
    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:result-matrix",
                transport="test",
                received_at=timestamp,
                payload=payload,
            )
        )

        receipt = await repository.get_ingestion_receipt(outcome.receipt.id)
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert receipt is not None
        assert artifact is not None and artifact.sealed
        assert receipt.artifact_id == artifact.id
        assert receipt.status == expected_status
        assert artifact.sha256 == digest
        assert Path(artifact.file_path).read_bytes() == payload
        assert calls == {"event": expected_engine_calls[0], "evidence": expected_engine_calls[1]}
        assert observed_during_handler == ([] if case == "nonmatch" else [receipt.id])
        if expected_reason:
            assert receipt.metadata["reason"] == expected_reason
        else:
            assert receipt.metadata.get("reason") is None

        events = await repository.list_events()
        evidence = await repository.list_evidence()
        episodes = await repository.list_episodes()
        assert len(events) == expected_engine_calls[0]
        assert len(evidence) == expected_engine_calls[1]
        assert len(episodes) == expected_engine_calls[0]
        if events:
            assert receipt.event_id == events[0].id
        if evidence:
            assert receipt.evidence_id == evidence[0].id
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "unsupported_result",
        "unsupported_status",
        "wrong_event_type",
        "wrong_evidence_type",
        "both_observations",
        "unclaimed_event",
        "unclaimed_evidence",
        "ignored_event",
        "ignored_evidence",
        "rejected_event",
        "rejected_evidence",
        "unmatched_event",
        "unmatched_evidence",
    ],
)
async def test_malformed_handler_result_matrix_is_blocked_after_raw_preservation(
    tmp_path, monkeypatch, case
):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    timestamp = datetime.now(tz=timezone.utc)
    payload = f"malformed raw bytes for {case}".encode()
    digest = hashlib.sha256(payload).hexdigest()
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

    async def interpret(envelope):
        stored_receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        stored_artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert stored_receipt is not None
        assert stored_receipt.status == ReceiptStatus.ACCEPTED
        assert stored_receipt.artifact_id == envelope.artifact_id
        assert stored_artifact is not None and stored_artifact.sealed
        assert stored_artifact.sha256 == digest == envelope.sha256
        assert Path(stored_artifact.file_path).read_bytes() == payload == envelope.payload

        event = EventObservation(
            timestamp=timestamp,
            event_type="motion_detection",
            event_state="active",
            source="test:malformed-matrix",
            device_id="gate-camera",
        )
        evidence = EvidenceObservation(
            timestamp=timestamp,
            evidence_type="snapshot",
            source="test:malformed-matrix",
            mime_type="image/jpeg",
            device_id="gate-camera",
        )
        if case == "unsupported_result":
            return {"claimed": True}
        if case == "unsupported_status":
            return IngressHandlerResult(claimed=True, status="unsupported")
        if case == "wrong_event_type":
            return IngressHandlerResult(claimed=True, event=object())
        if case == "wrong_evidence_type":
            return IngressHandlerResult(claimed=True, evidence=object())
        if case == "both_observations":
            return IngressHandlerResult(claimed=True, event=event, evidence=evidence)
        if case == "unclaimed_event":
            return IngressHandlerResult(event=event)
        if case == "unclaimed_evidence":
            return IngressHandlerResult(evidence=evidence)

        status_name, observation_name = case.split("_", maxsplit=1)
        status = {
            "ignored": ReceiptStatus.IGNORED,
            "rejected": ReceiptStatus.REJECTED,
            "unmatched": ReceiptStatus.UNMATCHED,
        }[status_name]
        return IngressHandlerResult(
            claimed=True,
            status=status,
            event=event if observation_name == "event" else None,
            evidence=evidence if observation_name == "evidence" else None,
        )

    router.register(IngressHandlerRegistration("malformed-matrix", interpret, lambda _item: True))
    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:malformed-matrix",
                transport="test",
                received_at=timestamp,
                payload=payload,
            )
        )

        receipt = await repository.get_ingestion_receipt(outcome.receipt.id)
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert receipt is not None
        assert artifact is not None and artifact.sealed
        assert receipt.artifact_id == artifact.id
        assert receipt.status == ReceiptStatus.REJECTED
        assert receipt.metadata["reason"] == "ingress_handler_failed"
        assert receipt.metadata["ingress_handlers"] == [
            {
                "id": "malformed-matrix",
                "state": "malformed",
                "error": "Malformed handler result.",
            }
        ]
        assert artifact.sha256 == digest
        assert Path(artifact.file_path).read_bytes() == payload
        assert engine_calls == {"event": 0, "evidence": 0}
        assert outcome.canonical_event is None
        assert outcome.evidence is None
        assert await repository.list_events() == []
        assert await repository.list_evidence() == []
        assert await repository.list_episodes() == []
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_delivery_artifact_and_receipt_roll_back_together(tmp_path, monkeypatch):
    _config, repository, engine, _router, ingestion = await _pipeline(tmp_path)

    async def fail_receipt(*_args, **_kwargs):
        raise RuntimeError("simulated receipt failure")

    monkeypatch.setattr(repository._delivery_provenance, "create_receipt", fail_receipt)
    try:
        with pytest.raises(RuntimeError, match="simulated receipt failure"):
            await ingestion.accept(
                IngressDelivery(
                    source="test:rollback",
                    transport="test",
                    received_at=datetime.now(tz=timezone.utc),
                    payload=b"preserved even when indexing fails",
                )
            )

        rows = await repository._conn.execute_fetchall("SELECT id FROM raw_artifacts")
        assert rows == []
        assert await repository.list_ingestion_receipts() == []
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_file_is_preserved_when_plugin_handler_fails(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)

    async def fail(_envelope):
        raise RuntimeError("broken file interpreter")

    router.register(IngressHandlerRegistration("broken-file", fail, lambda _item: True))
    upload = tmp_path / "unrecognized-camera-file.jpg"
    upload.write_bytes(b"raw file survives plugin failure")
    try:
        outcome = await ingestion.accept_file(
            FileIngressDelivery(
                source="ftp:upload",
                transport="ftp",
                received_at=datetime.now(tz=timezone.utc),
                file_path=upload,
                media_type="image/jpeg",
                original_filename=upload.name,
                metadata={"connector_type": "ftp"},
            )
        )

        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert outcome.receipt.status == ReceiptStatus.REJECTED
        assert outcome.receipt.metadata["reason"] == "ingress_handler_failed"
        assert artifact.sealed
        assert Path(artifact.file_path).read_bytes() == b"raw file survives plugin failure"
        assert not upload.exists()
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_router_isolates_failure_and_timeout():
    router = IngressRouter()

    async def fail(_envelope):
        raise RuntimeError("plugin bug")

    async def hang(_envelope):
        await asyncio.sleep(1)
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("failure", fail, lambda _item: True))
    router.register(IngressHandlerRegistration("timeout", hang, lambda _item: True, timeout=0.01))
    envelope = StoredIngressEnvelope(
        receipt_id="receipt",
        artifact_id="artifact",
        source="test",
        transport="test",
        received_at=datetime.now(tz=timezone.utc),
        payload=b"payload",
        media_type="application/octet-stream",
    )

    results = await router.dispatch(envelope)

    assert [(result.handler_id, result.state) for result in results] == [
        ("failure", "failed"),
        ("timeout", "timed_out"),
    ]
    assert router.status("failure")["failures"] == 1
    assert router.status("timeout")["timeouts"] == 1


@pytest.mark.asyncio
async def test_router_isolates_malformed_result_and_self_cancellation():
    router = IngressRouter()

    async def malformed(_envelope):
        return {"claimed": True}

    async def cancel_itself(_envelope):
        raise asyncio.CancelledError

    router.register(IngressHandlerRegistration("malformed", malformed, lambda _item: True))
    router.register(IngressHandlerRegistration("cancelled", cancel_itself, lambda _item: True))
    envelope = StoredIngressEnvelope(
        receipt_id="receipt",
        artifact_id="artifact",
        source="test",
        transport="test",
        received_at=datetime.now(tz=timezone.utc),
        payload=b"payload",
        media_type="application/octet-stream",
    )

    results = await router.dispatch(envelope)

    assert [(result.handler_id, result.state, result.error) for result in results] == [
        ("malformed", "malformed", "Malformed handler result."),
        ("cancelled", "failed", "Handler cancelled itself."),
    ]
    assert router.status("malformed")["failures"] == 1
    assert router.status("cancelled")["failures"] == 1


def _router_envelope() -> StoredIngressEnvelope:
    return StoredIngressEnvelope(
        receipt_id="receipt",
        artifact_id="artifact",
        source="test",
        transport="test",
        received_at=datetime.now(tz=timezone.utc),
        payload=b"payload",
        media_type="application/octet-stream",
    )


async def _wait_for(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not reached in time")


@pytest.mark.asyncio
async def test_router_dispatch_survives_handler_unregistering_another():
    # EPI-7 AC #2: dispatch captures a stable registration/metrics owner, so
    # a handler that unregisters another handler mid-dispatch cannot raise a
    # lookup error or affect the other registration's counters.
    router = IngressRouter()

    async def unregister_victim(_envelope):
        router.unregister("victim")
        return IngressHandlerResult(claimed=False)

    async def victim(_envelope):
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("aggressive", unregister_victim, lambda _item: True))
    router.register(IngressHandlerRegistration("victim", victim, lambda _item: True))

    results = await router.dispatch(_router_envelope())

    # The dispatch snapshot keeps both invocations safe; the victim was
    # retired before it completed, so its late completion is fenced as stale
    # and never applied, while the aggressive handler is unaffected.
    assert {result.handler_id: result.state for result in results} == {
        "aggressive": "observed",
        "victim": "stale",
    }
    assert results[1].result is None
    retired = router.retired_status("victim")
    assert retired is not None
    assert retired["deliveries"] == 1 and retired["stale"] == 1
    assert router.status("aggressive")["deliveries"] == 1


@pytest.mark.asyncio
async def test_router_dispatch_survives_matcher_unregistering_another():
    # EPI-7 AC #2: the matching pass iterates a snapshot; a matcher that
    # unregisters another handler cannot mutate the dict mid-iteration. The
    # already-retired handler's delivery is bounded as rejected.
    router = IngressRouter()

    def matcher_a(_envelope):
        router.unregister("b")
        return True

    async def handler_a(_envelope):
        return IngressHandlerResult(claimed=False)

    async def handler_b(_envelope):
        return IngressHandlerResult(claimed=False)

    router.register(IngressHandlerRegistration("a", handler_a, matcher_a))
    router.register(IngressHandlerRegistration("b", handler_b, lambda _item: True))

    results = await router.dispatch(_router_envelope())

    assert {result.handler_id: result.state for result in results} == {
        "a": "observed",
        "b": "rejected",
    }
    assert router.retired_status("b")["rejected"] == 1


def test_router_unregister_requires_owning_generation():
    # EPI-7 AC #1: removal requires the owning generation; a stale generation
    # gets a bounded explicit error and leaves the active registration intact.
    router = IngressRouter()

    async def noop(_envelope):
        return IngressHandlerResult(claimed=False)

    router.register(IngressHandlerRegistration("owned", noop, lambda _item: True, owner="gen-1"))

    with pytest.raises(StaleGenerationError):
        router.unregister("owned", owner="gen-2")
    assert router.status("owned") is not None

    router.unregister("owned", owner="gen-1")
    assert router.status("owned") is None


@pytest.mark.asyncio
async def test_router_drain_waits_for_inflight_dispatch():
    # EPI-7 AC #3: drain waits for in-flight dispatches within the deadline.
    router = IngressRouter()
    release = asyncio.Event()

    async def slow(_envelope):
        await release.wait()
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("slow", slow, lambda _item: True, timeout=5))
    dispatch_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await _wait_for(lambda: (router.status("slow") or {}).get("queued") == 1)

    drain_task = asyncio.create_task(router.drain(["slow"], timeout=2))
    await asyncio.sleep(0.01)
    release.set()
    report = await drain_task
    results = await dispatch_task

    assert report.drained == 1
    assert report.cancelled == 0
    assert results[0].state == "claimed"
    assert router.status("slow")["drained"] == 1


@pytest.mark.asyncio
async def test_router_drain_cancels_at_deadline():
    # EPI-7 AC #6: every in-flight dispatch reaches a bounded outcome even
    # when the drain deadline expires.
    router = IngressRouter()
    started = asyncio.Event()

    async def stuck(_envelope):
        started.set()
        await asyncio.sleep(30)
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("stuck", stuck, lambda _item: True, timeout=5))
    dispatch_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await started.wait()

    report = await router.drain(["stuck"], timeout=0.05)
    results = await dispatch_task

    assert report.drained == 0
    assert report.cancelled == 1
    assert results[0].state == "cancelled"
    assert router.status("stuck")["cancelled"] == 1


@pytest.mark.asyncio
async def test_router_late_completion_after_unregister_is_stale():
    # EPI-7 AC #3: a completion that arrives after its generation stopped is
    # recorded as stale and its result is never applied.
    router = IngressRouter()
    release = asyncio.Event()

    async def slow_claim(_envelope):
        await release.wait()
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("slow", slow_claim, lambda _item: True, timeout=5))
    dispatch_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await _wait_for(lambda: (router.status("slow") or {}).get("queued") == 1)

    router.unregister("slow")
    release.set()
    results = await dispatch_task

    assert results[0].state == "stale"
    assert results[0].result is None
    assert router.status("slow") is None
    retired = router.retired_status("slow")
    assert retired is not None and retired["stale"] == 1


@pytest.mark.asyncio
async def test_router_retired_counters_remain_explainable_after_unregister():
    # EPI-7 AC #6: queued/drained/cancelled/rejected counters stay
    # explainable after unregister through bounded retired diagnostics.
    router = IngressRouter()

    async def claim(_envelope):
        return IngressHandlerResult(claimed=True)

    router.register(IngressHandlerRegistration("h", claim, lambda _item: True, owner="gen-9"))
    await router.dispatch(_router_envelope())
    router.unregister("h", owner="gen-9")

    assert router.status("h") is None
    retired = router.retired_status("h")
    assert retired is not None
    assert retired["retired"] is True
    assert retired["generation"] == "gen-9"
    assert retired["deliveries"] == 1
    assert retired["queued"] == 1
    assert retired["claimed"] == 1


@pytest.mark.asyncio
async def test_router_retired_counters_survive_same_id_replacement():
    # EPI-7 AC #6 (review follow-up): handler ids are deterministic
    # (external:<plugin>:<handler>), so a reload re-registers the same id.
    # The previous generation's cancelled/queued counters must stay
    # explainable after the replacement instead of being wiped.
    router = IngressRouter()
    release = asyncio.Event()

    async def stuck(_envelope):
        await release.wait()
        return IngressHandlerResult(claimed=True)

    router.register(
        IngressHandlerRegistration("external:p:h", stuck, lambda _item: True, owner="gen-1")
    )
    dispatch_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await _wait_for(lambda: (router.status("external:p:h") or {}).get("queued") == 1)

    report = await router.drain(["external:p:h"], timeout=0.01)
    assert report.cancelled == 1
    assert (await dispatch_task)[0].state == "cancelled"
    router.unregister("external:p:h", owner="gen-1")

    retired = router.retired_status("external:p:h")
    assert retired is not None
    assert retired["generation"] == "gen-1"
    assert retired["deliveries"] == 1
    assert retired["queued"] == 1
    assert retired["cancelled"] == 1

    # Reload: the new generation re-registers the same deterministic id.
    router.register(
        IngressHandlerRegistration("external:p:h", stuck, lambda _item: True, owner="gen-2")
    )
    assert router.status("external:p:h") is not None
    assert router.retired_status("external:p:h") == retired

    # A second retirement reports the newest generation for the id.
    router.unregister("external:p:h", owner="gen-2")
    retired_gen2 = router.retired_status("external:p:h")
    assert retired_gen2 is not None
    assert retired_gen2["generation"] == "gen-2"
    assert retired_gen2["cancelled"] == 0

    release.set()


@pytest.mark.asyncio
async def test_generation_drain_does_not_cancel_replacement_work():
    """An old generation's drain is scoped to its own in-flight entries."""
    router = IngressRouter()
    old_started = asyncio.Event()
    new_started = asyncio.Event()
    release_old = asyncio.Event()
    release_new = asyncio.Event()

    async def old_handler(_envelope):
        old_started.set()
        await release_old.wait()
        return IngressHandlerResult(claimed=True)

    async def new_handler(_envelope):
        new_started.set()
        await release_new.wait()
        return IngressHandlerResult(claimed=True)

    router.register(
        IngressHandlerRegistration("same", old_handler, lambda _item: True, owner="old")
    )
    old_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await old_started.wait()
    router.unregister("same", owner="old")
    router.register(
        IngressHandlerRegistration("same", new_handler, lambda _item: True, owner="new")
    )
    new_task = asyncio.create_task(router.dispatch(_router_envelope()))
    await new_started.wait()

    report = await router.drain(["same"], timeout=0.01, owner="old")
    assert report.cancelled == 1
    assert not new_task.done()
    release_new.set()
    release_old.set()
    assert (await old_task)[0].state == "cancelled"
    assert (await new_task)[0].state == "claimed"
    assert router.status("same")["cancelled"] == 0


@pytest.mark.asyncio
async def test_multiple_handler_claims_are_rejected_without_ordering_side_effects(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    timestamp = datetime.now(tz=timezone.utc)

    async def claim(_envelope):
        return IngressHandlerResult(
            claimed=True,
            event=EventObservation(
                timestamp=timestamp,
                event_type="motion_detection",
                event_state="active",
                source="test:plugin",
                device_id="gate-camera",
                area_id="gate",
            ),
        )

    router.register(IngressHandlerRegistration("first", claim, lambda _item: True))
    router.register(IngressHandlerRegistration("second", claim, lambda _item: True))
    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:conflict",
                transport="test",
                received_at=timestamp,
                payload=b"ambiguous payload",
            )
        )

        assert outcome.receipt.status == ReceiptStatus.REJECTED
        assert outcome.receipt.metadata["reason"] == ("multiple_ingress_handlers_claimed_delivery")
        assert await repository.list_events() == []
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert Path(artifact.file_path).read_bytes() == b"ambiguous payload"
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handlers", "expected_status", "expected_reason", "expected_engine_calls"),
    [
        (("claim", "nonmatch"), ReceiptStatus.ACCEPTED, None, (1, 0)),
        (("abstention", "claim"), ReceiptStatus.ACCEPTED, None, (1, 0)),
        (("claim", "matcher_error"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("handler_error", "claim"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("claim", "handler_error"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("timeout", "claim"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("claim", "timeout"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("malformed", "claim"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (("claim", "malformed"), ReceiptStatus.REJECTED, "ingress_handler_failed", (0, 0)),
        (
            ("handler_error", "handler_error"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("handler_error", "claim", "handler_error"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("matcher_error", "timeout", "malformed"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("claim", "matcher_error", "timeout", "malformed"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("evidence_claim", "handler_error", "handler_error"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("evidence_claim", "matcher_error", "timeout", "malformed"),
            ReceiptStatus.REJECTED,
            "ingress_handler_failed",
            (0, 0),
        ),
        (
            ("claim", "claim"),
            ReceiptStatus.REJECTED,
            "multiple_ingress_handlers_claimed_delivery",
            (0, 0),
        ),
        (
            ("handler_error", "claim", "claim"),
            ReceiptStatus.REJECTED,
            "multiple_ingress_handlers_claimed_delivery",
            (0, 0),
        ),
        (
            ("evidence_claim", "evidence_claim"),
            ReceiptStatus.REJECTED,
            "multiple_ingress_handlers_claimed_delivery",
            (0, 0),
        ),
        (
            ("handler_error", "evidence_claim", "evidence_claim", "timeout", "malformed"),
            ReceiptStatus.REJECTED,
            "multiple_ingress_handlers_claimed_delivery",
            (0, 0),
        ),
    ],
)
async def test_ingress_precedence_blocks_observations_and_is_order_independent(
    tmp_path,
    monkeypatch,
    handlers,
    expected_status,
    expected_reason,
    expected_engine_calls,
):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    timestamp = datetime.now(tz=timezone.utc)
    payload = f"precedence payload {handlers!r}".encode()
    digest = hashlib.sha256(payload).hexdigest()
    engine_event_calls = []
    engine_evidence_calls = []
    completed = []
    ingest_event = engine.ingest_event
    ingest_evidence = engine.ingest_evidence

    async def count_event(*args, **kwargs):
        engine_event_calls.append(args[0])
        return await ingest_event(*args, **kwargs)

    async def count_evidence(*args, **kwargs):
        engine_evidence_calls.append(args[0])
        return await ingest_evidence(*args, **kwargs)

    monkeypatch.setattr(engine, "ingest_event", count_event)
    monkeypatch.setattr(engine, "ingest_evidence", count_evidence)

    async def assert_durable(envelope):
        stored_receipt = await repository.get_ingestion_receipt(envelope.receipt_id)
        stored_artifact = await repository.get_raw_artifact(envelope.artifact_id)
        assert stored_receipt is not None
        assert stored_receipt.artifact_id == envelope.artifact_id
        assert stored_artifact is not None and stored_artifact.sealed
        assert stored_artifact.sha256 == digest == envelope.sha256
        assert Path(stored_artifact.file_path).read_bytes() == payload == envelope.payload

    dispatch = router.dispatch

    async def verify_durable_before_dispatch(envelope, **kwargs):
        await assert_durable(envelope)
        return await dispatch(envelope, **kwargs)

    monkeypatch.setattr(router, "dispatch", verify_durable_before_dispatch)

    for index, kind in enumerate(handlers):
        handler_id = f"{kind}-{index}"

        def matcher(envelope, kind=kind, handler_id=handler_id):
            if kind == "matcher_error":
                assert envelope.sha256 == digest
                completed.append(handler_id)
                raise RuntimeError("private matcher details")
            return kind != "nonmatch"

        async def handle(envelope, kind=kind, index=index, handler_id=handler_id):
            await assert_durable(envelope)
            if kind != "timeout":
                await asyncio.sleep(0.005 * (len(handlers) - index))
            if kind == "handler_error":
                completed.append(handler_id)
                raise RuntimeError("private handler details")
            if kind == "timeout":
                try:
                    await asyncio.Event().wait()
                finally:
                    completed.append(handler_id)
            if kind == "malformed":
                completed.append(handler_id)
                return IngressHandlerResult(
                    claimed=True,
                    status=ReceiptStatus.REJECTED,
                    event=EventObservation(
                        timestamp=timestamp,
                        event_type="motion_detection",
                        event_state="active",
                        source="test:precedence",
                        device_id="gate-camera",
                    ),
                )
            if kind == "abstention":
                completed.append(handler_id)
                return IngressHandlerResult()
            if kind == "claim":
                completed.append(handler_id)
                return IngressHandlerResult(
                    claimed=True,
                    event=EventObservation(
                        timestamp=timestamp,
                        event_type="motion_detection",
                        event_state="active",
                        source="test:precedence",
                        device_id="gate-camera",
                    ),
                )
            if kind == "evidence_claim":
                completed.append(handler_id)
                return IngressHandlerResult(
                    claimed=True,
                    evidence=EvidenceObservation(
                        timestamp=timestamp,
                        evidence_type="snapshot",
                        source="test:precedence",
                        mime_type="image/jpeg",
                        device_id="gate-camera",
                    ),
                )
            return IngressHandlerResult(claimed=True)

        router.register(
            IngressHandlerRegistration(
                id=handler_id,
                handler=handle,
                matcher=matcher,
                timeout=0.05 if kind == "timeout" else 1.0,
            )
        )

    try:
        outcome = await ingestion.accept(
            IngressDelivery(
                source="test:precedence",
                transport="test",
                received_at=timestamp,
                payload=payload,
            )
        )

        receipt = await repository.get_ingestion_receipt(outcome.receipt.id)
        artifact = await repository.get_raw_artifact(outcome.receipt.artifact_id)
        assert receipt is not None
        assert artifact is not None and artifact.sealed
        assert receipt.artifact_id == artifact.id
        assert artifact.sha256 == digest
        assert Path(artifact.file_path).read_bytes() == payload
        assert receipt.status == expected_status
        if expected_reason:
            assert receipt.metadata["reason"] == expected_reason
        else:
            assert receipt.metadata.get("reason") is None
        assert (
            len(engine_event_calls),
            len(engine_evidence_calls),
        ) == expected_engine_calls

        diagnostics = {item["id"]: item for item in receipt.metadata["ingress_handlers"]}
        claim_ids = [
            f"{kind}-{index}"
            for index, kind in enumerate(handlers)
            if kind in {"claim", "evidence_claim"}
        ]
        if len(claim_ids) > 1:
            assert receipt.metadata["handler_conflict"] == claim_ids
        else:
            assert "handler_conflict" not in receipt.metadata
        for index, kind in enumerate(handlers):
            handler_id = f"{kind}-{index}"
            if kind == "matcher_error":
                assert diagnostics[handler_id]["state"] == "failed"
                assert diagnostics[handler_id]["error"] == "Matcher failed."
            elif kind == "handler_error":
                assert diagnostics[handler_id]["state"] == "failed"
                assert diagnostics[handler_id]["error"] == "Handler failed."
            elif kind == "timeout":
                assert diagnostics[handler_id]["state"] == "timed_out"
                assert diagnostics[handler_id]["error"] == "Handler timed out."
            elif kind == "malformed":
                assert diagnostics[handler_id]["state"] == "malformed"
                assert diagnostics[handler_id]["error"] == "Malformed handler result."
            elif kind == "claim":
                assert diagnostics[handler_id]["state"] == "claimed"
            elif kind == "evidence_claim":
                assert diagnostics[handler_id]["state"] == "claimed"
            elif kind == "abstention":
                assert diagnostics[handler_id]["state"] == "observed"
            else:
                assert handler_id not in diagnostics
        assert "private matcher details" not in str(receipt.metadata)
        assert "private handler details" not in str(receipt.metadata)

        events = await repository.list_events()
        evidence = await repository.list_evidence()
        episodes = await repository.list_episodes()
        assert len(events) == expected_engine_calls[0]
        assert len(evidence) == expected_engine_calls[1]
        assert len(episodes) == sum(expected_engine_calls)
        if expected_status is ReceiptStatus.REJECTED:
            assert outcome.canonical_event is None
            assert outcome.evidence is None
        if len(completed) > 1 and not {"matcher_error", "timeout"}.intersection(handlers):
            registered = [
                f"{kind}-{index}" for index, kind in enumerate(handlers) if kind != "nonmatch"
            ]
            assert completed != registered
    finally:
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_alarm_server_preserves_full_request_then_plugin_creates_event(tmp_path):
    config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    plugin = HikvisionAlarmPlugin(PluginContext(Path(config.plugins_dir), ingress_router=router))
    await plugin.start()
    connector = HTTPIngressConnector(
        "Alarm Server",
        ingestion,
        {"path": "/alarm"},
        8080,
        connector_type="alarm_server",
    )
    app = FastAPI()
    connector.mount(app)
    await connector.start()
    xml = (Path(__file__).parent / "fixtures/hikvision/alarm_event.xml").read_bytes()
    payload = (
        b"--episode-boundary\r\nContent-Type: application/xml\r\n\r\n"
        + xml
        + b"\r\n--episode-boundary--\r\n"
    )

    try:
        transport = httpx.ASGITransport(app=app, client=("192.0.2.10", 4567))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/alarm",
                content=payload,
                headers={"content-type": "multipart/form-data; boundary=episode-boundary"},
            )

        assert response.status_code == 200
        events = await repository.list_events()
        episodes = await repository.list_episodes()
        receipts = await repository.list_ingestion_receipts()
        assert len(events) == len(episodes) == len(receipts) == 1
        assert events[0].event_type == "human_detection"
        assert events[0].device_id == "gate-camera"
        assert events[0].metadata["target_type"] == "human"
        assert events[0].metadata["bounding_box"] == {
            "x": 0.125,
            "y": 0.25,
            "width": 0.5,
            "height": 0.625,
        }
        assert receipts[0].status == ReceiptStatus.ACCEPTED
        assert receipts[0].event_id == events[0].id
        assert receipts[0].metadata["interpretation_source"] == "hikvision:alarm_server"
        artifact = await repository.get_raw_artifact(receipts[0].artifact_id)
        assert artifact is not None
        assert Path(artifact.file_path).read_bytes() == payload
        assert artifact.sealed
        assert events[0].raw_payload_path == artifact.file_path
        assert plugin.status().metrics["deliveries"] == 1
        assert plugin.status().metrics["claimed"] == 1
    finally:
        await connector.stop()
        await plugin.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_alarm_server_keeps_unclaimed_payload_without_an_event(tmp_path):
    config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    plugin = HikvisionAlarmPlugin(PluginContext(Path(config.plugins_dir), ingress_router=router))
    await plugin.start()
    connector = HTTPIngressConnector(
        "Alarm Server",
        ingestion,
        {},
        8080,
        connector_type="alarm_server",
    )
    app = FastAPI()
    connector.mount(app)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/alarm", content=b"unknown but preserved")

        assert response.status_code == 200
        assert await repository.list_events() == []
        receipts = await repository.list_ingestion_receipts()
        assert len(receipts) == 1
        assert receipts[0].status == ReceiptStatus.ACCEPTED
        assert receipts[0].metadata["ingress_handlers"] == []
        artifact = await repository.get_raw_artifact(receipts[0].artifact_id)
        assert Path(artifact.file_path).read_bytes() == b"unknown but preserved"
    finally:
        await plugin.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_alarm_server_http_acknowledges_preserved_rejected_receipt(tmp_path):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)

    async def reject(_envelope):
        return IngressHandlerResult(claimed=True, status=ReceiptStatus.REJECTED)

    router.register(IngressHandlerRegistration("reject-alarm", reject, lambda _item: True))
    connector = HTTPIngressConnector(
        "Alarm Server",
        ingestion,
        {"path": "/alarm"},
        8080,
        connector_type="alarm_server",
    )
    app = FastAPI()
    connector.mount(app)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/alarm", content=b"preserved but rejected")

        assert response.status_code == 200
        response_body = response.json()
        assert response_body["status"] == "ok"
        assert set(response_body) == {"status", "receipt_id"}
        receipt_id = response_body["receipt_id"]
        assert receipt_id
        receipt = await repository.get_ingestion_receipt(receipt_id)
        assert receipt is not None
        assert receipt.source == "http:alarm_server"
        assert receipt.status == ReceiptStatus.REJECTED
        matching_receipts = await repository.list_ingestion_receipts(
            source="http:alarm_server",
            status=ReceiptStatus.REJECTED,
        )
        assert [item.id for item in matching_receipts] == [receipt.id]
        artifact = await repository.get_raw_artifact(receipt.artifact_id)
        assert artifact is not None and artifact.sealed
        assert Path(artifact.file_path).read_bytes() == b"preserved but rejected"
        assert await repository.list_events() == []
        assert await repository.list_evidence() == []
        assert await repository.list_episodes() == []
    finally:
        await connector.stop()
        await engine.stop()
        await repository.close()
