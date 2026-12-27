from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict
from hashlib import sha256
from importlib.machinery import PathFinder, SourceFileLoader

from episode import plugin_api
from episode.config import ExternalPluginConfig
from episode.fencing import StaleGenerationError
from episode.ingestion import models as ingress_models
from episode.ingestion.models import MalformedIngressHandlerResultError
from episode.ingestion.router import DrainReport, IngressHandlerRegistration
from episode.media import CameraMedia, VideoMode, VideoSourceDescriptor
from episode.plugins.external.manifest import ExternalPluginManifest
from episode.plugins.models import (
    ManagedPlugin,
    PluginContext,
    PluginInstanceState,
    PluginInstanceStatus,
    PluginState,
    PluginStatus,
    RawPluginDelivery,
)
from episode.plugins.provenance import (
    RESERVED_OBSERVATION_KEYS,
    ReservedKeyCollisionError,
    authoritative_source,
    detect_collisions,
    merge_result_metadata,
)

logger = logging.getLogger(__name__)


class _PluginSourceLoader(SourceFileLoader):
    def get_code(self, fullname):
        # A same-size edit within one second can leave a timestamp cache valid.
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _PackageSources:
    """Load Python helpers from source only inside active plugin namespaces."""

    def __init__(self) -> None:
        self.packages: set[str] = set()

    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] not in self.packages:
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec is not None and isinstance(spec.loader, SourceFileLoader):
            spec.loader = _PluginSourceLoader(fullname, spec.origin)
        return spec

    def track(self, name: str) -> None:
        if not self.packages:
            sys.meta_path.insert(0, self)
        self.packages.add(name)

    def release(self, name: str) -> None:
        self.packages.discard(name)
        if not self.packages and self in sys.meta_path:
            sys.meta_path.remove(self)


_package_sources = _PackageSources()


def _purge_generation_modules(module_name: str | None) -> None:
    """Remove one generation's entrypoint module and its helper submodules.

    Each load has its own namespace. Purge only that namespace on failure
    or stop so overlapping generations keep their own package helpers.
    """
    if not module_name:
        return
    _package_sources.release(module_name)
    prefix = f"{module_name}."
    for name in [
        candidate
        for candidate in sys.modules
        if candidate == module_name or candidate.startswith(prefix)
    ]:
        sys.modules.pop(name, None)


def _load_entrypoint(
    manifest: ExternalPluginManifest,
    *,
    generation: str | None = None,
) -> tuple[Callable, str]:
    if not manifest.entrypoint_file.is_file():
        raise plugin_api.PluginConfigurationError(
            f"Plugin entrypoint {manifest.entrypoint_file.name!r} does not exist."
        )
    digest = sha256(str(manifest.root.resolve()).encode()).hexdigest()[:12]
    safe_id = re.sub(r"[^a-z0-9_]", "_", manifest.id)
    suffix = generation or uuid.uuid4().hex
    module_name = f"_episode_external_{safe_id}_{digest}_{suffix}"
    package = manifest.entrypoint_file.name == "__init__.py"
    spec = importlib.util.spec_from_file_location(
        module_name,
        manifest.entrypoint_file,
        loader=_PluginSourceLoader(module_name, str(manifest.entrypoint_file)),
        submodule_search_locations=[str(manifest.entrypoint_file.parent)] if package else None,
    )
    if spec is None or spec.loader is None:
        raise plugin_api.PluginConfigurationError("Plugin entrypoint could not be loaded.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        if package:
            _package_sources.track(module_name)
        spec.loader.exec_module(module)
        factory = getattr(module, manifest.entrypoint_symbol, None)
        if not callable(factory):
            raise plugin_api.PluginConfigurationError(
                f"Plugin entrypoint symbol {manifest.entrypoint_symbol!r} is not callable."
            )
    except BaseException:
        _purge_generation_modules(module_name)
        raise
    return factory, module_name


def _stored_delivery(envelope: ingress_models.StoredIngressEnvelope) -> plugin_api.StoredDelivery:
    return plugin_api.StoredDelivery(
        receipt_id=envelope.receipt_id,
        artifact_id=envelope.artifact_id,
        received_at=envelope.received_at,
        payload=envelope.payload,
        media_type=envelope.media_type,
        byte_size=envelope.byte_size,
        sha256=envelope.sha256,
        device_id=envelope.device_id,
        area_id=envelope.area_id,
        source=envelope.source,
        transport=envelope.transport,
        original_filename=envelope.original_filename,
        metadata=envelope.metadata,
    )


class _ExternalIngress:
    def __init__(
        self,
        plugin_id: str,
        plugin_kind: str,
        context: PluginContext,
        devices: tuple[plugin_api.DeviceConfig, ...],
        generation: str | None = None,
    ) -> None:
        if context.ingress_router is None or context.raw_delivery_sink is None:
            raise plugin_api.PluginConfigurationError("Raw-first ingress services are unavailable.")
        self._plugin_id = plugin_id
        self._plugin_kind = plugin_kind
        self._router = context.ingress_router
        self._sink = context.raw_delivery_sink
        self._devices = {device.id: device for device in devices}
        self._handlers: dict[str, str] = {}
        # One generation token per runtime start. Registrations carry it as
        # their owner, so a delayed cleanup from a replaced generation cannot
        # remove the active generation's handlers (EPI-7 AC #1).
        self._generation = generation or uuid.uuid4().hex
        self._stopping = False
        self._closed = False
        self._drain_handler_ids: tuple[str, ...] = ()

    def _ensure_active(self, *, teardown: bool = False) -> None:
        if (
            self._closed
            or (self._stopping and not teardown)
            or not self._router.owner_active(self._generation, self._handlers.values())
        ):
            raise StaleGenerationError(
                f"Plugin {self._plugin_id!r} runtime generation is no longer active"
            )

    def register(self, registration: plugin_api.HandlerRegistration) -> None:
        self._ensure_active()
        if registration.id in self._handlers:
            raise ValueError(f"Handler {registration.id!r} is already registered")
        internal_id = f"external:{self._plugin_id}:{registration.id}"

        def matches(envelope: ingress_models.StoredIngressEnvelope) -> bool:
            if self._plugin_kind == "device":
                # Matcher authority comes from this plugin's registration and
                # its assigned Devices, never from caller-claimed metadata.
                # merge_delivery_metadata keeps metadata["plugin_id"]
                # authoritative, so it can no longer be forged.
                belongs_to_plugin = (
                    envelope.transport == "plugin"
                    and envelope.metadata.get("plugin_id") == self._plugin_id
                    and envelope.device_id in self._devices
                )
                eligible = belongs_to_plugin
            else:
                eligible = envelope.transport != "plugin"
            return eligible and registration.matcher(_stored_delivery(envelope))

        async def handle(
            envelope: ingress_models.StoredIngressEnvelope,
        ) -> ingress_models.IngressHandlerResult:
            result = await registration.handler(_stored_delivery(envelope))
            if not isinstance(result, plugin_api.HandlerResult):
                raise MalformedIngressHandlerResultError(
                    "Plugin handler must return episode.plugin_api.HandlerResult"
                )
            event = result.event
            evidence = result.evidence
            if event is not None and not isinstance(event, plugin_api.EventObservation):
                raise MalformedIngressHandlerResultError(
                    "Plugin Event must be episode.plugin_api.EventObservation"
                )
            if evidence is not None and not isinstance(evidence, plugin_api.EvidenceObservation):
                raise MalformedIngressHandlerResultError(
                    "Plugin Evidence must be episode.plugin_api.EvidenceObservation"
                )
            status = (
                result.status.value
                if isinstance(result.status, plugin_api.ReceiptStatus)
                else result.status
            )

            def guarded_source(claimed: str) -> str:
                try:
                    return authoritative_source(self._plugin_id, claimed)
                except ReservedKeyCollisionError as exc:
                    raise MalformedIngressHandlerResultError(str(exc)) from exc

            for observation in (event, evidence):
                if observation is not None:
                    collisions = detect_collisions(observation.metadata, RESERVED_OBSERVATION_KEYS)
                    if collisions:
                        raise MalformedIngressHandlerResultError(
                            "Plugin observation metadata may not set reserved "
                            f"provenance keys {sorted(collisions)!r}."
                        )
            try:
                result_metadata = merge_result_metadata(self._plugin_id, result.metadata)
            except ReservedKeyCollisionError as exc:
                raise MalformedIngressHandlerResultError(str(exc)) from exc

            return ingress_models.IngressHandlerResult(
                claimed=result.claimed,
                status=status,
                event=(
                    ingress_models.EventObservation(
                        timestamp=event.timestamp,
                        event_type=event.event_type,
                        event_state=getattr(event.event_state, "value", event.event_state),
                        source=guarded_source(event.source),
                        device_id=(
                            envelope.device_id if self._plugin_kind == "device" else event.device_id
                        ),
                        area_id=envelope.area_id if self._plugin_kind == "device" else "",
                        device_ip=event.device_address,
                        dedup_key=event.dedup_key,
                        metadata=event.metadata,
                    )
                    if isinstance(event, plugin_api.EventObservation)
                    else event
                ),
                evidence=(
                    ingress_models.EvidenceObservation(
                        timestamp=evidence.timestamp,
                        evidence_type=evidence.evidence_type,
                        source=guarded_source(evidence.source),
                        mime_type=evidence.mime_type,
                        device_id=(
                            envelope.device_id
                            if self._plugin_kind == "device"
                            else evidence.device_id
                        ),
                        area_id=envelope.area_id if self._plugin_kind == "device" else "",
                        device_ip=evidence.device_address,
                        original_filename=evidence.original_filename,
                        metadata=evidence.metadata,
                    )
                    if isinstance(evidence, plugin_api.EvidenceObservation)
                    else evidence
                ),
                external_id=result.external_id,
                metadata=result_metadata,
            )

        self._router.register(
            IngressHandlerRegistration(
                id=internal_id,
                matcher=matches,
                handler=handle,
                timeout=registration.timeout,
                owner=self._generation,
            )
        )
        self._handlers[registration.id] = internal_id

    def unregister(self, handler_id: str) -> None:
        self._ensure_active(teardown=True)
        internal_id = self._handlers.pop(handler_id, None)
        if internal_id:
            self._router.unregister(internal_id, owner=self._generation)

    async def submit(self, delivery: plugin_api.RawDelivery) -> None:
        # Stop accepting: once the generation is draining or closed, late
        # deliveries are fenced instead of entering the raw-first pipeline.
        self._ensure_active()
        device = self._devices.get(delivery.device_id)
        if device is None:
            raise ValueError(
                f"Device {delivery.device_id!r} is not assigned to plugin {self._plugin_id!r}"
            )
        await self._sink(
            RawPluginDelivery(
                generation=self._generation,
                plugin_id=self._plugin_id,
                device_id=device.id,
                area_id=device.area_id,
                received_at=delivery.received_at,
                payload=delivery.payload,
                source=delivery.source or f"plugin:{self._plugin_id}",
                media_type=delivery.media_type,
                artifact_type=delivery.artifact_type,
                metadata=dict(delivery.metadata),
            )
        )

    def status(self, handler_id: str) -> Mapping[str, object] | None:
        self._ensure_active(teardown=True)
        internal_id = self._handlers.get(handler_id)
        return self._router.status(internal_id) if internal_id else None

    def begin_shutdown(self) -> None:
        if self._closed:
            return
        if self._stopping:
            return
        self._stopping = True
        self._drain_handler_ids = self._router.handler_ids(owner=self._generation)
        self._router.fence(self._drain_handler_ids, owner=self._generation)

    async def drain(self, timeout: float) -> DrainReport:
        """Stop accepting and drain this generation's in-flight dispatches.

        First step of the stop ordering: submissions and new registrations are
        fenced, then in-flight dispatches are waited for up to ``timeout``
        before the remainder is cancelled. Returns a bounded report of the
        drained and cancelled dispatches.
        """
        if self._closed:
            return DrainReport()
        self.begin_shutdown()
        internal_ids = self._drain_handler_ids
        if not internal_ids:
            return DrainReport()
        return await self._router.drain(internal_ids, timeout, owner=self._generation)

    async def wait_for_durable_outcomes(self, deadline: float | None = None) -> bool:
        return await self._router.wait_for_owner(self._generation, deadline)

    def close(self) -> None:
        # Idempotent and cancellation-safe: close performs no awaits, so an
        # interrupted stop can always finish releasing this generation.
        if self._closed:
            return
        self._closed = True
        self._stopping = True
        handlers = self._handlers
        self._handlers = {}
        internal_ids = tuple(dict.fromkeys((*self._drain_handler_ids, *handlers.values())))
        if internal_ids:
            self._router.cancel(internal_ids, owner=self._generation)
        for internal_id in internal_ids:
            try:
                self._router.unregister(internal_id, owner=self._generation)
            except StaleGenerationError:
                # A replacement generation already owns this handler id;
                # this delayed cleanup must not touch it.
                logger.debug(
                    "Ingress handler %s was already owned by a newer plugin generation",
                    internal_id,
                )


class _ExternalMedia:
    def __init__(
        self,
        plugin_id: str,
        context: PluginContext,
        devices: tuple[plugin_api.DeviceConfig, ...],
        generation: str | None = None,
    ) -> None:
        self._plugin_id = plugin_id
        self._registry = context.media_registry
        self._device_ids = {device.id for device in devices}
        self._registered_sources: set[tuple[str, str]] = set()
        # Shared with the ingress adapter: one token per runtime start.
        # Media registrations are recorded under this owner so a delayed
        # cleanup from a replaced generation cannot remove the active
        # generation's sources (EPI-7 AC #1).
        self._generation = generation or uuid.uuid4().hex
        self._closed = False
        self._stopping = False
        self._pending: dict[tuple[str, str], CameraMedia] | None = None

    def _check_owner(self) -> None:
        if self._closed or (
            self._registry is not None
            and not self._registry.owner_active(self._generation, self._registered_sources)
        ):
            raise StaleGenerationError(
                f"Plugin {self._plugin_id!r} runtime generation is no longer active"
            )

    def register(self, source: plugin_api.MediaSource) -> None:
        if self._closed or self._stopping:
            raise StaleGenerationError(
                f"Plugin {self._plugin_id!r} runtime generation is no longer active"
            )
        if source.device_id not in self._device_ids:
            raise ValueError(
                f"Device {source.device_id!r} is not assigned to plugin {self._plugin_id!r}"
            )
        if self._registry is None:
            raise plugin_api.PluginConfigurationError("Runtime media registration is unavailable.")
        self._check_owner()
        source_name = f"external:{self._plugin_id}"
        public_info = source.video_source
        source_id = (
            f"external:{self._plugin_id}:{public_info.id}"
            if public_info
            else f"external:{self._plugin_id}:default"
        )
        if len(source_id) > 256:
            source_id = f"external:{sha256(source_id.encode()).hexdigest()[:48]}"
        video_source = VideoSourceDescriptor(
            id=source_id,
            name=public_info.name if public_info else f"{self._plugin_id} stream",
            provider=self._plugin_id,
            protocol=public_info.protocol if public_info else "rtsp",
            metadata_kind=public_info.metadata_kind if public_info else "unknown",
            width=public_info.width if public_info else None,
            height=public_info.height if public_info else None,
            frame_rate=public_info.frame_rate if public_info else None,
            codec=public_info.codec if public_info else "",
            modes=(
                tuple(
                    VideoMode(
                        width=mode.width,
                        height=mode.height,
                        frame_rates=mode.frame_rates,
                        codec=mode.codec,
                    )
                    for mode in public_info.modes
                )
                if public_info
                else ()
            ),
            default=public_info.default if public_info else True,
        )
        media = CameraMedia(
            device_id=source.device_id,
            stream_uri=source.stream_uri,
            snapshot_uri=source.snapshot_uri,
            username=source.username,
            password=source.password,
            profile_token=source.profile_token,
            source=source_name,
            video_source=video_source,
        )
        key = (source.device_id, source_id)
        if self._pending is not None:
            self._pending[key] = media
        else:
            self._registry.register(media, owner=self._generation)
            self._registered_sources.add(key)

    def begin_start(self) -> None:
        # Keep the active generation visible while plugin code can still fail.
        self._pending = {}

    def commit(self) -> None:
        pending, self._pending = self._pending, None
        if not pending or self._registry is None:
            return
        self._check_owner()
        replaced = []
        try:
            # Publication is synchronous. If a registry limit rejects a later
            # profile, restore every displaced source before yielding control.
            for key, media in pending.items():
                previous = self._registry.register(media, owner=self._generation)
                if previous is not None:
                    replaced.append(previous)
                self._registered_sources.add(key)
        except BaseException:
            self.close()
            for source, owner in replaced:
                self._registry.register(source, owner=owner)
            raise

    def unregister(self, device_id: str) -> None:
        self._check_owner()
        if self._pending is not None:
            self._pending = {k: v for k, v in self._pending.items() if k[0] != device_id}
        if self._registry is not None and any(k[0] == device_id for k in self._registered_sources):
            self._registry.unregister(
                device_id, source=f"external:{self._plugin_id}", owner=self._generation
            )
            self._registered_sources = {k for k in self._registered_sources if k[0] != device_id}

    def begin_shutdown(self) -> None:
        self._stopping = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending = None
        devices = {device_id for device_id, _ in self._registered_sources}
        self._registered_sources.clear()
        if self._registry is None:
            return
        for device_id in devices:
            self._registry.unregister(
                device_id, source=f"external:{self._plugin_id}", owner=self._generation
            )


def _public_device(value: Mapping[str, object], plugin_id: str) -> plugin_api.DeviceConfig:
    configs = value.get("configs", {})
    plugin_configuration: Mapping[str, object] = {}
    if isinstance(configs, Mapping):
        selected = configs.get(plugin_id, {})
        if hasattr(selected, "__dataclass_fields__"):
            plugin_configuration = asdict(selected)
        elif isinstance(selected, Mapping):
            plugin_configuration = selected
    return plugin_api.DeviceConfig(
        id=str(value.get("id", "")),
        name=str(value.get("name", "")),
        device_type=str(value.get("device_type", "")),
        area_id=str(value.get("area_id", "")),
        address=str(value.get("ip_address", "")),
        username=str(value.get("username", "")),
        password=str(value.get("password", "")),
        configuration=plugin_configuration,
    )


def _instance_status(value: plugin_api.InstanceStatus) -> PluginInstanceStatus:
    return PluginInstanceStatus(
        id=value.id,
        name=value.name,
        state=PluginInstanceState(value.state.value),
        messages_received=value.messages_received,
        connected_at=value.connected_at,
        last_message_at=value.last_message_at,
        error=value.error,
        summary=value.summary,
        capabilities=value.capabilities,
        details=dict(value.details),
    )


class ExternalManagedPlugin(ManagedPlugin):
    def __init__(
        self,
        manifest: ExternalPluginManifest,
        configured: ExternalPluginConfig,
        context: PluginContext,
    ) -> None:
        available = {
            str(device.get("id")): device
            for device in context.configured_devices
            if device.get("enabled", True)
        }
        missing = [device_id for device_id in configured.device_ids if device_id not in available]
        if missing:
            raise plugin_api.PluginConfigurationError(
                "Configured Device IDs are missing or disabled: " + ", ".join(missing)
            )
        devices = tuple(
            _public_device(available[device_id], manifest.id) for device_id in configured.device_ids
        )
        if manifest.kind == "device" and not devices:
            raise plugin_api.PluginConfigurationError(
                "A device plugin requires at least one device_id."
            )
        self._manifest = manifest
        # Core-owned bound for the drain step of the stop/reload ordering,
        # configured per plugin in episode.json (ExternalPluginConfig).
        self._drain_timeout = configured.drain_timeout
        # One generation token per runtime start, shared by both adapters and
        # carried into every registration they make (EPI-7 AC #1).
        self._generation = uuid.uuid4().hex
        self._module_name: str | None = None
        self._shutdown_deadline: float | None = None
        self._shutdown_cleanup_reserve = 0.0
        self._shutdown_degraded = False
        self._ingress = _ExternalIngress(
            manifest.id, manifest.kind, context, devices, generation=self._generation
        )
        self._media = _ExternalMedia(manifest.id, context, devices, generation=self._generation)
        self._media.begin_start()
        try:
            factory, module_name = _load_entrypoint(manifest, generation=self._generation)
            self._module_name = module_name
            self._plugin = factory(
                plugin_api.PluginContext(
                    plugin_id=manifest.id,
                    plugin_dir=manifest.root,
                    settings=configured.settings,
                    devices=devices,
                    ingress=self._ingress,
                    media=self._media,
                )
            )
            for method in ("status", "start", "stop"):
                if not callable(getattr(self._plugin, method, None)):
                    raise plugin_api.PluginConfigurationError(
                        f"Plugin does not implement required {method}()."
                    )
        except BaseException as error:
            # Manifest/import/factory failures release every resource and
            # module this generation touched, so a retry loads fresh code.
            self._release_generation()
            if isinstance(error, SystemExit):
                raise RuntimeError("Plugin attempted to terminate the Episode process") from error
            raise

    def _release_generation(self) -> None:
        """Fence the generation, release its resources, and purge its modules.

        Idempotent: every release step is safe to repeat and never touches
        another generation's registrations, media, or diagnostics.
        """
        self._ingress.close()
        self._media.close()
        _purge_generation_modules(self._module_name)
        self._module_name = None

    def status(self) -> PluginStatus:
        try:
            value = self._plugin.status()
        except SystemExit as error:
            raise RuntimeError("Plugin attempted to terminate the Episode process") from error
        if not isinstance(value, plugin_api.PluginStatus):
            raise TypeError("Plugin status() must return episode.plugin_api.PluginStatus")
        return PluginStatus(
            id=self._manifest.id,
            name=self._manifest.name,
            kind=self._manifest.kind,
            state=PluginState(value.state.value),
            version=self._manifest.version,
            error=value.error,
            summary=value.summary,
            instances=tuple(_instance_status(instance) for instance in value.instances),
            metrics=dict(value.metrics),
        )

    async def start(self) -> None:
        try:
            await self._plugin.start()
            self._media.commit()
        except BaseException as error:
            # Roll back partial acquisition: fence the adapters, release any
            # resources acquired before the failure, and purge this
            # generation's modules so a retry loads fresh code.
            self._release_generation()
            if isinstance(error, SystemExit):
                raise RuntimeError("Plugin attempted to terminate the Episode process") from error
            raise

    def set_shutdown_budget(self, deadline: float, cleanup_reserve: float) -> None:
        """Set the manager-wide deadline used by the next stop operation."""
        # Setting the budget and fencing admissions must be one synchronous
        # operation, before the manager schedules the asynchronous stop.
        self._ingress.begin_shutdown()
        self._media.begin_shutdown()
        self._shutdown_deadline = deadline
        self._shutdown_cleanup_reserve = max(0.0, cleanup_reserve)

    @property
    def shutdown_degraded(self) -> bool:
        return self._shutdown_degraded

    def _remaining_drain_budget(self) -> float:
        if self._shutdown_deadline is None:
            return self._drain_timeout
        remaining = self._shutdown_deadline - asyncio.get_running_loop().time()
        return min(self._drain_timeout, max(0.0, remaining - self._shutdown_cleanup_reserve))

    async def stop(self) -> None:
        # Stop/reload ordering (EPI-7 AC #3): the plugin stops producing,
        # in-flight dispatches drain to a bounded deadline, the remainder is
        # cancelled, and only then are resources and modules released.
        # Fence all new admissions before allowing plugin teardown to run.
        # The captured handler ids keep already admitted work drainable even
        # when the plugin's stop hook unregisters its handlers.
        self._ingress.begin_shutdown()
        self._media.begin_shutdown()
        try:
            try:
                stop_operation = self._plugin.stop()
                if self._shutdown_deadline is None:
                    await stop_operation
                else:
                    remaining = self._shutdown_deadline - asyncio.get_running_loop().time()
                    hook_budget = max(0.0, remaining - self._shutdown_cleanup_reserve)
                    if hook_budget <= 0:
                        stop_operation.close()
                        self._shutdown_degraded = True
                    else:
                        await asyncio.wait_for(stop_operation, timeout=hook_budget)
            except SystemExit as error:
                self._shutdown_degraded = True
                raise RuntimeError("Plugin attempted to terminate the Episode process") from error
            except TimeoutError:
                self._shutdown_degraded = True
                logger.warning(
                    "Plugin %s stop hook exceeded its shutdown budget", self._manifest.id
                )
            except BaseException:
                self._shutdown_degraded = True
                raise
        finally:
            await self._drain_and_release()

    async def _drain_and_release(self) -> None:
        try:
            drain_timeout = self._remaining_drain_budget()
            if drain_timeout > 0:
                await self._ingress.drain(timeout=drain_timeout)
        except asyncio.CancelledError:
            # An interrupted stop still finishes releasing this generation;
            # router.drain already fenced the in-flight dispatches.
            self._shutdown_degraded = True
            self._release_generation()
            raise
        except Exception:
            self._shutdown_degraded = True
            logger.warning(
                "Plugin %s drain failed during stop; releasing its resources",
                self._manifest.id,
                exc_info=True,
            )
        try:
            self._release_generation()
            settled = await self._ingress.wait_for_durable_outcomes(self._shutdown_deadline)
            if not settled:
                self._shutdown_degraded = True
                logger.error(
                    "Plugin %s shutdown could not confirm durable ingress outcomes "
                    "within its cleanup reserve; unsafe replacement is blocked",
                    self._manifest.id,
                )
        except asyncio.CancelledError:
            self._shutdown_degraded = True
            self._release_generation()
            raise
