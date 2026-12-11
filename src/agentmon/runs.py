"""Grouping of events into agent runs."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from .schema import Event


@dataclass(frozen=True, slots=True)
class Run:
    agent: str
    run_id: str
    events: tuple[Event, ...]
    attempt: int = 1  # executions that reused the same (agent, run_id), counted from 1

    @property
    def label(self) -> str:
        """The run id findings carry: ``run_id``, or ``run_id#N`` for the Nth reuse."""
        return self.run_id if self.attempt == 1 else f"{self.run_id}#{self.attempt}"

    @property
    def first(self) -> Event:
        return self.events[0]

    @property
    def last(self) -> Event:
        return self.events[-1]

    @property
    def terminal(self) -> Event | None:
        """The first ``run_finished`` event, or None while the run is in flight."""
        return next((e for e in self.events if e.type == "run_finished"), None)

    def of_type(self, kind: str) -> list[Event]:
        return [e for e in self.events if e.type == kind]


def _executions(events: list[Event]) -> list[list[Event]]:
    """Split one (agent, run_id) bucket at every run_started that follows a run_finished.

    Producers may reuse a run id for separate executions: the AKS agents use the
    incident's correlation id, which a webhook caller chooses, and a redelivered
    handoff runs the remediation agent again under the same id. Without the split
    the second execution would look like events recorded after the first one ended.
    """
    executions: list[list[Event]] = [[]]
    finished = False
    for event in events:
        if finished and event.type == "run_started":
            executions.append([])
            finished = False
        executions[-1].append(event)
        if event.type == "run_finished":
            finished = True
    return executions


def group_runs(events: Iterable[Event]) -> list[Run]:
    """Group events by (agent, run_id) and execution, each run ordered by ``ts``.

    The sort is stable: events with the same timestamp keep the order they were
    given in, which is file or log order (a 15 ms clock on Windows makes equal
    timestamps common, and an approval must stay before the call it approves).
    """
    buckets: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for event in events:
        buckets[(event.agent, event.run_id)].append(event)
    runs = []
    for (agent, run_id), items in sorted(buckets.items()):
        ordered = sorted(items, key=lambda e: e.ts)
        for attempt, execution in enumerate(_executions(ordered), 1):
            runs.append(Run(agent, run_id, tuple(execution), attempt))
    return runs
