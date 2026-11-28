"""End to end, in one process: generator -> gate -> trip matcher -> engine."""

from __future__ import annotations

from dataclasses import replace
from itertools import pairwise

from contract_pulse.contract import Contract
from contract_pulse.engine import punctuality_money
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, build_plan
from contract_pulse.simulator import Simulator

HOUR_MS = 3_600_000


def span(scenario: Scenario, from_hour: float, to_hour: float) -> tuple[int, int]:
    day = scenario.day_start_ms()
    return day + int(from_hour * HOUR_MS), day + int(to_hour * HOUR_MS)


def test_the_plan_is_a_possible_timetable(scenario: Scenario) -> None:
    plan = build_plan(scenario)
    assert len({trip.trip_id for trip in plan}) == len(plan)
    day = scenario.day_start_ms()
    by_bus: dict[str, list] = {}  # type: ignore[type-arg]
    for trip in plan:
        assert day + 6 * HOUR_MS <= trip.scheduled_start_ms <= day + 20 * HOUR_MS
        by_bus.setdefault(trip.bus_id, []).append(trip)
    assert len(by_bus) == len(scenario.buses)
    for trips in by_bus.values():
        for before, after in pairwise(trips):
            assert after.scheduled_start_ms >= before.scheduled_end_ms + 420_000
            assert after.origin == before.destination


def test_the_same_scenario_gives_the_same_stream(scenario: Scenario) -> None:
    start, end = span(scenario, 6.0, 6.05)
    first = list(Simulator(scenario).packets(start, end))
    second = list(Simulator(scenario).packets(start, end))
    assert first == second
    assert len(first) == len(scenario.buses) * 18  # 3 minutes, one packet in 10 seconds


def test_the_morning_of_the_demo_depot(contract: Contract, scenario: Scenario) -> None:
    late_faults = {f.trip_id for f in scenario.faults if f.delay_s > 300}
    saved_faults = {f.trip_id for f in scenario.faults if f.delay_s <= 300}
    assert late_faults and saved_faults

    pipeline = LocalPipeline(contract, scenario)
    result = pipeline.run(*span(scenario, 5.9, 7.5))

    assert result.rejected == {}
    results = {e.trip_id: e for e in result.trip_events if e.kind == "start_result"}
    warned = {e.trip_id for e in result.trip_events if e.kind == "start_at_risk"}
    late = {trip_id for trip_id, e in results.items() if e.on_time is False}

    # The pipeline finds the faults from the positions alone.
    assert late == late_faults
    assert warned == late_faults | saved_faults
    assert all(results[trip_id].on_time is True for trip_id in saved_faults)
    assert all(e.evidence == "window_closed" for e in results.values() if not e.on_time)

    # Every warning comes before the deadline it warns about.
    for alert in result.alerts:
        if alert.severity == "warning":
            assert alert.deadline_ms is not None
            assert alert.ts_ms < alert.deadline_ms
            assert alert.money_at_risk_paise > 0

    # The money: it was above zero at some moment, and each figure follows the rule.
    starts = result.states_of("start_punctuality")
    assert max(state.damages_paise for state in starts) > 0
    final = starts[-1]
    opening = scenario.month
    assert final.trips_due == opening.opening_trips_due + len(results)
    assert final.trips_on_time == opening.opening_trips_on_time + len(results) - len(late)
    expected = punctuality_money(
        contract.start_punctuality,
        contract,
        final.monthly_fees_paise,
        final.trips_due,
        final.trips_on_time,
    )
    assert final.damages_paise == expected.damages_paise
    before = punctuality_money(
        contract.start_punctuality,
        contract,
        final.monthly_fees_paise,
        opening.opening_trips_due,
        opening.opening_trips_on_time,
    ).damages_paise
    punctuality = [e for e in result.ledger if e.kpi_id == "start_punctuality"]
    assert sum(entry.delta_paise for entry in punctuality) == final.damages_paise - before
    # The summary adds every rule: start punctuality and the overspeed charges.
    speeding = [e for e in result.ledger if e.kpi_id == "overspeed"]
    assert result.summaries[-1].total_paise == final.damages_paise + sum(
        e.delta_paise for e in speeding
    )

    # A warned bus that still left in time is reported as saved, with the money it kept.
    saved = [alert for alert in result.alerts if alert.severity == "saved"]
    assert {alert.trip_id for alert in saved} == saved_faults
    assert all(alert.money_at_risk_paise > 0 for alert in saved)
    losses = [
        alert
        for alert in result.alerts
        if alert.severity == "loss" and alert.rule_id == "start_punctuality"
    ]
    assert {alert.trip_id for alert in losses} == late_faults


def test_without_faults_no_trip_is_late_and_nobody_is_warned(
    contract: Contract, scenario: Scenario
) -> None:
    clean = replace(scenario, faults=())
    result = LocalPipeline(contract, clean).run(*span(clean, 5.9, 7.0))
    assert [e for e in result.trip_events if e.kind == "start_at_risk"] == []
    assert [e for e in result.trip_events if e.on_time is False] == []
    assert result.alerts == []
    # Every start on time moves the damages of the hard month down, never up.
    assert len(result.ledger) > 0
    assert all(entry.delta_paise < 0 for entry in result.ledger)


def test_bad_lines_are_counted_by_reason_and_change_nothing(
    contract: Contract, scenario: Scenario
) -> None:
    pipeline = LocalPipeline(contract, scenario)
    start, end = span(scenario, 6.0, 6.01)
    lines = [line for _, _, line in pipeline.simulator.packets(start, end)]
    assert pipeline.feed("not a packet") == []
    assert pipeline.feed(lines[0].replace("SY01EB", "SY02EB")) == []  # checksum now wrong
    pipeline.feed(lines[0])
    assert pipeline.feed(lines[0]) == []  # the same line again
    assert pipeline.result.rejected == {"bad_frame": 1, "bad_checksum": 1, "duplicate": 1}
