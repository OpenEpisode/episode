"""Cancellation at the boundary between plugin dispatch and durable outcomes."""

import asyncio
import gc
import weakref
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_external_plugins import _lifecycle_manager, _plugin_source
from test_ingestion import _pipeline, _router_envelope, _wait_for

from episode.domain.models import ReceiptStatus
from episode.ingestion.models import (
    EventObservation,
    FileIngressDelivery,
    IngressDelivery,
    IngressHandlerResult,
)
from episode.ingestion.router import IngressHandlerRegistration, IngressRouter
from episode.plugins.deliveries import RawPluginDeliveryStore
from episode.plugins.manager import PluginManager


@pytest.mark.asyncio
async def test_cancellation_after_dispatch_finishes_claim_before_return(tmp_path, monkeypatch):
    _, repository, engine, router, ingestion = await _pipeline(tmp_path)
    resolving = asyncio.Event()
    release = asyncio.Event()
    lookup = repository.get_device
    receipt_ids = []
    owner = object()

    async def delayed_lookup(device_id):
        resolving.set()
        await release.wait()
        return await lookup(device_id)

    async def claim(envelope):
        receipt_ids.append(envelope.receipt_id)
        return IngressHandlerResult(
            claimed=True,
            event=EventObservation(
                timestamp=envelope.received_at,
                event_type="motion_detection",
                event_state="active",
                source="test:camera",
                device_id="gate-camera",
                area_id="gate",
            ),
        )

    monkeypatch.setattr(repository, "get_device", delayed_lookup)
    router.register(IngressHandlerRegistration("camera", claim, lambda _: True, owner=owner))
    task = asyncio.create_task(
        ingestion.accept(
            IngressDelivery(
                source="test:camera",
                transport="test",
                received_at=datetime.now(timezone.utc),
                payload=b"preserved",
            )
        )
    )
    try:
        await asyncio.wait_for(resolving.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        receipt = await repository.get_ingestion_receipt(receipt_ids[0])
        assert receipt.metadata["ingress_handlers"] == [{"id": "camera", "state": "claimed"}]
        assert await router.wait_for_owner(owner)
        assert len(await repository.list_events()) == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_cancelled_reconcile_cannot_replace_before_receipt_settles(tmp_path, monkeypatch):
    _, repository, engine, router, ingestion = await _pipeline(tmp_path)
    template, _, _, _ = _lifecycle_manager(tmp_path, "pending", _plugin_source())
    context = replace(
        template._context,
        ingress_router=router,
        raw_delivery_sink=RawPluginDeliveryStore(ingestion),
    )
    manager = PluginManager(template._registrations, context)
    await manager.start()
    original = manager._plugins[0][1]
    writing = asyncio.Event()
    release = asyncio.Event()
    save = repository.update_ingestion_receipt

    async def delayed_write(*args, **kwargs):
        writing.set()
        await release.wait()
        await save(*args, **kwargs)

    monkeypatch.setattr(repository, "update_ingestion_receipt", delayed_write)
    task = asyncio.create_task(
        ingestion.accept(
            IngressDelivery(
                source="plugin:pending",
                transport="plugin",
                received_at=datetime.now(timezone.utc),
                payload=b"preserved",
                device_id="camera",
                metadata={"plugin_id": "pending"},
            )
        )
    )
    changed = replace(
        context, configured_devices=({**context.configured_devices[0], "name": "Renamed"},)
    )
    try:
        await asyncio.wait_for(writing.wait(), 2)
        reload_task = asyncio.create_task(manager.reconcile(template._registrations, changed))
        await _wait_for(lambda: original._module_name is None)
        reload_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reload_task
        await manager.reconcile(template._registrations, changed)
        assert manager.statuses()[0]["state"] == "failed"
        assert not manager._plugins
        assert router.status("external:pending:events") is None
    finally:
        release.set()
        await task
        await manager.stop()
        await engine.stop()
        await repository.close()


@pytest.mark.asyncio
async def test_caller_cancellation_during_drain_is_counted_once():
    router = IngressRouter()
    entered = asyncio.Event()

    async def blocked(_envelope):
        entered.set()
        await asyncio.Event().wait()

    router.register(IngressHandlerRegistration("camera", blocked, lambda _: True))
    dispatch = asyncio.create_task(router.dispatch(_router_envelope()))
    await asyncio.wait_for(entered.wait(), 2)
    drain = asyncio.create_task(router.drain(["camera"], 1))
    await asyncio.sleep(0)
    dispatch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await dispatch
    assert (await drain).drained == 0
    router.unregister("camera")
    metrics = router.retired_status("camera")
    assert metrics["queued"] == metrics["cancelled"] == 1
    assert metrics["drained"] == 0


@pytest.mark.asyncio
async def test_retired_diagnostics_release_plugin_callbacks(tmp_path):
    manager, router, _, _ = _lifecycle_manager(tmp_path, "history", _plugin_source())
    await manager.start()
    instance = weakref.ref(manager._plugins[0][1]._plugin)
    await manager.stop()
    await asyncio.sleep(0)
    gc.collect()
    assert instance() is None
    assert router.retired_status("external:history:events")["queued"] == 0


@pytest.mark.asyncio
async def test_cancellation_during_preserved_upload_read_records_terminal_outcome(
    tmp_path, monkeypatch
):
    _, repository, engine, _, ingestion = await _pipeline(tmp_path)
    upload = tmp_path / "synthetic.bin"
    upload.write_bytes(b"synthetic upload")
    reading = asyncio.Event()
    to_thread = asyncio.to_thread

    async def pause_read(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "read_bytes":
            reading.set()
            await asyncio.Event().wait()
        return await to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", pause_read)
    task = asyncio.create_task(
        ingestion.accept_file(
            FileIngressDelivery(
                source="test:ftp",
                transport="ftp",
                received_at=datetime.now(timezone.utc),
                file_path=upload,
            )
        )
    )
    try:
        await asyncio.wait_for(reading.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        (receipt,) = await repository.list_ingestion_receipts()
        assert receipt.status == ReceiptStatus.REJECTED
        assert receipt.metadata["reason"] == "ingress_cancelled_before_dispatch"
        assert receipt.metadata["ingress_handlers"] == []
        artifact = await repository.get_raw_artifact(receipt.artifact_id)
        assert Path(artifact.file_path).read_bytes() == b"synthetic upload"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.stop()
        await repository.close()
