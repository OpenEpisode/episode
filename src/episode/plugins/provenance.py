"""Authoritative routing and provenance fields for plugin deliveries.

Core-owned metadata keys identify *which* plugin produced a delivery and *which*
Device it belongs to. Caller-supplied metadata must never impersonate another
plugin or Device or redirect routing decisions. This module holds the single
authoritative list of reserved keys and the documented collision policy.

Collision policy (EPI-5, roadmap lineage PLUG-01):

* Delivery admission (``merge_delivery_metadata``): raw-first preservation
  requires that every admitted delivery crosses the durable boundary before a
  handler interprets it, so a colliding delivery is never dropped. Instead the
  core-owned values stay authoritative, the rejected caller values are nested
  verbatim under ``vendor_conflicts.<key>`` for audit, and the rejection is
  flagged with ``provenance_rejected_keys``. This is the *separate* half of
  the documented reject-or-separate policy.
* Handler results (``merge_result_metadata`` and ``plugin_source``): the
  envelope is already durable when a handler result is interpreted, so a
  colliding or impersonating result is *rejected* with
  ``ReservedKeyCollisionError``/``MalformedIngressHandlerResultError``. The
  original input remains preserved in the stored envelope.

Routing and matching only ever read *top-level* core-owned keys. That is the
whole authority surface: a reserved key nested inside a caller value (for
example ``{"payload": {"plugin_id": "victim"}}``) is inert data, because no
core code path descends into caller metadata to resolve routing, Device, or
provenance identity. Core owns the vendor and audit containers. At delivery
admission, callers can supply a top-level ``vendor`` value and the core
stores it under the authoritative plugin ID.

Vendor metadata belongs in the explicit untrusted ``vendor`` namespace, nested
per plugin under ``vendor.<plugin_id>`` so one plugin cannot overwrite another
plugin's vendor block. Nothing in core reads it for routing, matching, or
provenance projection.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

logger = logging.getLogger(__name__)

#: Core-owned metadata keys that caller metadata can never override.
RESERVED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "plugin_id",
        "device_id",
        "area_id",
        "source",
        "transport",
        "external_plugin",
        # Namespace keys themselves are reserved so callers cannot smuggle
        # values through the audit or vendor containers.
        "vendor",
        "vendor_conflicts",
        "provenance_rejected_keys",
    }
)

#: Subset enforced on Event/Evidence observation metadata. ``source`` and
#: ``transport`` are free-form presentation there; they only shadow core
#: provenance at delivery and result merge boundaries, where the full set
#: applies.
RESERVED_OBSERVATION_KEYS: frozenset[str] = RESERVED_METADATA_KEYS - {"source", "transport"}

#: Explicit untrusted namespace for vendor metadata. Nothing in core reads it
#: for routing, matching, or provenance decisions.
VENDOR_NAMESPACE = "vendor"

#: Audit container holding rejected caller values verbatim.
CONFLICT_NAMESPACE = "vendor_conflicts"

#: Marker recording which reserved keys were rejected during a merge.
REJECTED_KEYS_MARKER = "provenance_rejected_keys"


class ReservedKeyCollisionError(ValueError):
    """A plugin result tried to override a core-owned routing/provenance key."""

    def __init__(self, plugin_id: str, keys: tuple[str, ...]):
        self.plugin_id = plugin_id
        self.keys = keys
        super().__init__(
            f"Plugin {plugin_id!r} supplied reserved provenance keys "
            f"{sorted(keys)!r}; core-owned values are authoritative."
        )


def detect_collisions(
    metadata: Mapping[str, object],
    reserved: frozenset[str] = RESERVED_METADATA_KEYS,
) -> tuple[str, ...]:
    """Return sorted reserved keys that caller metadata tried to set."""
    return tuple(sorted(key for key in metadata if key in reserved))


def merge_delivery_metadata(
    *,
    plugin_id: str,
    device_id: str,
    metadata: Mapping[str, object],
) -> dict[str, object]:
    """Build authoritative delivery metadata under the separate policy.

    Core-owned ``plugin_id``/``device_id`` are always authoritative. Reserved
    keys supplied by the caller are rejected, with ``vendor`` as the supported
    caller metadata exception. Other rejected values are nested verbatim under
    ``vendor_conflicts.<key>`` so the input stays auditable, and the rejection
    is flagged with ``provenance_rejected_keys``.

    Caller ``vendor`` metadata is kept, nested under ``vendor.<plugin_id>``.
    ``area_id`` is deliberately not copied here: the core carries Area identity
    as a first-class delivery/envelope field, and the key stays reserved so a
    caller cannot invent one.
    """
    # Delivery admission accepts ``vendor`` as input to the plugin namespace.
    conflicts = detect_collisions(metadata, RESERVED_METADATA_KEYS - {VENDOR_NAMESPACE})
    merged: dict[str, object] = {
        key: value for key, value in metadata.items() if key not in RESERVED_METADATA_KEYS
    }
    if conflicts:
        logger.warning(
            "Rejected reserved provenance keys %s from plugin %r; values preserved under %r.",
            conflicts,
            plugin_id,
            CONFLICT_NAMESPACE,
        )
        merged[CONFLICT_NAMESPACE] = {key: metadata[key] for key in conflicts}
        merged[REJECTED_KEYS_MARKER] = list(conflicts)
    if VENDOR_NAMESPACE in metadata:
        caller_vendor = metadata[VENDOR_NAMESPACE]
        merged[VENDOR_NAMESPACE] = {
            plugin_id: dict(caller_vendor) if isinstance(caller_vendor, Mapping) else caller_vendor
        }
    merged["plugin_id"] = plugin_id
    merged["device_id"] = device_id
    return merged


def merge_result_metadata(plugin_id: str, metadata: Mapping[str, object]) -> dict[str, object]:
    """Build authoritative handler-result metadata under the reject policy.

    The envelope is already durable when results are interpreted, so a
    reserved-key collision is rejected outright with a structured error.
    """
    conflicts = detect_collisions(metadata)
    if conflicts:
        raise ReservedKeyCollisionError(plugin_id, conflicts)
    merged: dict[str, object] = dict(metadata)
    merged["external_plugin"] = plugin_id
    return merged


def plugin_source(plugin_id: str) -> str:
    """The one source identity a plugin is allowed to claim."""
    return f"plugin:{plugin_id}"


def authoritative_source(plugin_id: str, requested: str) -> str:
    """Resolve a plugin-claimed source label to its authoritative identity.

    An empty claim falls back to the plugin's own source. A claim inside the
    ``plugin:`` namespace that is not this plugin's own identity is rejected:
    it would let the plugin impersonate another plugin. The namespace test is
    whitespace- and case-insensitive, so ``Plugin:other`` and `` plugin:other``
    cannot slip past an exact-prefix check. Non-namespaced vendor labels remain
    allowed; routing and provenance never depend on the label.
    """
    own = plugin_source(plugin_id)
    if not requested:
        return own
    if requested.strip().lower().startswith("plugin:") and requested != own:
        raise ReservedKeyCollisionError(plugin_id, ("source",))
    return requested
