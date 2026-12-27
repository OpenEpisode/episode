from __future__ import annotations

from episode.ingestion.models import IngressDelivery
from episode.ingestion.service import IngestionService
from episode.plugins.models import RawPluginDelivery
from episode.plugins.provenance import merge_delivery_metadata


class RawPluginDeliveryStore:
    """Adapt plugin callback buffers to the core raw-first ingress boundary.

    Core-owned routing and provenance keys are authoritative: caller metadata
    can never override ``plugin_id``/``device_id``. Reserved keys supplied by
    the caller are rejected and their original values preserved verbatim under
    ``vendor_conflicts`` for audit (see ``episode.plugins.provenance``).
    """

    def __init__(self, ingestion: IngestionService):
        self._ingestion = ingestion

    async def __call__(self, delivery: RawPluginDelivery) -> None:
        await self._ingestion.accept(
            IngressDelivery(
                generation=delivery.generation,
                source=delivery.source or f"plugin:{delivery.plugin_id}",
                transport="plugin",
                received_at=delivery.received_at,
                payload=delivery.payload,
                media_type=delivery.media_type,
                artifact_type=delivery.artifact_type,
                device_id=delivery.device_id,
                area_id=delivery.area_id,
                metadata=merge_delivery_metadata(
                    plugin_id=delivery.plugin_id,
                    device_id=delivery.device_id,
                    metadata=delivery.metadata,
                ),
            )
        )
