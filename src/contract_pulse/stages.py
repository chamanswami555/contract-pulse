"""The stages as message handlers: one message in, zero or more messages out.

A handler knows topics and message formats, and nothing about the broker.
The same handlers run on the platform (one block each) and in the tests.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from contract_pulse.config import Settings, Topics
from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import (
    Alert,
    Event,
    KpiState,
    LedgerEntry,
    MoneySummary,
    Position,
    TripEvent,
    from_json,
)
from contract_pulse.gate import Gate
from contract_pulse.scenario import Scenario, build_plan
from contract_pulse.trips import TripMatcher


@dataclass(frozen=True, slots=True)
class Message:
    topic: str
    key: str
    value: str
    partition: int = 0
    offset: int = -1


Handler = Callable[[Message], list[Message]]


@dataclass(frozen=True, slots=True)
class Stage:
    name: str
    input_topic: str
    handle: Handler


class PlanFeeder:
    """Gives the trip matcher the plan of each day shortly before it is needed.

    In a real depot the plan comes from the scheduling system, day by day.
    Here it is derived from the scenario: the day of the current position and
    the day after it are always loaded.
    """

    def __init__(self, scenario: Scenario, matcher: TripMatcher) -> None:
        self._scenario = scenario
        self._matcher = matcher
        self._loaded: set[int] = set()

    def reach(self, ts_ms: int) -> None:
        day = self._scenario.day_index(ts_ms)
        for index in (day, day + 1):
            if index >= 0 and index not in self._loaded:
                self._matcher.add_trips(build_plan(self._scenario, index))
                self._loaded.add(index)


def overspeed_settings(contract: Contract) -> dict[str, Any]:
    """The speed limit and the arrival relaxation of the contract, for the trip matcher."""
    rule = contract.overspeed
    settings: dict[str, Any] = {}
    if rule is not None:
        settings.update(overspeed_kmh=rule.limit_kmh, overspeed_min_s=rule.min_seconds)
    arrival = contract.arrival_punctuality
    if arrival is not None:
        settings.update(
            arrival_relaxation_pct=float(arrival.relaxation_pct_of_trip),
            arrival_relaxation_max_s=arrival.relaxation_max_s,
        )
    return settings


def gate_stage(scenario: Scenario, topics: Topics) -> Stage:
    gate = Gate(scenario)

    def handle(message: Message) -> list[Message]:
        checked = gate.process(message.value)
        if isinstance(checked, Position):
            return [Message(topics.clean, checked.bus_id, checked.to_json())]
        return [Message(topics.rejected, message.key, checked.to_json())]

    return Stage("gate", topics.raw, handle)


def trips_stage(contract: Contract, scenario: Scenario, topics: Topics, *, lanes: int = 1) -> Stage:
    rule = contract.start_punctuality
    matcher = TripMatcher(
        [],
        relaxation_s=rule.relaxation_s,
        warn_after_s=rule.warn_after_s,
        lanes=lanes,
        **overspeed_settings(contract),
    )
    feeder = PlanFeeder(scenario, matcher)

    def handle(message: Message) -> list[Message]:
        event = _read(message, Position)
        if event is None:
            return []
        feeder.reach(event.ts_ms)
        return [
            Message(topics.trip_events, fact.trip_id, fact.to_json())
            for fact in matcher.on_position(event, message.partition)
        ]

    return Stage("trips", topics.clean, handle)


def engine_stage(
    contract: Contract,
    scenario: Scenario,
    topics: Topics,
    *,
    restore_from: Sequence[Event] | None = None,
) -> Stage:
    """`restore_from`: money states read back from the output topic at the start.

    With them the engine continues from its last figures after a restart, and
    counts no trip twice (see `Engine.restore`).
    """
    engine = Engine(contract, scenario)
    engine.restore(restore_from or [])

    def handle(message: Message) -> list[Message]:
        event = _read(message, TripEvent)
        if event is None:
            return []
        out: list[Message] = []
        source = (message.partition, message.offset) if message.offset >= 0 else None
        for written in engine.on_trip_event(event, source):
            if isinstance(written, KpiState):
                key = f"{written.depot_id}:{written.month}:{written.kpi_id}"
                out.append(Message(topics.money_state, key, written.to_json()))
            elif isinstance(written, MoneySummary):
                key = f"{written.depot_id}:{written.month}:summary"
                out.append(Message(topics.money_state, key, written.to_json()))
            elif isinstance(written, LedgerEntry):
                out.append(Message(topics.money_ledger, written.depot_id, written.to_json()))
            elif isinstance(written, Alert):
                out.append(Message(topics.alerts, written.depot_id, written.to_json()))
        return out

    return Stage("engine", topics.trip_events, handle)


def build_stage(
    settings: Settings,
    contract: Contract,
    scenario: Scenario,
    *,
    input_partitions: int = 1,
    restore_from: Sequence[Event] | None = None,
) -> Stage:
    if settings.role == "gate":
        return gate_stage(scenario, settings.topics)
    if settings.role == "trips":
        return trips_stage(contract, scenario, settings.topics, lanes=input_partitions)
    if settings.role == "engine":
        return engine_stage(contract, scenario, settings.topics, restore_from=restore_from)
    raise ValueError(f"role {settings.role} is not a stage that reads a topic")


def _read[E: Event](message: Message, kind: type[E]) -> E | None:
    """Read a message of the expected kind. Anything else is skipped, not trusted."""
    try:
        event = from_json(message.value)
    except ValueError:
        return None
    return event if isinstance(event, kind) else None
