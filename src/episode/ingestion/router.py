from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from episode.fencing import StaleGenerationError
from episode.ingestion.models import (
    IngressHandlerResult,
    MalformedIngressHandlerResultError,
    StoredIngressEnvelope,
    is_valid_ingress_handler_result,
)

logger = logging.getLogger(__name__)

IngressMatcher = Callable[[StoredIngressEnvelope], bool]
IngressHandler = Callable[[StoredIngressEnvelope], Awaitable[IngressHandlerResult]]

#: Bounded history of retired handler diagnostics, keyed by handler id.
#: Handler ids are deterministic and reused on reload, so retired history is
#: kept per id instead of destroyed by a replacement registration; the oldest
#: entries are evicted first once this bound is exceeded.
MAX_RETIRED_HANDLER_METRICS = 128


@dataclass(frozen=True)
class IngressHandlerRegistration:
    id: str
    handler: IngressHandler
    matcher: IngressMatcher
    timeout: float = 5.0
    # Optional ownership token (for example a plugin runtime generation id).
    # When set, only the owning generation may unregister the registration;
    # a stale generation's removal attempt raises StaleGenerationError and
    # leaves the active registration untouched.
    owner: object | None = None

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("Ingress handler id is required")
        if self.timeout <= 0:
            raise ValueError("Ingress handler timeout must be greater than zero")


@dataclass(frozen=True)
class IngressDispatchResult:
    handler_id: str
    state: str
    result: IngressHandlerResult | None = None
    error: str | None = None


@dataclass
class _HandlerMetrics:
    deliveries: int = 0
    claimed: int = 0
    failures: int = 0
    timeouts: int = 0
    # Delivery lifecycle counters (EPI-7): queued deliveries dispatched to the
    # handler, in-flight dispatches completed during a drain window,
    # dispatches cancelled at the drain deadline, deliveries matched but not
    # invoked because the generation already stopped, and late completions
    # recorded after retirement whose results are never applied.
    queued: int = 0
    drained: int = 0
    cancelled: int = 0
    rejected: int = 0
    stale: int = 0
    last_delivery_at: datetime | None = None
    last_error: str | None = None
    retired_at: datetime | None = None


class _HandlerEntry:
    """One handler registration paired with its metrics owner.

    Dispatch snapshots entries (registration + metrics together) before any
    await, so a concurrent unregister or reload can never produce a lookup
    error or attribute counters to a different registration.
    """

    def __init__(
        self,
        registration: IngressHandlerRegistration,
        metrics: _HandlerMetrics | None = None,
    ) -> None:
        self.registration = registration
        self.metrics = metrics if metrics is not None else _HandlerMetrics()
        self.retired = False


@dataclass(frozen=True)
class DrainReport:
    """Outcome of one drain window: completions waited for, and cancellations."""

    drained: int = 0
    cancelled: int = 0


class IngressRouter:
    """Dispatch preserved deliveries to explicitly registered ingress handlers."""

    def __init__(self) -> None:
        self._entries: dict[str, _HandlerEntry] = {}
        # Retired history per handler id, oldest generation first. A reload
        # re-registers the same deterministic id, so retiring must never
        # discard the previous generation's counters (EPI-7 AC #6).
        self._retired: dict[str, list[_HandlerEntry]] = {}
        self._inflight: dict[str, set[tuple[asyncio.Task, _HandlerEntry]]] = {}

    def register(self, registration: IngressHandlerRegistration) -> None:
        if registration.id in self._entries:
            raise ValueError(f"Ingress handler {registration.id!r} is already registered")
        self._entries[registration.id] = _HandlerEntry(registration)

    def unregister(self, handler_id: str, *, owner: object | None = None) -> None:
        entry = self._entries.get(handler_id)
        if entry is None:
            return
        registration_owner = entry.registration.owner
        if owner is not None and registration_owner is not None and registration_owner is not owner:
            # A delayed cleanup from a replaced generation must never remove
            # the active generation's registration.
            raise StaleGenerationError(
                f"Ingress handler {handler_id!r} is owned by a different plugin generation"
            )
        del self._entries[handler_id]
        entry.retired = True
        entry.metrics.retired_at = datetime.now(tz=timezone.utc)
        self._retired.setdefault(handler_id, []).append(entry)
        self._trim_retired()

    def _trim_retired(self) -> None:
        # Evict the oldest retired entries (per-id history is chronological)
        # until the bounded history fits again.
        total = sum(len(history) for history in self._retired.values())
        while total > MAX_RETIRED_HANDLER_METRICS:
            oldest_id = next(handler_id for handler_id, history in self._retired.items() if history)
            self._retired[oldest_id].pop(0)
            total -= 1
            if not self._retired[oldest_id]:
                del self._retired[oldest_id]

    async def dispatch(self, envelope: StoredIngressEnvelope) -> tuple[IngressDispatchResult, ...]:
        # Snapshot registrations before any await so concurrent
        # unregister/reload cannot mutate the dict mid-iteration or orphan a
        # metrics lookup (EPI-7 AC #2).
        entries = tuple(self._entries.values())
        matched: list[_HandlerEntry] = []
        results: list[IngressDispatchResult] = []
        for entry in entries:
            try:
                if entry.registration.matcher(envelope):
                    matched.append(entry)
            except (Exception, SystemExit):
                logger.exception(
                    "Ingress matcher %s failed for receipt %s",
                    entry.registration.id,
                    envelope.receipt_id,
                )
                entry.metrics.failures += 1
                entry.metrics.last_error = "Matcher failed."
                results.append(
                    IngressDispatchResult(
                        handler_id=entry.registration.id,
                        state="failed",
                        error="Matcher failed.",
                    )
                )
        if not matched:
            return tuple(results)

        invoked: list[tuple[_HandlerEntry, asyncio.Task]] = []
        for entry in matched:
            if entry.retired:
                # The handler's generation stopped between the snapshot and
                # invocation; the delivery stays durably preserved and is
                # recorded as rejected for this handler instead of being run.
                entry.metrics.rejected += 1
                results.append(
                    IngressDispatchResult(
                        handler_id=entry.registration.id,
                        state="rejected",
                        error="Handler generation is no longer active.",
                    )
                )
                continue
            entry.metrics.queued += 1
            task = asyncio.ensure_future(self._invoke(entry, envelope))
            self._track_inflight(entry.registration.id, entry, task)
            invoked.append((entry, task))
        if not invoked:
            return tuple(results)

        tasks = [task for _, task in invoked]
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            # The caller (for example a shutting-down ingestion task) was
            # cancelled. Bound the in-flight work and propagate.
            for entry, task in invoked:
                if not task.done():
                    task.cancel()
                    entry.metrics.cancelled += 1
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for entry, task in invoked:
            if task.cancelled():
                results.append(
                    IngressDispatchResult(
                        handler_id=entry.registration.id,
                        state="cancelled",
                        error="Handler dispatch was cancelled.",
                    )
                )
                continue
            exception = task.exception()
            if exception is not None:
                # _invoke contains handler failures; this only guards against
                # unexpected interpreter-level exceptions escaping it.
                logger.error(
                    "Ingress handler %s raised %s outside containment for receipt %s",
                    entry.registration.id,
                    type(exception).__name__,
                    envelope.receipt_id,
                )
                entry.metrics.failures += 1
                entry.metrics.last_error = "Handler failed."
                results.append(
                    IngressDispatchResult(
                        handler_id=entry.registration.id,
                        state="failed",
                        error="Handler failed.",
                    )
                )
                continue
            results.append(task.result())
        return tuple(results)

    async def _invoke(
        self,
        entry: _HandlerEntry,
        envelope: StoredIngressEnvelope,
    ) -> IngressDispatchResult:
        registration = entry.registration
        metrics = entry.metrics
        metrics.deliveries += 1
        metrics.last_delivery_at = datetime.now(tz=timezone.utc)
        try:
            result = await asyncio.wait_for(
                registration.handler(envelope),
                timeout=registration.timeout,
            )
            if entry.retired:
                # The generation stopped while this handler was running. The
                # completion is recorded as stale and its result is never
                # applied to the delivery.
                metrics.stale += 1
                metrics.last_error = "Completion arrived after generation stop."
                logger.info(
                    "Ingress handler %s completed after its generation stopped for receipt %s",
                    registration.id,
                    envelope.receipt_id,
                )
                return IngressDispatchResult(
                    handler_id=registration.id,
                    state="stale",
                    error="Handler completion arrived after its generation was stopped.",
                )
            if not is_valid_ingress_handler_result(result):
                metrics.failures += 1
                metrics.last_error = "Malformed handler result."
                return IngressDispatchResult(
                    handler_id=registration.id,
                    state="malformed",
                    error="Malformed handler result.",
                )
        except TimeoutError:
            metrics.timeouts += 1
            metrics.last_error = "Handler timed out."
            logger.warning(
                "Ingress handler %s timed out for receipt %s",
                registration.id,
                envelope.receipt_id,
            )
            return IngressDispatchResult(
                handler_id=registration.id,
                state="timed_out",
                error="Handler timed out.",
            )
        except MalformedIngressHandlerResultError:
            metrics.failures += 1
            metrics.last_error = "Malformed handler result."
            return IngressDispatchResult(
                handler_id=registration.id,
                state="malformed",
                error="Malformed handler result.",
            )
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            metrics.failures += 1
            metrics.last_error = "Handler cancelled itself."
            logger.warning(
                "Ingress handler %s cancelled itself for receipt %s",
                registration.id,
                envelope.receipt_id,
            )
            return IngressDispatchResult(
                handler_id=registration.id,
                state="failed",
                error="Handler cancelled itself.",
            )
        except (Exception, SystemExit):
            metrics.failures += 1
            metrics.last_error = "Handler failed."
            logger.exception(
                "Ingress handler %s failed for receipt %s",
                registration.id,
                envelope.receipt_id,
            )
            return IngressDispatchResult(
                handler_id=registration.id,
                state="failed",
                error="Handler failed.",
            )

        if result.claimed:
            metrics.claimed += 1
        metrics.last_error = None
        return IngressDispatchResult(
            handler_id=registration.id,
            state="claimed" if result.claimed else "observed",
            result=result,
        )

    async def drain(self, handler_ids: Iterable[str], timeout: float) -> DrainReport:
        """Wait for in-flight dispatches of ``handler_ids``, then cancel the rest.

        This is the drain step of the plugin stop/reload ordering: stop
        accepting, drain in-flight dispatches to a bounded deadline, cancel
        the remainder. Every in-flight dispatch reaches a bounded outcome
        (completed, drained, or cancelled); no claim is made about arbitrary
        synchronous plugin code that ignores cancellation.
        """
        if timeout <= 0:
            raise ValueError("Drain timeout must be greater than zero")
        ids = set(handler_ids)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        drained = 0
        while True:
            pending = self._pending(ids)
            if not pending:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                done, _ = await asyncio.wait([task for task, _ in pending], timeout=remaining)
            except asyncio.CancelledError:
                self._cancel_pending(ids)
                raise
            for task, entry in pending:
                if task in done:
                    entry.metrics.drained += 1
            drained += len(done)

        cancelled = self._cancel_pending(ids)
        return DrainReport(drained=drained, cancelled=cancelled)

    def _pending(self, ids: set[str]) -> list[tuple[asyncio.Task, _HandlerEntry]]:
        return [
            (task, entry)
            for handler_id in ids
            for task, entry in self._inflight.get(handler_id, ())
            if not task.done()
        ]

    def _cancel_pending(self, ids: set[str]) -> int:
        pending = self._pending(ids)
        for task, entry in pending:
            task.cancel()
            entry.metrics.cancelled += 1
        return len(pending)

    def _track_inflight(
        self,
        handler_id: str,
        entry: _HandlerEntry,
        task: asyncio.Task,
    ) -> None:
        self._inflight.setdefault(handler_id, set()).add((task, entry))
        task.add_done_callback(lambda _task: self._untrack_inflight(handler_id, _task))

    def _untrack_inflight(self, handler_id: str, task: asyncio.Task) -> None:
        tracked = self._inflight.get(handler_id)
        if not tracked:
            return
        remaining = {(item_task, item) for item_task, item in tracked if item_task is not task}
        if remaining:
            self._inflight[handler_id] = remaining
        else:
            self._inflight.pop(handler_id, None)

    def status(self, handler_id: str) -> dict[str, object] | None:
        entry = self._entries.get(handler_id)
        if entry is None:
            return None
        return self._metrics_dict(entry.metrics)

    def retired_status(self, handler_id: str) -> dict[str, object] | None:
        """Return bounded final counters for a retired handler generation.

        Delivery lifecycle counters stay explainable after unregister: the
        entry is retired rather than destroyed until the bounded retired
        history evicts it. Handler ids are deterministic and reused on
        reload, so the retired history survives a same-id replacement and
        this returns the most recently retired generation for the id.
        """
        history = self._retired.get(handler_id)
        if not history:
            return None
        entry = history[-1]
        result = {"retired": True, **self._metrics_dict(entry.metrics)}
        owner = entry.registration.owner
        if owner is not None:
            result["generation"] = str(owner)
        return result

    @staticmethod
    def _metrics_dict(metrics: _HandlerMetrics) -> dict[str, object]:
        return {
            "deliveries": metrics.deliveries,
            "claimed": metrics.claimed,
            "failures": metrics.failures,
            "timeouts": metrics.timeouts,
            "queued": metrics.queued,
            "drained": metrics.drained,
            "cancelled": metrics.cancelled,
            "rejected": metrics.rejected,
            "stale": metrics.stale,
            "last_delivery_at": metrics.last_delivery_at,
            "last_error": metrics.last_error,
            "retired_at": metrics.retired_at,
        }
