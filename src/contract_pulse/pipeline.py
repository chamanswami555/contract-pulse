"""The three stages joined in one process, with no broker.

On the platform each stage is its own block and the messages move over
topics. This module joins the same stage objects directly. It is used by the
tests and by the local run, so the logic can be checked without a broker.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import Alert, Event, KpiState, LedgerEntry, Position, TripEvent
from contract_pulse.gate import Gate
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator
from contract_pulse.trips import TripMatcher


@dataclass(slots=True)
class RunResult:
    packets: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    trip_events: list[TripEvent] = field(default_factory=list)
    kpi_states: list[KpiState] = field(default_factory=list)
    ledger: list[LedgerEntry] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)


class LocalPipeline:
    def __init__(self, contract: Contract, scenario: Scenario) -> None:
        rule = contract.start_punctuality
        self.simulator = Simulator(scenario)
        self.gate = Gate(scenario)
        self.matcher = TripMatcher(
            self.simulator.plan, relaxation_s=rule.relaxation_s, warn_after_s=rule.warn_after_s
        )
        self.engine = Engine(contract, scenario)
        self.result = RunResult()

    def feed(self, raw: str) -> list[Event]:
        """Push one raw line through all stages. Returns what the engine wrote."""
        self.result.packets += 1
        checked = self.gate.process(raw)
        if not isinstance(checked, Position):
            self.result.rejected[checked.reason] += 1
            return []
        written: list[Event] = []
        for trip_event in self.matcher.on_position(checked):
            self.result.trip_events.append(trip_event)
            for out in self.engine.on_trip_event(trip_event):
                written.append(out)
                if isinstance(out, KpiState):
                    self.result.kpi_states.append(out)
                elif isinstance(out, LedgerEntry):
                    self.result.ledger.append(out)
                elif isinstance(out, Alert):
                    self.result.alerts.append(out)
        return written

    def run(self, from_ms: int, to_ms: int) -> RunResult:
        """Generate the packets of a time span and push them through."""
        for _ts_ms, _imei, line in self.simulator.packets(from_ms, to_ms):
            self.feed(line)
        return self.result
