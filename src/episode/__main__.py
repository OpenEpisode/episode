from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles

from episode import __version__
from episode.actions.snapshot import SnapshotEngine
from episode.api.routes import create_api
from episode.api.runtime import OperationalView
from episode.api.thumbnails import ThumbnailCache
from episode.capture_profiles import CaptureProfileService
from episode.config import EpisodeConfig, load_config
from episode.connectors.base import ManagedConnector
from episode.connectors.event_api import EventAPIConnector
from episode.connectors.ftp import FTPConnector
from episode.connectors.http_ingress import HTTPIngressConnector
from episode.engine.bus import EventBus
from episode.engine.engine import EpisodeEngine
from episode.ingestion.router import IngressRouter
from episode.ingestion.service import IngestionService
from episode.inventory import DeviceValidationService, InventoryService
from episode.lifecycle import Lifecycle
from episode.media import MediaRegistry
from episode.media.previews import CurrentViewService
from episode.media.timelapse import TimelapseService
from episode.notifications import EpisodeStartedWebhookSettingsService
from episode.plugins import PluginContext, PluginManager, builtin_plugin_registry
from episode.plugins.api import register_plugins_api
from episode.plugins.deliveries import RawPluginDeliveryStore
from episode.plugins.external import discover_external_plugins, external_plugin_catalog
from episode.recording.engine import RecordingEngine
from episode.retention import RetentionService
from episode.storage.repository import Repository
from episode.storage.usage import StorageUsage

logger = logging.getLogger(__name__)


class Application:
    def __init__(self, config: EpisodeConfig):
        self._config = config
        self._plugin_reload_lock = asyncio.Lock()
        self._lifecycle = Lifecycle()
        self._bus = EventBus()
        self._repo = Repository(config)
        self._episode_lifecycle_lock = asyncio.Lock()
        self._capture_profiles = CaptureProfileService(self._repo)
        self._engine = EpisodeEngine(
            self._repo,
            self._bus,
            config.episode_timeout,
            capture_profiles=self._capture_profiles,
            lifecycle_lock=self._episode_lifecycle_lock,
        )
        self._ingress_router = IngressRouter()
        self._ingestion = IngestionService(
            config.data_dir,
            self._repo,
            self._engine,
            self._ingress_router,
        )
        self._raw_plugin_deliveries = RawPluginDeliveryStore(self._ingestion)
        self._media = MediaRegistry()
        self._timelapses = TimelapseService(self._repo, config.data_dir)
        self._recorder = RecordingEngine(
            self._repo,
            self._bus,
            config.data_dir,
            fragment_seconds=config.actions.recording.fragment_seconds,
            episode_timeout_seconds=config.episode_timeout,
            media=self._media,
            lifecycle_lock=self._episode_lifecycle_lock,
        )
        self._engine.set_finalizer(self._recorder.finalize_episode)
        self._recorder.set_evidence_sink(self._engine.ingest_recording_evidence)
        self._thumbnails = ThumbnailCache(Path(config.data_dir) / "cache" / "thumbnails")
        self._storage_usage = StorageUsage(config.data_dir)
        self._retention = RetentionService(
            self._repo,
            config.data_dir,
            self._thumbnails,
            active_paths=self._recorder.active_file_paths,
            storage_usage=self._storage_usage,
        )
        self._snapshotter = SnapshotEngine(
            self._bus,
            self._media,
            config.data_dir,
            enabled=config.actions.snapshot.enabled,
            event_types=config.actions.snapshot.event_types,
        )
        self._current_views = CurrentViewService(self._media, self._recorder)
        self._episode_started_webhook = EpisodeStartedWebhookSettingsService(
            self._repo,
            self._bus,
        )
        self._configured_connector_types = {
            connector.type for connector in config.connectors if connector.enabled
        }
        self._plugin_registry = builtin_plugin_registry()
        for registration in discover_external_plugins(
            Path(config.plugins_dir),
            config.plugins,
        ):
            try:
                self._plugin_registry.register(registration)
            except ValueError as error:
                logger.warning("External plugin %s was not registered: %s", registration.id, error)
        self._plugins = PluginManager((), self._plugin_context(()))
        self._inventory = InventoryService(
            self._repo,
            on_device_configuration_changed=self.reconcile_configured_plugins,
        )
        self._connectors: list[ManagedConnector] = []
        self._operations = OperationalView(
            version=__version__,
            engine_status=self._engine.status,
            recorder_status=self._recorder.status,
            snapshot_status=self._snapshotter.status,
            retention_status=self._retention.status,
            connector_statuses=lambda: [connector.status() for connector in self._connectors],
            plugin_statuses=self._plugins.statuses,
            snapshots_enabled=config.actions.snapshot.enabled,
            snapshot_event_types=config.actions.snapshot.event_types,
        )
        self._validation = DeviceValidationService(
            runtime_integrations=lambda device: self._operations.device_detail(device)[
                "integrations"
            ],
            integration_validators=self._plugin_registry.validators(),
            integration_registrations=self._plugin_registry.device_integrations(),
            catalog_entries=external_plugin_catalog(Path(config.plugins_dir)),
        )
        self._fastapi_app = create_api(
            self._repo,
            config.data_dir,
            config.snapshot_window,
            self._timelapses,
            operations=self._operations,
            inventory=self._inventory,
            validator=self._validation,
            current_views=self._current_views,
            thumbnail_cache=self._thumbnails,
            retention=self._retention,
            storage_usage=self._storage_usage,
            recorder=self._recorder,
            engine=self._engine,
            capture_profiles=self._capture_profiles,
            episode_started_webhook=self._episode_started_webhook,
            media=self._media,
        )
        register_plugins_api(self._fastapi_app, self._plugins)

    async def start(self):
        logging.basicConfig(
            level=getattr(logging, self._config.log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        logging.getLogger("aiosqlite").setLevel(logging.WARNING)
        logging.getLogger("pyftpdlib").setLevel(logging.WARNING)

        startup_started = time.monotonic()
        previous_phase_completed = startup_started

        def log_startup_phase(phase: str) -> None:
            nonlocal previous_phase_completed
            completed_at = time.monotonic()
            logger.info(
                "Startup phase complete: %s (%.2fs; %.2fs total)",
                phase,
                completed_at - previous_phase_completed,
                completed_at - startup_started,
            )
            previous_phase_completed = completed_at

        logger.info("Starting Episode (version %s)...", __version__)

        logger.info("Initializing storage...")
        await self._lifecycle.start(
            "Storage",
            self._repo.initialize,
            self._repo.close,
        )
        log_startup_phase("storage")

        logger.info("Loading persistent Area and Device inventory...")
        configured_devices = await self._inventory.configured_devices()
        configured_device_types = {
            config_type
            for device in configured_devices
            for config_type in device.get("configs", {})
        }
        self._plugins.configure(
            self._plugin_registry.for_configuration(
                configured_device_types,
                self._configured_connector_types,
            ),
            self._plugin_context(configured_devices),
        )
        log_startup_phase("inventory")

        logger.info("Starting Episode Engine...")
        await self._lifecycle.start(
            "Episode Engine",
            lambda: self._engine.start(defer_finalization=True),
            self._engine.stop,
        )
        log_startup_phase("episode engine")

        logger.info("Starting media services...")
        await self._lifecycle.start(
            "Timelapse service",
            self._timelapses.start,
            self._timelapses.stop,
        )
        log_startup_phase("media services")

        logger.info("Starting Recording Engine...")
        await self._lifecycle.start(
            "Recording Engine",
            self._recorder.start,
            self._recorder.stop,
        )
        await self._recorder.recover_interrupted_recordings()
        await self._engine.complete_finalizing_episodes()
        log_startup_phase("recording recovery")

        logger.info("Loading Episode-started webhook settings from SQLite...")
        await self._lifecycle.start(
            "Episode-started webhook",
            self._episode_started_webhook.start,
            self._episode_started_webhook.stop,
        )
        log_startup_phase("webhook settings")

        await self._lifecycle.start(
            "Storage usage",
            self._storage_usage.start,
            self._storage_usage.stop,
        )
        log_startup_phase("storage usage scheduling")

        logger.info("Starting visual Evidence retention...")
        await self._lifecycle.start(
            "Visual Evidence retention",
            self._retention.start,
            self._retention.stop,
        )
        log_startup_phase("retention scheduling")

        if self._config.actions.snapshot.enabled or self._config.actions.snapshot.event_types:
            logger.info("Starting Snapshot Engine...")
            await self._lifecycle.start(
                "Snapshot Engine",
                self._snapshotter.start,
                self._snapshotter.stop,
            )
            log_startup_phase("snapshot engine")
        else:
            logger.info("Snapshot action disabled by policy")
            log_startup_phase("snapshot engine disabled")

        logger.info("Starting configured plugins...")
        await self._lifecycle.start(
            "Plugin manager",
            self._plugins.start,
            self._plugins.stop,
        )
        log_startup_phase("plugins")

        logger.info("Resuming capture for persisted active Episodes...")
        await self._recorder.resume_active_episodes()
        log_startup_phase("active capture resume")

        logger.info("Starting connectors...")

        # System-level connectors come from the config directly
        for conn_cfg in self._config.connectors:
            if not conn_cfg.enabled:
                continue
            conn = self._build_connector(conn_cfg)
            if conn:
                if isinstance(conn, (EventAPIConnector, HTTPIngressConnector)):
                    conn.mount(self._fastapi_app)
                self._connectors.append(conn)
                await self._lifecycle.start(
                    f"Connector {conn.name}",
                    conn.start,
                    conn.stop,
                )
        log_startup_phase("connectors")

        # Mount static UI last so connector routes take precedence
        ui_dir = Path(__file__).resolve().parent / "ui"
        if ui_dir.is_dir():
            self._fastapi_app.mount("/", StaticFiles(directory=str(ui_dir), html=True), name="ui")

        logger.info(
            "Startup ready in %.2fs; starting API on %s:%s...",
            time.monotonic() - startup_started,
            self._config.api_host,
            self._config.api_port,
        )
        uv_level = self._config.log_level.lower() if os.environ.get("DEBUG") == "1" else "warning"
        cfg = uvicorn.Config(
            app=self._fastapi_app,
            host=self._config.api_host,
            port=self._config.api_port,
            log_level=uv_level,
        )
        self._server = uvicorn.Server(cfg)
        await self._server.serve()

    async def shutdown(self):
        logger.info("Shutting down...")
        await self._lifecycle.shutdown()

    async def reconcile_configured_plugins(self, device_id: str) -> None:
        async with self._plugin_reload_lock:
            configured_devices = await self._inventory.configured_devices()
            configured_device_types = {
                config_type
                for device in configured_devices
                for config_type in device.get("configs", {})
            }
            await self._plugins.reconcile(
                self._plugin_registry.for_configuration(
                    configured_device_types,
                    self._configured_connector_types,
                ),
                self._plugin_context(configured_devices),
                changed_device_id=device_id,
            )

    def _plugin_context(self, configured_devices) -> PluginContext:
        return PluginContext(
            plugins_dir=Path(self._config.plugins_dir),
            configured_devices=tuple(configured_devices),
            raw_delivery_sink=self._raw_plugin_deliveries,
            ingress_router=self._ingress_router,
            media_registry=self._media,
            device_update_sink=self._repo.apply_device_discovery,
        )

    def _build_connector(self, cfg):
        t = cfg.type
        if t == "alarm_server":
            return HTTPIngressConnector(
                cfg.settings.get("name", t),
                self._ingestion,
                cfg.settings,
                self._config.api_port,
                connector_type=t,
            )
        if t == "event_api":
            return EventAPIConnector(
                cfg.settings.get("name", "Event API"),
                self._ingestion,
                self._ingress_router,
                cfg.settings,
                self._config.api_port,
            )
        if t == "ftp":
            return FTPConnector(
                cfg.settings.get("name", t), self._ingestion, cfg.settings, self._config
            )
        logger.warning("Unknown connector type: %s", t)
        return None


def create_app(config: EpisodeConfig | None = None) -> Application:
    if config is None:
        config = load_config()
    return Application(config)


async def run_application() -> None:
    app = Application(load_config())
    try:
        await app.start()
    finally:
        await app.shutdown()


def main():
    try:
        asyncio.run(run_application())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
