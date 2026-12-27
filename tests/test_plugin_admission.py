from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from test_external_plugins import _lifecycle_manager, _plugin_source
from test_ingestion import _pipeline, _wait_for

from episode import plugin_api
from episode.config import ExternalPluginConfig
from episode.fencing import StaleGenerationError
from episode.ingestion.router import IngressRouter
from episode.media import MediaRegistry
from episode.plugins.deliveries import RawPluginDeliveryStore
from episode.plugins.external import discover_external_plugins
from episode.plugins.manager import PluginManager
from episode.plugins.models import PluginContext


@pytest.mark.asyncio
async def test_stop_task_fences_submission_before_stop_hook_finishes(tmp_path):
    manager, _router, _media, _camera = _lifecycle_manager(
        tmp_path,
        "admission-stop",
        _plugin_source(stop_body="self.stop_entered.set(); await self.stop_release.wait()"),
    )
    await manager.start()
    plugin = manager._plugins[0][1]._plugin
    plugin.stop_entered = asyncio.Event()
    plugin.stop_release = asyncio.Event()
    stopping = asyncio.create_task(manager.stop())
    try:
        await asyncio.sleep(0)
        with pytest.raises(StaleGenerationError):
            await plugin.context.ingress.submit(
                plugin_api.RawDelivery(
                    device_id="camera",
                    received_at=datetime.now(timezone.utc),
                    payload=b"late admission",
                )
            )
        await asyncio.wait_for(plugin.stop_entered.wait(), 2)
    finally:
        plugin.stop_release.set()
        await stopping


@pytest.mark.asyncio
async def test_failed_media_first_factory_restores_active_source(tmp_path):
    plugin_root = tmp_path / "plugins" / "media-first"
    plugin_root.mkdir(parents=True)
    (plugin_root / "episode-plugin.json").write_text(
        '{"schema_version": 1, "id": "media-first", "name": "Media first", '
        '"version": "1.0.0", "plugin_api": "1", "kind": "device", '
        '"entrypoint": "plugin.py:create_plugin"}'
    )
    (plugin_root / "plugin.py").write_text(
        """from pathlib import Path
from episode.plugin_api import (
    HandlerRegistration, HandlerResult, MediaSource, PluginState, PluginStatus,
)

class Plugin:
    def __init__(self, context):
        self.context = context
        self.handled = []
    async def start(self):
        self.context.ingress.register(HandlerRegistration(
            id="events", matcher=lambda _: True, handler=self.handle))
    async def handle(self, delivery):
        self.handled.append(delivery.payload)
        return HandlerResult(claimed=True)
    async def stop(self):
        pass
    def status(self):
        return PluginStatus(state=PluginState.READY)

def create_plugin(context):
    marker = Path(context.plugin_dir) / "fail-replacement"
    context.media.register(MediaSource(
        device_id=context.devices[0].id,
        stream_uri="rtsp://192.0.2.40/replacement" if marker.exists()
        else "rtsp://192.0.2.40/original"))
    if marker.exists():
        raise RuntimeError("replacement factory failed")
    return Plugin(context)
"""
    )
    camera = {
        "id": "camera",
        "name": "Camera",
        "device_type": "camera",
        "area_id": "garden",
    }
    registrations = discover_external_plugins(
        tmp_path / "plugins",
        [ExternalPluginConfig(id="media-first", device_ids=["camera"])],
    )
    context = PluginContext(
        tmp_path / "plugins",
        configured_devices=(camera,),
        raw_delivery_sink=lambda _delivery: None,
        media_registry=MediaRegistry(),
        ingress_router=IngressRouter(),
    )
    manager = PluginManager(registrations, context)
    media = context.media_registry
    await manager.start()
    (plugin_root / "fail-replacement").write_text("")
    with pytest.raises(RuntimeError, match="replacement factory failed"):
        registrations[0].factory(manager._context)
    assert media.get("camera").stream_uri.endswith("/original")
    assert manager._plugins[0][1]._plugin.handled == []
    assert context.ingress_router.status("external:media-first:events") is not None
    await manager.stop()


@pytest.mark.asyncio
async def test_timed_out_stop_blocks_replacement_on_reconcile(tmp_path):
    manager, router, _media, _camera = _lifecycle_manager(
        tmp_path,
        "timeout-reconcile",
        _plugin_source(stop_body="await asyncio.sleep(10)"),
    )
    await manager.start()
    manager._shutdown_timeout = 0.03
    changed = replace(
        manager._context,
        configured_devices=({**manager._context.configured_devices[0], "name": "Renamed"},),
    )
    await manager.reconcile(manager._registrations, changed)
    assert manager.statuses()[0]["state"] == "failed"
    assert not manager._plugins
    assert router.status("external:timeout-reconcile:events") is None
    await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("admission_mutation", ["reconcile", "remove-unrelated", "replace-same-id"])
async def test_paused_old_submission_admission_boundaries(
    tmp_path, monkeypatch, admission_mutation
):
    _config, repository, engine, router, ingestion = await _pipeline(tmp_path)
    template, _unused_router, _unused_media, _camera = _lifecycle_manager(
        tmp_path,
        "paused-admission",
        _plugin_source()
        .replace(
            "        self.context = context\n",
            "        self.context = context\n        self.handled = []\n",
        )
        .replace(
            "    async def handle(self, delivery):\n        return HandlerResult(claimed=True)",
            "    async def handle(self, delivery):\n"
            "        self.handled.append(delivery.payload)\n"
            "        return HandlerResult(claimed=True)",
        ),
    )
    context = replace(
        template._context,
        ingress_router=router,
        raw_delivery_sink=RawPluginDeliveryStore(ingestion),
    )
    manager = PluginManager(template._registrations, context)
    await manager.start()
    original = manager._plugins[0][1]
    original_plugin = original._plugin
    new_handled = []
    if admission_mutation == "remove-unrelated":

        async def unrelated(_delivery):
            raise AssertionError("the nonmatching handler must not run")

        original_plugin.context.ingress.register(
            plugin_api.HandlerRegistration(
                id="unrelated",
                matcher=lambda _delivery: False,
                handler=unrelated,
            )
        )
    persisted = asyncio.Event()
    release = asyncio.Event()
    saved_receipt_id = None
    persist = repository.persist_delivery

    async def paused_persist(artifact, receipt):
        nonlocal saved_receipt_id
        artifact, receipt = await persist(artifact, receipt)
        saved_receipt_id = receipt.id
        persisted.set()
        await release.wait()
        return artifact, receipt

    monkeypatch.setattr(repository, "persist_delivery", paused_persist)
    submit = asyncio.create_task(
        original_plugin.context.ingress.submit(
            plugin_api.RawDelivery(
                device_id="camera",
                received_at=datetime.now(timezone.utc),
                payload=b"old-generation-bytes",
            )
        )
    )
    changed = replace(
        context,
        configured_devices=({**context.configured_devices[0], "name": "Renamed"},),
    )
    reconcile = None
    try:
        await asyncio.wait_for(persisted.wait(), 2)
        if admission_mutation == "reconcile":
            reconcile = asyncio.create_task(manager.reconcile(template._registrations, changed))
            await _wait_for(lambda: original._ingress._stopping)
        elif admission_mutation == "remove-unrelated":
            original_plugin.context.ingress.unregister("unrelated")
        else:
            original_plugin.context.ingress.unregister("events")

            async def replacement_handler(delivery):
                new_handled.append(delivery.payload)
                return plugin_api.HandlerResult(claimed=True)

            original_plugin.context.ingress.register(
                plugin_api.HandlerRegistration(
                    id="events",
                    matcher=lambda _delivery: True,
                    handler=replacement_handler,
                )
            )
        release.set()
        await asyncio.gather(submit, return_exceptions=True)
        if reconcile is not None:
            await reconcile
        receipt = await repository.get_ingestion_receipt(saved_receipt_id)
        states = [item["state"] for item in receipt.metadata.get("ingress_handlers", [])]
        if admission_mutation == "reconcile":
            replacement = manager._plugins[0][1]._plugin
            assert original_plugin.handled == []
            assert replacement.handled == []
            assert set(states) & {"stale", "cancelled"}
        elif admission_mutation == "remove-unrelated":
            assert original_plugin.handled == [b"old-generation-bytes"]
            assert states.count("claimed") == 1
        else:
            assert original_plugin.handled == []
            assert new_handled == []
            assert "stale" in states
            assert router.status("external:paused-admission:events")["queued"] == 0
    finally:
        release.set()
        await asyncio.gather(submit, return_exceptions=True)
        if reconcile is not None:
            await asyncio.gather(reconcile, return_exceptions=True)
        await manager.stop()
        await engine.stop()
        await repository.close()
