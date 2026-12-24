"""Generation fencing for runtime lifecycle operations.

Every plugin runtime generation owns an opaque token. Core registries
(ingress handlers, media sources) record which generation owns each
registration, and lifecycle mutations may only be performed by the owning
generation. A stopped or replaced generation that attempts a mutation —
directly or through delayed cleanup — receives a :class:`StaleGenerationError`
instead of silently touching the active generation's resources.

The error is a plain ``RuntimeError`` subclass so that plugin code, which may
only import ``episode.plugin_api``, can still contain it with a broad handler.
"""

from __future__ import annotations


class StaleGenerationError(RuntimeError):
    """Raised when a stopped or replaced generation attempts a lifecycle mutation."""
