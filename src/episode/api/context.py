from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from episode.api.projections import public_event
from episode.api.runtime import OperationalView
from episode.api.schemas import EventResponse
from episode.api.thumbnails import ThumbnailCache
from episode.capture_profiles import CaptureProfileService
from episode.inventory import DeviceValidationService, InventoryService
from episode.media.previews import CurrentViewService
from episode.media.timelapse import TimelapseService
from episode.notifications import EpisodeStartedWebhookSettingsService
from episode.retention import RetentionService
from episode.storage.usage import StorageUsage

if TYPE_CHECKING:
    from episode.engine.engine import EpisodeEngine


@dataclass(slots=True)
class ApiContext:
    """Explicit application services available to HTTP route groups."""

    repository: Any
    data_dir: str = ""
    snapshot_window: int = 1
    timelapses: TimelapseService | None = None
    operations: OperationalView | None = None
    inventory: InventoryService | None = None
    validator: DeviceValidationService | None = None
    current_views: CurrentViewService | None = None
    thumbnails: ThumbnailCache | None = None
    retention: RetentionService | None = None
    storage_usage: StorageUsage | None = None
    recorder: Any | None = None
    engine: EpisodeEngine | None = None
    capture_profiles: CaptureProfileService | None = None
    episode_started_webhook: EpisodeStartedWebhookSettingsService | None = None
    media: Any | None = None

    def __post_init__(self) -> None:
        if self.timelapses is None:
            self.timelapses = TimelapseService(self.repository, self.data_dir)
        if self.storage_usage is None:
            self.storage_usage = StorageUsage(self.data_dir)

    def public_integrations(self) -> list[dict]:
        return self.operations.integrations(detailed=False) if self.operations else []

    async def public_event(self, event, integrations: list[dict] | None = None) -> EventResponse:
        event_id = event.get("id") if isinstance(event, dict) else event.id
        receipts = await self.repository.list_ingestion_receipts(event_id=event_id)
        return public_event(
            event,
            receipts,
            self.public_integrations() if integrations is None else integrations,
        )

    async def public_events(self, events) -> list[EventResponse]:
        integrations = self.public_integrations()
        receipts = await self.repository.list_ingestion_receipts_for_events(
            [event.get("id") if isinstance(event, dict) else event.id for event in events]
        )
        return [
            public_event(
                event,
                receipts.get(event.get("id") if isinstance(event, dict) else event.id, []),
                integrations,
            )
            for event in events
        ]
