from __future__ import annotations

import asyncio
import logging
import weakref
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


class IngressDispatchCancelled(asyncio.CancelledError):
    """Caller cancellation after handler tasks received terminal outcomes."""

    def __init__(self, results: tuple[IngressDispatchResult, ...]) -> None:
        super().__init__("Ingress dispatch was cancelled")
        self.results = results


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


@dataclass(frozen=True)
class IngressAdmission:
    """Identify a registration across raw persistence without retaining its callback."""

    handler_id: str
    metrics: _HandlerMetrics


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
        self.accepting = True


@dataclass(frozen=True)
class _RetiredHandler:
    metrics: _HandlerMetrics
    owner: object | None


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
        self._retired: dict[str, list[_RetiredHandler]] = {}
        self._inflight: dict[str, set[tuple[asyncio.Task, _HandlerEntry]]] = {}
        self._drain_claimed: weakref.WeakSet[asyncio.Task] = weakref.WeakSet()
        self._durable_by_owner: dict[object, set[asyncio.Future[object]]] = {}
        self._durable_failures: set[object] = set()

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
        self._retired.setdefault(handler_id, []).append(
            _RetiredHandler(entry.metrics, entry.registration.owner)
        )
        self._trim_retired()

    def owner_active(self, owner: object, handler_ids: Iterable[str] = ()) -> bool:
        """Check the live registrations still held by one adapter."""
        return all(
            (entry := self._entries.get(handler_id)) is not None
            and entry.registration.owner is owner
            for handler_id in handler_ids
        )

    def fence(self, handler_ids: Iterable[str], *, owner: object) -> None:
        """Stop new dispatch admission for entries owned by ``owner``.

        Existing invocations remain attached to their entry and can drain.
        A stale generation has no effect on a replacement registration.
        """
        for handler_id in handler_ids:
            entry = self._entries.get(handler_id)
            if entry is not None and entry.registration.owner is owner:
                entry.accepting = False

    def admissions(self, owner: object) -> tuple[IngressAdmission, ...]:
        """Capture live registrations in dispatch order before raw persistence."""
        return tuple(
            IngressAdmission(handler_id, entry.metrics)
            for handler_id, entry in self._entries.items()
            if entry.registration.owner is owner and entry.accepting
        )

    def handler_ids(self, *, owner: object) -> tuple[str, ...]:
        """Return current and in-flight handler ids owned by a generation."""
        ids = {
            handler_id
            for handler_id, entry in self._entries.items()
            if entry.registration.owner is owner
        }
        ids.update(
            handler_id
            for handler_id, entries in self._inflight.items()
            if any(entry.registration.owner is owner for _task, entry in entries)
        )
        return tuple(ids)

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

    def track_completion(self, owner: object, completion: asyncio.Future[object]) -> None:
        tracked = self._durable_by_owner.setdefault(owner, set())
        if completion not in tracked:
            tracked.add(completion)
            completion.add_done_callback(lambda future: self._untrack_durable(owner, future))

    async def dispatch(
        self,
        envelope: StoredIngressEnvelope,
        *,
        completion: asyncio.Future[object] | None = None,
        generation: object | None = None,
        admissions: tuple[IngressAdmission, ...] = (),
    ) -> tuple[IngressDispatchResult, ...]:
        # Snapshot registrations before any await so concurrent
        # unregister/reload cannot mutate the dict mid-iteration or orphan a
        # metrics lookup (EPI-7 AC #2).
        results: list[IngressDispatchResult] = []
        if generation is None:
            entries = list(self._entries.values())
        else:
            # Even within one generation, an id can be reused during storage.
            # Each registration has its own metrics object for its lifetime.
            entries = []
            for admission in admissions:
                entry = self._entries.get(admission.handler_id)
                if (
                    entry is None
                    or not entry.accepting
                    or entry.registration.owner is not generation
                    or entry.metrics is not admission.metrics
                ):
                    results.append(
                        IngressDispatchResult(handler_id=admission.handler_id, state="stale")
                    )
                else:
                    entries.append(entry)
        matched: list[_HandlerEntry] = []
        for entry in entries:
            if not entry.accepting:
                continue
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

        if completion is not None:
            for entry in matched:
                owner = entry.registration.owner
                if owner is not None:
                    self.track_completion(owner, completion)

        invoked: list[tuple[_HandlerEntry, asyncio.Task]] = []
        for entry in matched:
            if not entry.accepting or entry.retired:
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
        caller_cancelled = False
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            # The caller (for example a shutting-down ingestion task) was
            # cancelled. Settle the handlers before collecting one shared set
            # of dispatch results below.
            caller_cancelled = True
            for entry, task in invoked:
                if not task.done():
                    if not task.cancelling():
                        entry.metrics.cancelled += 1
                    task.cancel()
            settled = asyncio.gather(*tasks, return_exceptions=True)
            while not settled.done():
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError:
                    # A repeated caller cancellation must not interrupt
                    # terminal handler accounting or receipt finalization.
                    continue
            await asyncio.shield(settled)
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
        if caller_cancelled:
            raise IngressDispatchCancelled(tuple(results))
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

    async def drain(
        self,
        handler_ids: Iterable[str],
        timeout: float,
        *,
        owner: object | None = None,
    ) -> DrainReport:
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
            pending = self._pending(ids, owner=owner)
            if not pending:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                done, _ = await asyncio.wait([task for task, _ in pending], timeout=remaining)
            except asyncio.CancelledError:
                self._cancel_pending(ids, owner=owner)
                raise
            for task, entry in pending:
                if task in done and not task.cancelled() and task not in self._drain_claimed:
                    self._drain_claimed.add(task)
                    entry.metrics.drained += 1
                    drained += 1

        cancelled = self._cancel_pending(ids, owner=owner)
        return DrainReport(drained=drained, cancelled=cancelled)

    async def wait_for_owner(self, owner: object, deadline: float | None = None) -> bool:
        """Wait for matched deliveries owned by one generation to finalize."""
        loop = asyncio.get_running_loop()
        while True:
            if owner in self._durable_failures:
                self._durable_failures.discard(owner)
                self._durable_by_owner.pop(owner, None)
                return False
            tracked = set(self._durable_by_owner.get(owner, ()))
            if any(future.done() and future.result() is False for future in tracked):
                self._durable_failures.discard(owner)
                self._durable_by_owner.pop(owner, None)
                return False
            pending = {future for future in tracked if not future.done()}
            # Direct router dispatch has no Receipt completion future. Its
            # cancelled handlers must still settle within the cleanup reserve.
            pending.update(
                task
                for entries in self._inflight.values()
                for task, entry in entries
                if entry.registration.owner is owner and not task.done()
            )
            if not pending:
                self._durable_by_owner.pop(owner, None)
                return True
            timeout = None
            if deadline is not None:
                timeout = max(0.0, deadline - loop.time())
                if timeout <= 0:
                    return False
            _done, pending = await asyncio.wait(pending, timeout=timeout)
            if pending:
                return False

    def cancel(self, handler_ids: Iterable[str], *, owner: object) -> int:
        """Cancel owned work immediately when the shutdown deadline expires."""
        return self._cancel_pending(set(handler_ids), owner=owner)

    def _pending(
        self,
        ids: set[str],
        *,
        owner: object | None = None,
    ) -> list[tuple[asyncio.Task, _HandlerEntry]]:
        return [
            (task, entry)
            for handler_id in ids
            for task, entry in self._inflight.get(handler_id, ())
            if not task.done() and (owner is None or entry.registration.owner is owner)
        ]

    def _cancel_pending(self, ids: set[str], *, owner: object | None = None) -> int:
        pending = [
            (task, entry)
            for task, entry in self._pending(ids, owner=owner)
            if not task.cancelling()
        ]
        for task, entry in pending:
            entry.metrics.cancelled += 1
            task.cancel()
        return len(pending)

    def _track_inflight(
        self,
        handler_id: str,
        entry: _HandlerEntry,
        task: asyncio.Task,
    ) -> None:
        self._inflight.setdefault(handler_id, set()).add((task, entry))
        task.add_done_callback(lambda _task: self._untrack_inflight(handler_id, _task))

    def _untrack_durable(self, owner: object, future: asyncio.Future[object]) -> None:
        futures = self._durable_by_owner.get(owner)
        if not futures:
            return
        failed = future.done() and future.result() is False
        futures.discard(future)
        if not futures:
            self._durable_by_owner.pop(owner, None)
        if failed:
            self._durable_failures.add(owner)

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
        owner = entry.owner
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
