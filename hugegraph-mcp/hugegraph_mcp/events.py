# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Resource change events and in-memory / outbox event bus abstractions."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

EventKind = Literal["updated", "invalidated", "list_changed"]


@dataclass(frozen=True)
class ResourceEvent:
    event_id: str
    deployment: str
    graphspace: str
    graph: str
    uri: str
    kind: EventKind
    resource_version: int
    created_at: float = field(default_factory=time.time)

    @classmethod
    def create(
        cls,
        *,
        deployment: str,
        graphspace: str,
        graph: str,
        uri: str,
        kind: EventKind = "updated",
        resource_version: int = 1,
    ) -> ResourceEvent:
        return cls(
            event_id=f"evt_{uuid.uuid4().hex}",
            deployment=deployment,
            graphspace=graphspace,
            graph=graph,
            uri=uri,
            kind=kind,
            resource_version=resource_version,
        )


@runtime_checkable
class EventBus(Protocol):
    async def publish(self, event: ResourceEvent) -> None: ...

    def subscribe(self) -> AsyncIterator[ResourceEvent]: ...

    async def check_ready(self) -> None: ...

    async def close(self) -> None: ...


class InMemoryEventBus:
    """Single-process fan-out event bus with independent per-subscriber queues."""

    def __init__(self, *, max_history: int = 256) -> None:
        self._subscribers: set[asyncio.Queue[ResourceEvent | None]] = set()
        self._history: deque[ResourceEvent] = deque(maxlen=max_history)
        self._dropped_events: int = 0
        self._closed = False

    @property
    def dropped_events(self) -> int:
        return self._dropped_events

    async def publish(self, event: ResourceEvent) -> None:
        if self._closed:
            return
        self._history.append(event)
        for queue in tuple(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                    self._dropped_events += 1
                    logger.warning(
                        "InMemoryEventBus subscriber queue overflow; dropped oldest event (total_dropped=%d)",
                        self._dropped_events,
                    )
            queue.put_nowait(event)

    async def try_publish_no_drop(self, event: ResourceEvent) -> bool:
        """Enqueue ``event`` to every subscriber without evicting any unread entry.

        Returns ``False`` if any subscriber queue is full so callers (such as
        ``OutboxEventRelay``) can apply backpressure instead of advancing past
        dropped events.
        """
        if self._closed:
            return True
        queues = tuple(self._subscribers)
        if any(queue.full() for queue in queues):
            return False
        self._history.append(event)
        for queue in queues:
            queue.put_nowait(event)
        return True

    async def subscribe(self) -> AsyncIterator[ResourceEvent]:
        queue: asyncio.Queue[ResourceEvent | None] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        try:
            while not self._closed:
                event = await queue.get()
                if event is None:
                    break
                yield event
        finally:
            self._subscribers.discard(queue)

    def recent_events(self) -> list[ResourceEvent]:
        return list(self._history)

    async def check_ready(self) -> None:
        if self._closed:
            raise RuntimeError("InMemoryEventBus is closed")

    async def close(self) -> None:
        self._closed = True
        for queue in tuple(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)
        self._subscribers.clear()


@runtime_checkable
class OutboxSource(Protocol):
    async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100) -> list[tuple[int, ResourceEvent]]: ...


@runtime_checkable
class OutboxPublisher(Protocol):
    async def publish_outbox_events(
        self,
        events: tuple[ResourceEvent, ...] | list[ResourceEvent],
    ) -> list[int]: ...


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class OutboxEventRelay:
    """Per-instance independent cursor relay from PostgreSQL event_outbox to local EventBus."""

    def __init__(
        self,
        source: OutboxSource,
        event_bus: EventBus,
        *,
        poll_interval_s: float = 0.5,
        initial_seq: int = 0,
        batch_size: int = 100,
        max_drain_batches: int = 20,
        prune_interval_s: float = 300.0,
        outbox_max_age_s: float = 3600.0,
        outbox_max_rows: int = 10_000,
        max_consecutive_failures: int = 3,
        on_events: Callable[[list[ResourceEvent]], Any] | None = None,
        on_gap: Callable[[int, int], Any] | None = None,
    ) -> None:
        self._source = source
        self._event_bus = event_bus
        self._poll_interval_s = poll_interval_s
        self._last_seq = initial_seq
        self._batch_size = max(1, int(batch_size))
        self._max_drain_batches = max(1, int(max_drain_batches))
        self._prune_interval_s = max(0.0, float(prune_interval_s))
        self._outbox_max_age_s = max(0.0, float(outbox_max_age_s))
        self._outbox_max_rows = max(0, int(outbox_max_rows))
        self._max_consecutive_failures = max(1, int(max_consecutive_failures))
        self._on_events = on_events
        self._on_gap = on_gap
        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._consecutive_failures = 0
        self._last_error: str | None = None
        self._last_success_at: float | None = None
        self._backpressured = False

    @property
    def last_seq(self) -> int:
        return self._last_seq

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def is_healthy(self) -> bool:
        return self._consecutive_failures < self._max_consecutive_failures

    async def check_ready(self) -> None:
        if not self.is_healthy:
            detail = f": {self._last_error}" if self._last_error else ""
            raise RuntimeError(
                f"OutboxEventRelay unhealthy after {self._consecutive_failures} consecutive poll failures{detail}"
            )

    def trigger_poll(self) -> None:
        """Wake the background relay loop immediately to poll newly committed outbox rows."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop and loop.is_running():
                loop.call_soon_threadsafe(self._wakeup_event.set)
                return
        self._wakeup_event.set()

    async def poll_once(self, *, limit: int | None = None) -> int:
        effective_limit = self._batch_size if limit is None else max(1, int(limit))
        async with self._poll_lock:
            try:
                if self._last_seq > 0:
                    min_seq_fn = getattr(self._source, "min_outbox_seq", None)
                    if callable(min_seq_fn):
                        min_seq = await min_seq_fn()
                        if min_seq is not None and int(min_seq) > self._last_seq + 1:
                            min_seq_int = int(min_seq)
                            logger.warning(
                                "Outbox gap detected: cursor=%d, min_available_seq=%d; "
                                "clearing local cache and advancing cursor to %d",
                                self._last_seq,
                                min_seq_int,
                                min_seq_int - 1,
                            )
                            if self._on_gap is not None:
                                try:
                                    gap_res = self._on_gap(self._last_seq, min_seq_int)
                                    if inspect.isawaitable(gap_res):
                                        await gap_res
                                except Exception:
                                    logger.warning("OutboxEventRelay on_gap callback failed", exc_info=True)
                            self._last_seq = min_seq_int - 1

                rows = await self._source.fetch_outbox_since(self._last_seq, limit=effective_limit)
                new_rows: list[tuple[int, ResourceEvent]] = []
                highest_seq = self._last_seq
                for seq, event in rows:
                    if seq > highest_seq:
                        new_rows.append((seq, event))
                        highest_seq = seq

                if new_rows and self._on_events is not None:
                    try:
                        cb_res = self._on_events([event for _seq, event in new_rows])
                        if inspect.isawaitable(cb_res):
                            await cb_res
                    except Exception:
                        logger.warning("OutboxEventRelay on_events callback failed", exc_info=True)

                dispatched = 0
                self._backpressured = False
                try_publish = getattr(self._event_bus, "try_publish_no_drop", None)
                for seq, event in new_rows:
                    if callable(try_publish):
                        accepted = await try_publish(event)
                        if not accepted:
                            self._backpressured = True
                            break
                    else:
                        await self._event_bus.publish(event)
                    self._last_seq = seq
                    dispatched += 1

                self._consecutive_failures = 0
                self._last_error = None
                self._last_success_at = time.monotonic()
                return dispatched
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._consecutive_failures += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise

    async def prune_once(self, *, batch_limit: int = 1000, max_batches: int = 10) -> int:
        prune_fn = getattr(self._source, "prune_outbox", None)
        if not callable(prune_fn):
            return 0
        total = 0
        effective_batch = max(1, int(batch_limit))
        kwargs: dict[str, Any] = {
            "max_age_seconds": self._outbox_max_age_s,
            "max_rows": self._outbox_max_rows,
        }
        if _accepts_kwarg(prune_fn, "batch_limit"):
            kwargs["batch_limit"] = effective_batch
        for _ in range(max(1, int(max_batches))):
            deleted = int(await prune_fn(**kwargs))
            total += deleted
            if deleted < effective_batch:
                break
        return total

    async def _run_loop(self) -> None:
        next_prune_at = time.monotonic() + self._prune_interval_s if self._prune_interval_s > 0 else float("inf")
        while not self._stop_event.is_set():
            self._wakeup_event.clear()
            for _ in range(self._max_drain_batches):
                if self._stop_event.is_set():
                    break
                try:
                    dispatched = await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "OutboxEventRelay poll failed (consecutive_failures=%d): %s",
                        self._consecutive_failures,
                        exc,
                        exc_info=True,
                    )
                    break
                if self._backpressured:
                    await asyncio.sleep(0.01)
                    break
                if dispatched < self._batch_size:
                    break
                await asyncio.sleep(0)

            if not self._stop_event.is_set() and self._prune_interval_s > 0 and time.monotonic() >= next_prune_at:
                try:
                    await self.prune_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("OutboxEventRelay prune failed: %s", exc, exc_info=True)
                next_prune_at = time.monotonic() + self._prune_interval_s

            if self._stop_event.is_set():
                break
            if self._backpressured:
                await asyncio.sleep(0.01)
                continue
            if self._wakeup_event.is_set():
                await asyncio.sleep(0)
                continue

            stop_wait = asyncio.create_task(self._stop_event.wait())
            wake_wait = asyncio.create_task(self._wakeup_event.wait())
            try:
                _done, pending = await asyncio.wait(
                    (stop_wait, wake_wait),
                    timeout=self._poll_interval_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                for task in pending:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            except asyncio.CancelledError:
                for task in (stop_wait, wake_wait):
                    task.cancel()
                for task in (stop_wait, wake_wait):
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raise

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None
        self._loop = None
