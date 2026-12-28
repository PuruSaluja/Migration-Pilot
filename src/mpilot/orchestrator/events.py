"""The event bus over the run store (P3-05a; SPEC §10.1, §13.1 `mpilot logs --follow`, C4).

Events live in the store's `run_events` table and nowhere else: a subscriber reads the table,
then polls it. The driver, `mpilot logs --follow` and the API are separate processes, so the
table is the one place they all see; polling an indexed range of it a few times a second costs
next to nothing and needs no second path for subscribers in the driver's own process.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from mpilot.core.types import RunId
from mpilot.models.coordination import Lease
from mpilot.orchestrator.base import EventKind, RunEventRecord, RunStore

#: How often a subscriber looks for new events.
POLL_S = 0.25


class StoreEventBus:
    """`EventBus` for any `RunStore`."""

    def __init__(self, store: RunStore, *, poll_s: float = POLL_S, page: int = 500) -> None:
        self._store = store
        self._poll_s = poll_s
        self._page = page

    def publish(
        self, run_id: RunId, kind: EventKind, data: dict[str, Any], *, lease: Lease
    ) -> RunEventRecord:
        return self._store.append_event(run_id, kind, data, lease=lease)

    def subscribe(self, run_id: RunId, *, after_seq: int = 0) -> AsyncIterator[RunEventRecord]:
        self._store.get_run(run_id)  # an unknown run fails here, not at the first event
        return self._follow(run_id, after_seq)

    async def _follow(self, run_id: RunId, last: int) -> AsyncIterator[RunEventRecord]:
        while True:
            # Before the events: nothing can be logged once a run has ended, so an empty read
            # after seeing the ending means there is nothing left.
            ended = self._store.get_run(run_id).status.is_terminal
            while found := self._store.events(run_id, after_seq=last, limit=self._page):
                for record in found:
                    last = record.seq
                    yield record
            if ended:
                return
            await asyncio.sleep(self._poll_s)
