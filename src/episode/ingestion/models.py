from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

from episode.domain.models import ReceiptStatus


def _immutable_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType(dict(value))


@dataclass(frozen=True)
class IngressDelivery:
    source: str
    transport: str
    received_at: datetime
    payload: bytes
    media_type: str = "application/octet-stream"
    artifact_type: str = "event_payload"
    device_id: str = ""
    area_id: str = ""
    original_filename: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    # Process-local routing authority. Never copied into public or durable metadata.
    generation: object | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", bytes(self.payload))
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


@dataclass(frozen=True)
class FileIngressDelivery:
    """A file received by a transport and awaiting durable preservation."""

    source: str
    transport: str
    received_at: datetime
    file_path: Path
    media_type: str = "application/octet-stream"
    artifact_type: str = "uploaded_file"
    device_id: str = ""
    area_id: str = ""
    original_filename: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "file_path", Path(self.file_path))
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


@dataclass(frozen=True)
class StoredIngressEnvelope:
    receipt_id: str
    artifact_id: str
    source: str
    transport: str
    received_at: datetime
    payload: bytes
    media_type: str
    byte_size: int = 0
    sha256: str = ""
    sealed: bool = False
    device_id: str = ""
    area_id: str = ""
    original_filename: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", bytes(self.payload))
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


@dataclass(frozen=True)
class EventObservation:
    timestamp: datetime
    event_type: str
    event_state: str
    source: str
    device_id: str = ""
    area_id: str = ""
    device_ip: str = ""
    dedup_key: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


@dataclass(frozen=True)
class EvidenceObservation:
    timestamp: datetime
    evidence_type: str
    source: str
    mime_type: str
    device_id: str = ""
    area_id: str = ""
    device_ip: str = ""
    original_filename: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


@dataclass(frozen=True)
class IngressHandlerResult:
    claimed: bool = False
    status: ReceiptStatus | str = ReceiptStatus.ACCEPTED
    event: EventObservation | None = None
    evidence: EvidenceObservation | None = None
    external_id: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            status = ReceiptStatus(self.status)
        except (TypeError, ValueError):
            pass
        else:
            object.__setattr__(self, "status", status)
        object.__setattr__(self, "metadata", _immutable_mapping(self.metadata))


class MalformedIngressHandlerResultError(ValueError):
    """Marks a plugin result that cannot be safely interpreted."""


def is_valid_ingress_handler_result(result: object) -> bool:
    """Check that a handler result follows the core ingress contract."""
    if not isinstance(result, IngressHandlerResult):
        return False
    if not isinstance(result.claimed, bool):
        return False
    try:
        status = ReceiptStatus(result.status)
    except (TypeError, ValueError):
        return False
    if result.event is not None and not isinstance(result.event, EventObservation):
        return False
    if result.evidence is not None and not isinstance(result.evidence, EvidenceObservation):
        return False
    has_observation = result.event is not None or result.evidence is not None
    if result.event is not None and result.evidence is not None:
        return False
    if not result.claimed and (has_observation or status is not ReceiptStatus.ACCEPTED):
        return False
    if result.claimed and status is not ReceiptStatus.ACCEPTED and has_observation:
        return False
    return True
