"""Trip frequency (clause 20.5): measured and shown, with no change to any money."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import MoneySummary, TripEvent
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, Trip, build_plan

HOUR_MS = 3_600_000
WAIT_MS = 1_800_000  # due_after_s of the contract file


def fact(trip: Trip, kind: str, ts_ms: int, on_time: bool | None = None) -> TripEvent:
    return TripEvent(
        event_id=f"{trip.trip_id}:{kind}",
        kind=kind,
        trip_id=trip.trip_id,
        bus_id=trip.bus_id,
        route_id=trip.route_id,
        depot_id=trip.depot_id,
        scheduled_start_ms=trip.scheduled_start_ms,
        deadline_ms=trip.scheduled_start_ms + 300_000,
        ts_ms=ts_ms,
        on_time=on_time,
        delay_s=0,
        evidence="test",
    )


def frequency(events: list[Any]) -> dict[str, Any]:
    summary = [event for event in events if isinstance(event, MoneySummary)][-1]
    item = next(item for item in summary.items if item["id"] == "trip_frequency")
    return {**item, **{k: v for k, v in summary.counters.items() if k.startswith("freq_")}}


def morning(contract: Contract, scenario: Scenario, until_h: float = 7.5) -> LocalPipeline:
    pipeline = LocalPipeline(contract, scenario)
    day = scenario.day_start_ms()
    pipeline.run(day + int(5.9 * HOUR_MS), day + int(until_h * HOUR_MS))
    return pipeline


def test_the_indicator_is_shown_and_is_not_charged(contract: Contract, scenario: Scenario) -> None:
    result = morning(contract, scenario).result
    shown = frequency(result.summaries)
    assert (shown["clause"], shown["target"]) == ("20.5", "94.0% or more")
    assert shown["charged"] is False and shown["money_paise"] == 0
    assert shown["freq_scheduled"] > 0
    assert shown["freq_completed"] == shown["freq_scheduled"]  # nobody skips a trip in the demo
    assert shown["value"] == "100.00%"


def test_the_money_is_the_same_with_and_without_the_indicator(
    contract: Contract, scenario: Scenario
) -> None:
    with_it = morning(contract, scenario).result
    without = morning(replace(contract, trip_frequency=None), scenario).result
    # The indicator adds summaries of its own. The money in them is the money of the others.
    assert {s.total_paise for s in with_it.summaries} == {s.total_paise for s in without.summaries}
    assert with_it.summaries[-1].total_paise == without.summaries[-1].total_paise
    assert with_it.summaries[-1].best_total_paise == without.summaries[-1].best_total_paise
    assert with_it.ledger == without.ledger
    assert with_it.alerts == without.alerts
    assert with_it.kpi_states == without.kpi_states


def due_trips(scenario: Scenario, begin_ms: int, clock_ms: int) -> list[Trip]:
    """The trips of the plan that are counted, for a begin of the count and a clock."""
    return [
        trip
        for trip in build_plan(scenario)
        if trip.scheduled_start_ms >= begin_ms and trip.scheduled_end_ms + WAIT_MS <= clock_ms
    ]


def a_later_trip(scenario: Scenario, clock_ms: int, skip: int = 0) -> Trip:
    """A trip that is not due at this moment: its fact only moves the clock."""
    later = [t for t in build_plan(scenario) if t.scheduled_end_ms + WAIT_MS > clock_ms + 600_000]
    return later[skip]


def begun(contract: Contract, scenario: Scenario, begin_ms: int) -> Engine:
    engine = Engine(contract, scenario)
    engine.on_trip_event(fact(a_later_trip(scenario, begin_ms), "start_at_risk", begin_ms))
    return engine


def test_a_trip_that_is_not_seen_at_its_last_stop_lowers_the_value(
    contract: Contract, scenario: Scenario
) -> None:
    begin = scenario.day_start_ms() + 5 * HOUR_MS
    clock = scenario.day_start_ms() + 8 * HOUR_MS
    engine = begun(contract, scenario, begin)
    due = due_trips(scenario, begin, clock)
    assert len(due) >= 10
    for trip in due[:-1]:  # all but one are seen at their last stop
        engine.on_trip_event(fact(trip, "trip_completed", trip.scheduled_end_ms))
    out = engine.on_trip_event(fact(a_later_trip(scenario, clock), "start_result", clock, True))
    shown = frequency(out)
    assert (shown["freq_scheduled"], shown["freq_completed"]) == (len(due), len(due) - 1)
    assert shown["value"] != "100.00%" and shown["value"].endswith("%")
    assert shown["money_paise"] == 0  # measured only: whatever the value, no money


def test_a_trip_that_comes_in_after_the_wait_is_still_counted(
    contract: Contract, scenario: Scenario
) -> None:
    begin = scenario.day_start_ms() + 5 * HOUR_MS
    clock = scenario.day_start_ms() + 8 * HOUR_MS
    engine = begun(contract, scenario, begin)
    due = due_trips(scenario, begin, clock)
    out = engine.on_trip_event(fact(a_later_trip(scenario, clock), "start_result", clock, True))
    assert (frequency(out)["freq_scheduled"], frequency(out)["freq_completed"]) == (len(due), 0)
    out = []
    for trip in due:  # all come in late, after they were counted as scheduled
        out = engine.on_trip_event(fact(trip, "trip_completed", clock))
    assert (frequency(out)["freq_scheduled"], frequency(out)["freq_completed"]) == (
        len(due),
        len(due),
    )


def test_trips_that_began_before_the_count_began_are_not_counted(
    contract: Contract, scenario: Scenario
) -> None:
    begin = scenario.day_start_ms() + int(6.5 * HOUR_MS)  # half an hour into the service
    clock = scenario.day_start_ms() + 9 * HOUR_MS
    engine = begun(contract, scenario, begin)
    every = due_trips(scenario, 0, clock)
    counted = due_trips(scenario, begin, clock)
    assert 0 < len(counted) < len(every)
    for trip in every:  # also the trips that began before the count
        engine.on_trip_event(fact(trip, "trip_completed", max(begin, trip.scheduled_end_ms)))
    out = engine.on_trip_event(fact(a_later_trip(scenario, clock), "start_result", clock, True))
    shown = frequency(out)
    assert (shown["freq_scheduled"], shown["freq_completed"]) == (len(counted), len(counted))


def test_the_same_fact_twice_is_counted_one_time(contract: Contract, scenario: Scenario) -> None:
    begin = scenario.day_start_ms() + 5 * HOUR_MS
    clock = scenario.day_start_ms() + 8 * HOUR_MS
    engine = begun(contract, scenario, begin)
    due = due_trips(scenario, begin, clock)
    for trip in [*due, *due]:
        engine.on_trip_event(fact(trip, "trip_completed", trip.scheduled_end_ms))
    out = engine.on_trip_event(fact(a_later_trip(scenario, clock), "start_result", clock, True))
    assert (frequency(out)["freq_scheduled"], frequency(out)["freq_completed"]) == (
        len(due),
        len(due),
    )


def test_an_engine_that_starts_again_goes_on_with_its_counts(
    contract: Contract, scenario: Scenario
) -> None:
    day = scenario.day_start_ms()
    whole = morning(contract, scenario, until_h=9.0).result
    first = LocalPipeline(contract, scenario)
    first.run(day + int(5.9 * HOUR_MS), day + int(7.5 * HOUR_MS))
    again = Engine(contract, scenario)
    again.restore([*first.result.kpi_states, *first.result.summaries])
    first.engine = again  # the block starts again; the trip matcher and the gate go on
    first.run(day + int(7.5 * HOUR_MS), day + 9 * HOUR_MS)
    one, two = frequency(whole.summaries), frequency(first.result.summaries)
    assert (two["freq_scheduled"], two["freq_completed"]) == (
        one["freq_scheduled"],
        one["freq_completed"],
    )
    assert two["freq_from_ms"] == one["freq_from_ms"]
    assert first.result.summaries[-1].total_paise == whole.summaries[-1].total_paise


def test_trips_seen_early_before_a_restart_are_counted_by_their_number_only(
    contract: Contract, scenario: Scenario
) -> None:
    begin = scenario.day_start_ms() + 5 * HOUR_MS
    clock = scenario.day_start_ms() + 8 * HOUR_MS
    due = due_trips(scenario, begin, clock)[:5]
    last_due = max(trip.scheduled_end_ms for trip in due) + WAIT_MS
    counted = due_trips(scenario, begin, last_due)
    first = begun(contract, scenario, begin)
    out: list[Any] = []
    for trip in due[:3]:  # three are seen at their last stop before they are due
        out = first.on_trip_event(fact(trip, "trip_completed", begin + 1))
    assert frequency(out)["freq_early"] == 3
    again = Engine(contract, scenario)
    again.restore([event for event in out if isinstance(event, MoneySummary)])
    # After the restart nobody else is seen at a last stop. Three trips are counted, not more.
    later = a_later_trip(scenario, last_due)
    shown = frequency(again.on_trip_event(fact(later, "start_result", last_due, True)))
    assert (shown["freq_scheduled"], shown["freq_completed"]) == (len(counted), 3)
    assert shown["freq_early"] == 0
