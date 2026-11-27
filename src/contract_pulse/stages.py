"""The stages as message handlers: one message in, zero or more messages out.

A handler knows topics and message formats, and nothing about the broker.
The same handlers run on the platform (one block each) and in the tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from contract_pulse.config import Settings, Topics
from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import (
    Alert,
    Event,
    KpiState,
    LedgerEntry,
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


Handler = Callable[[Message], list[Message]]


@dataclass(frozen=True, slots=True)
class Stage:
    name: str
    input_topic: str
    handle: Handler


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
        build_plan(scenario),
        relaxation_s=rule.relaxation_s,
        warn_after_s=rule.warn_after_s,
        lanes=lanes,
    )

    def handle(message: Message) -> list[Message]:
        event = _read(message, Position)
        if event is None:
            return []
        return [
            Message(topics.trip_events, fact.trip_id, fact.to_json())
            for fact in matcher.on_position(event, message.partition)
        ]

    return Stage("trips", topics.clean, handle)


def engine_stage(contract: Contract, scenario: Scenario, topics: Topics) -> Stage:
    engine = Engine(contract, scenario)

    def handle(message: Message) -> list[Message]:
        event = _read(message, TripEvent)
        if event is None:
            return []
        out: list[Message] = []
        for written in engine.on_trip_event(event):
            if isinstance(written, KpiState):
                key = f"{written.depot_id}:{written.month}:{written.kpi_id}"
                out.append(Message(topics.money_state, key, written.to_json()))
            elif isinstance(written, LedgerEntry):
                out.append(Message(topics.money_ledger, written.depot_id, written.to_json()))
            elif isinstance(written, Alert):
                out.append(Message(topics.alerts, written.depot_id, written.to_json()))
        return out

    return Stage("engine", topics.trip_events, handle)


def build_stage(
    settings: Settings, contract: Contract, scenario: Scenario, *, input_partitions: int = 1
) -> Stage:
    if settings.role == "gate":
        return gate_stage(scenario, settings.topics)
    if settings.role == "trips":
        return trips_stage(contract, scenario, settings.topics, lanes=input_partitions)
    if settings.role == "engine":
        return engine_stage(contract, scenario, settings.topics)
    raise ValueError(f"role {settings.role} is not a stage that reads a topic")


def _read[E: Event](message: Message, kind: type[E]) -> E | None:
    """Read a message of the expected kind. Anything else is skipped, not trusted."""
    try:
        event = from_json(message.value)
    except ValueError:
        return None
    return event if isinstance(event, kind) else None
