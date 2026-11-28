"""The three stages joined in one process, with no broker.

On the platform each stage is its own block and the messages move over
topics. This module joins the same stage objects directly. It is used by the
tests, by the local run and by the local preview of the screen, so the logic
can be checked without a broker.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import (
    Alert,
    DataWindow,
    Event,
    KpiState,
    LedgerEntry,
    MoneySummary,
    Position,
    Rejected,
    TripEvent,
)
from contract_pulse.gate import Gate
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator
from contract_pulse.stages import PlanFeeder, data_watch, overspeed_settings
from contract_pulse.trips import TripMatcher


@dataclass(slots=True)
class RunResult:
    packets: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    trip_events: list[TripEvent] = field(default_factory=list)
    kpi_states: list[KpiState] = field(default_factory=list)
    ledger: list[LedgerEntry] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)
    summaries: list[MoneySummary] = field(default_factory=list)
    data_windows: list[DataWindow] = field(default_factory=list)
    facts: list[TripEvent | DataWindow] = field(default_factory=list)  # in the order written

    def states_of(self, kpi_id: str) -> list[KpiState]:
        """The states of one rule, oldest first."""
        return [state for state in self.kpi_states if state.kpi_id == kpi_id]


class LocalPipeline:
    def __init__(self, contract: Contract, scenario: Scenario) -> None:
        rule = contract.start_punctuality
        self.simulator = Simulator(scenario)
        self.gate = Gate(scenario)
        self.matcher = TripMatcher(
            [],
            relaxation_s=rule.relaxation_s,
            warn_after_s=rule.warn_after_s,
            **overspeed_settings(contract),
        )
        self.feeder = PlanFeeder(scenario, self.matcher)
        self.watch = data_watch(contract, scenario)
        self.engine = Engine(contract, scenario)
        self.result = RunResult()

    def step(self, raw: str) -> tuple[Position | Rejected, list[TripEvent], list[Event]]:
        """Push one raw line through all stages. Returns what each stage wrote."""
        self.result.packets += 1
        checked = self.gate.process(raw)
        if not isinstance(checked, Position):
            self.result.rejected[checked.reason] += 1
            return checked, [], []
        self.feeder.reach(checked.ts_ms)
        facts = self.matcher.on_position(checked)
        self.result.trip_events.extend(facts)
        windows: list[DataWindow] = []
        if self.watch is not None:
            self.watch.on_position(checked)
            windows = self.watch.close(self.matcher.watermark_ms)
            self.result.data_windows.extend(windows)
        written: list[Event] = []
        both: list[TripEvent | DataWindow] = [*facts, *windows]
        for fact in both:
            self.result.facts.append(fact)
            for out in self.engine.on_fact(fact):
                written.append(out)
                if isinstance(out, KpiState):
                    self.result.kpi_states.append(out)
                elif isinstance(out, LedgerEntry):
                    self.result.ledger.append(out)
                elif isinstance(out, Alert):
                    self.result.alerts.append(out)
                elif isinstance(out, MoneySummary):
                    self.result.summaries.append(out)
        return checked, facts, written

    def feed(self, raw: str) -> list[Event]:
        """Push one raw line through all stages. Returns what the engine wrote."""
        return self.step(raw)[2]

    def run(self, from_ms: int, to_ms: int) -> RunResult:
        """Generate the packets of a time span and push them through."""
        for _ts_ms, _imei, line in self.simulator.packets(from_ms, to_ms):
            self.feed(line)
        return self.result
