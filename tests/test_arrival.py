"""Arrival punctuality: found from the positions, charged once with start punctuality."""

from __future__ import annotations

from dataclasses import replace

from contract_pulse.board import Board
from contract_pulse.contract import Contract
from contract_pulse.engine import Engine, punctuality_money, rupees
from contract_pulse.events import Alert, KpiState, LedgerEntry, MoneySummary, Position, TripEvent
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, Stop, Trip
from contract_pulse.simulator import slow_stretch
from contract_pulse.trips import TripMatcher

START = 1_795_912_200_000
HOUR_MS = 3_600_000
MINUTE_MS = 60_000
FEES = 3_300_000_000
ORIGIN = Stop("A", "A", 12.9500, 77.6000)
LAST = Stop("B", "B", 12.9900, 77.6000)
AT_ORIGIN = (12.9500, 77.6000)
ON_ROAD = (12.9700, 77.6000)
AT_LAST = (12.9900, 77.6000)
# A trip of 40 minutes. The relaxation is 10% of the trip time: 4 minutes.
PLANNED_S = 2400
DEADLINE_S = PLANNED_S + 240


def trip(planned_s: int = PLANNED_S) -> Trip:
    return Trip("T1", "B1", "R1", "D1", True, START, START + planned_s * 1000, ORIGIN, LAST)


def position(bus: str, at_s: int, where: tuple[float, float], speed: float) -> Position:
    ts_ms = START + at_s * 1000
    return Position(
        event_id=f"{bus}:{ts_ms}", bus_id=bus, imei="000000000000001", ts_ms=ts_ms,
        lat=where[0], lon=where[1], speed_kmh=speed, heading_deg=0.0,
        ignition=True, fix=True, live=True, seq=0,
    )  # fmt: skip


def matcher(plan: list[Trip], *, pct: float | None = 10.0, lateness_s: int = 0) -> TripMatcher:
    m = TripMatcher(
        plan,
        relaxation_s=300,
        warn_after_s=120,
        allowed_lateness_s=lateness_s,
        arrival_relaxation_pct=pct,
        arrival_relaxation_max_s=900,
    )
    m.on_position(position("B0", -120, AT_ORIGIN, 0))  # the stream began before the trip
    return m


def arrivals(m: TripMatcher, positions: list[Position]) -> list[TripEvent]:
    events: list[TripEvent] = []
    for p in positions:
        events.extend(m.on_position(p))
    return [e for e in events if e.kind == "arrival_result"]


def leaves_on_time(bus: str = "B1") -> list[Position]:
    return [position(bus, -30, AT_ORIGIN, 0), position(bus, 20, ON_ROAD, 22)]


def on_the_road(until_s: int, bus: str = "B1") -> list[Position]:
    return [position(bus, s, ON_ROAD, 22) for s in range(30, until_s + 1, 30)]


def test_a_bus_at_the_last_stop_at_the_end_of_the_relaxation_is_on_time() -> None:
    m = matcher([trip()])
    found = arrivals(
        m,
        [*leaves_on_time(), *on_the_road(DEADLINE_S - 30), position("B1", DEADLINE_S, AT_LAST, 0)],
    )
    assert [(e.trip_id, e.on_time, e.evidence) for e in found] == [("T1", True, "arrived")]
    assert found[0].deadline_ms == START + DEADLINE_S * 1000
    assert found[0].delay_s == 240  # against the planned arrival, before the relaxation
    assert found[0].event_id == "T1:arrival_result"


def test_a_bus_on_the_road_after_the_deadline_that_then_arrives_is_late() -> None:
    m = matcher([trip()], lateness_s=30)  # results wait 30 seconds for late packets
    found = arrivals(
        m,
        [
            *leaves_on_time(),
            *on_the_road(DEADLINE_S - 30),
            position("B1", DEADLINE_S + 1, ON_ROAD, 22),
            position("B1", DEADLINE_S + 11, AT_LAST, 0),
        ],
    )
    assert [(e.on_time, e.evidence) for e in found] == [(False, "arrived")]


def test_an_arrival_between_two_packets_around_the_deadline_gets_no_result() -> None:
    """On the road 5 seconds before the deadline, at the stop 5 seconds after it."""
    m = matcher([trip()])
    seen = [*leaves_on_time(), *on_the_road(DEADLINE_S - 30)]
    seen.append(position("B1", DEADLINE_S - 5, ON_ROAD, 22))
    assert arrivals(m, [*seen, position("B1", DEADLINE_S + 5, AT_LAST, 0)]) == []
    # The clock passes the deadline. The arrival stays without a result.
    assert arrivals(m, [position("B0", DEADLINE_S + 120, AT_ORIGIN, 0)]) == []


def test_a_bus_still_on_the_road_after_the_deadline_is_late_once() -> None:
    m = matcher([trip()])
    found = arrivals(m, [*leaves_on_time(), *on_the_road(DEADLINE_S + 60)])
    assert [(e.on_time, e.evidence) for e in found] == [(False, "not_arrived")]
    assert found[0].ts_ms == START + DEADLINE_S * 1000  # the moment the relaxation ended
    # When it reaches the stop later, the trip gets no second result.
    assert arrivals(m, [position("B1", DEADLINE_S + 90, AT_LAST, 0)]) == []


def test_the_relaxation_has_a_ceiling_of_fifteen_minutes() -> None:
    m = matcher([trip(planned_s=4 * 3600)])  # 10% of four hours is 24 minutes
    found = arrivals(m, [*leaves_on_time(), position("B1", 50, AT_LAST, 0)])
    assert found[0].deadline_ms == START + (4 * 3600 + 900) * 1000


def test_a_bus_that_went_silent_before_the_deadline_gets_no_result() -> None:
    m = matcher([trip()])
    seen = [*leaves_on_time(), *on_the_road(DEADLINE_S - 200)]
    # Another bus moves the clock past the deadline. Bus B1 sends nothing.
    other = [position("B0", s, AT_ORIGIN, 0) for s in range(DEADLINE_S - 100, DEADLINE_S + 200, 50)]
    assert arrivals(m, [*seen, *other]) == []
    # It is at the stop when it sends again. Nobody saw when it arrived.
    assert arrivals(m, [position("B1", DEADLINE_S + 300, AT_LAST, 0)]) == []


def test_a_silence_across_the_deadline_hides_the_arrival_time() -> None:
    m = matcher([trip()])
    seen = [*leaves_on_time(), *on_the_road(DEADLINE_S - 30)]
    # The next packet of the bus is after the deadline, at the stop, 90 seconds later.
    assert arrivals(m, [*seen, position("B1", DEADLINE_S + 60, AT_LAST, 0)]) == []


def test_a_start_that_nobody_watched_gives_no_arrival_result() -> None:
    m = matcher([trip()])
    # The first packet of the bus comes ten minutes after the planned start.
    late_join = [position("B1", s, ON_ROAD, 22) for s in range(600, DEADLINE_S + 120, 30)]
    assert arrivals(m, [*late_join, position("B1", DEADLINE_S + 150, AT_LAST, 0)]) == []


def test_without_the_arrival_rule_the_matcher_reports_no_arrival() -> None:
    m = matcher([trip()], pct=None)
    assert arrivals(m, [*leaves_on_time(), *on_the_road(DEADLINE_S + 60)]) == []


def arrival_fact(number: int, start_ms: int, *, on_time: bool) -> TripEvent:
    return TripEvent(
        event_id=f"T{number}:arrival_result",
        kind="arrival_result",
        trip_id=f"T{number}",
        bus_id="EB-001",
        route_id="R1",
        depot_id="D1",
        scheduled_start_ms=start_ms,
        deadline_ms=start_ms + 2_640_000,
        ts_ms=start_ms + 2_640_000,
        on_time=on_time,
        delay_s=240,
        evidence="arrived" if on_time else "not_arrived",
    )


def with_arrivals_on_time(scenario: Scenario, on_time: int) -> Scenario:
    return replace(scenario, month=replace(scenario.month, opening_arrivals_on_time=on_time))


def start_damages(contract: Contract, scenario: Scenario) -> int:
    opening = scenario.month
    return punctuality_money(
        contract.start_punctuality, contract, FEES,
        opening.opening_trips_due, opening.opening_trips_on_time,
    ).damages_paise  # fmt: skip


def test_the_contract_file_carries_the_arrival_rule(contract: Contract) -> None:
    rule = contract.arrival_punctuality
    assert rule is not None
    assert (float(rule.guaranteed_pct), float(rule.relaxation_pct_of_trip)) == (80.0, 10.0)
    assert rule.relaxation_max_s == 900


def test_an_arrival_moves_the_arrival_rule_and_no_other(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    out = engine.on_trip_event(arrival_fact(1, start, on_time=True))
    state = next(e for e in out if isinstance(e, KpiState))
    opening = scenario.month
    assert state.kpi_id == "arrival_punctuality"
    assert state.trips_due == opening.opening_trips_due + 1
    assert state.trips_on_time == opening.opening_arrivals_on_time + 1
    assert state.guaranteed_pct == "80.00"
    assert not any(isinstance(e, Alert) for e in out)
    summary = next(e for e in out if isinstance(e, MoneySummary))
    # The demo month meets the arrival rule, so the total is the start damages alone.
    assert state.damages_paise == 0
    assert summary.total_paise == start_damages(contract, scenario)
    assert [(i["id"], i["note"]) for i in summary.items][:2] == [
        ("start_punctuality", ""),
        ("arrival_punctuality", ""),
    ]


def test_the_same_arrival_twice_is_counted_once(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    fact = arrival_fact(1, scenario.day_start_ms() + 6 * HOUR_MS, on_time=False)
    assert engine.on_trip_event(fact) != []
    assert engine.on_trip_event(fact) == []


def test_a_late_arrival_below_the_guarantee_costs_money_with_its_clause(
    contract: Contract, scenario: Scenario
) -> None:
    due = scenario.month.opening_trips_due
    exactly_80 = with_arrivals_on_time(scenario, due * 80 // 100)
    engine = Engine(contract, exactly_80)
    out = engine.on_trip_event(
        arrival_fact(1, scenario.day_start_ms() + 6 * HOUR_MS, on_time=False)
    )
    state = next(e for e in out if isinstance(e, KpiState))
    entry = next(e for e in out if isinstance(e, LedgerEntry))
    assert contract.arrival_punctuality is not None
    expected = punctuality_money(
        contract.arrival_punctuality, contract, FEES, due + 1, due * 80 // 100
    ).damages_paise
    assert expected > 0
    assert state.damages_paise == entry.delta_paise == expected
    assert (entry.kpi_id, entry.clause, entry.trip_id) == ("arrival_punctuality", "20.4", "T1")
    assert "Arrival Punctuality" in entry.explain


def test_start_and_arrival_are_both_charged_under_one_cap(
    contract: Contract, scenario: Scenario
) -> None:
    due = scenario.month.opening_trips_due
    start = scenario.day_start_ms() + 6 * HOUR_MS
    start_money = start_damages(contract, scenario)
    cap = FEES * 10 // 100

    def summary_with(arrivals_on_time: int) -> tuple[MoneySummary, int]:
        engine = Engine(contract, with_arrivals_on_time(scenario, arrivals_on_time))
        out = engine.on_trip_event(arrival_fact(1, start, on_time=True))
        assert contract.arrival_punctuality is not None
        arrival_money = punctuality_money(
            contract.arrival_punctuality, contract, FEES, due + 1, arrivals_on_time + 1
        ).damages_paise
        return next(e for e in out if isinstance(e, MoneySummary)), arrival_money

    # Both below their level: each is charged, and the note says what the proviso is worth.
    summary, arrival_money = summary_with(due * 76 // 100)
    assert arrival_money > start_money > 0 and start_money + arrival_money < cap
    assert summary.total_paise == start_money + arrival_money
    notes = {i["id"]: i["note"] for i in summary.items}
    assert notes["start_punctuality"] == ""
    assert "clause 20.4.5" in notes["arrival_punctuality"]
    assert f"{rupees(start_money)} less" in notes["arrival_punctuality"]
    assert [i["capped"] for i in summary.items[:2]] == [False, False]

    # Together above the cap of clause 20.10: the total stops at the cap, for both rules.
    summary, arrival_money = summary_with(due * 72 // 100)
    assert arrival_money < cap < start_money + arrival_money
    assert summary.total_paise == cap
    assert [i["capped"] for i in summary.items[:2]] == [True, True]
    assert f"{rupees(cap - arrival_money)} less" in summary.items[1]["note"]

    # Only the start rule below its level: nothing to note.
    summary, arrival_money = summary_with(due * 85 // 100)
    assert arrival_money == 0 and summary.total_paise == start_money
    assert [i["note"] for i in summary.items[:2]] == ["", ""]


def test_arrival_counts_continue_after_a_restart(contract: Contract, scenario: Scenario) -> None:
    start = scenario.day_start_ms() + 6 * HOUR_MS

    def run(engine: Engine, numbers: range) -> list[KpiState]:
        states: list[KpiState] = []
        for number in numbers:
            fact = arrival_fact(number, start + number * MINUTE_MS, on_time=number % 3 != 0)
            out = engine.on_trip_event(fact, source=(0, number))
            states.extend(e for e in out if isinstance(e, KpiState))
        return states

    whole_run = run(Engine(contract, scenario), range(30))
    restarted = Engine(contract, scenario)
    restarted.restore(whole_run[:12])
    again = run(restarted, range(30))  # the whole input again, as after a restart
    assert len(again) == 18
    assert (again[-1].trips_due, again[-1].trips_on_time) == (
        whole_run[-1].trips_due,
        whole_run[-1].trips_on_time,
    )


def test_arrivals_of_a_new_month_start_from_zero(contract: Contract, scenario: Scenario) -> None:
    december = scenario.day_start_ms(3) + 6 * HOUR_MS
    out = Engine(contract, scenario).on_trip_event(arrival_fact(1, december, on_time=True))
    state = next(e for e in out if isinstance(e, KpiState))
    assert (state.month, state.trips_due, state.trips_on_time) == ("2026-12", 1, 1)


def test_the_time_of_a_summary_never_goes_back(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    newer = engine.on_trip_event(arrival_fact(2, start + 10 * MINUTE_MS, on_time=True))
    older = engine.on_trip_event(arrival_fact(1, start, on_time=False))
    first = next(e for e in newer if isinstance(e, MoneySummary))
    second = next(e for e in older if isinstance(e, MoneySummary))
    assert second.as_of_ms == first.as_of_ms
    board = Board(scenario.utc_offset_minutes)
    board.apply(first)
    board.apply(second)
    # A reader that keeps the newest summary keeps the one with both arrivals in it.
    assert board.snapshot()["summary"]["event_id"] == second.event_id != first.event_id


def test_the_big_figures_of_the_screen_stay_with_start_punctuality(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    for out in engine.on_trip_event(arrival_fact(1, start, on_time=True)):
        board.apply(out)
    shot = board.snapshot()
    assert shot["kpi"] is None  # an arrival state is not the state behind the big figures
    assert shot["summary"]["items"][1]["id"] == "arrival_punctuality"


def test_the_pipeline_finds_the_slow_trips_of_the_second_day(
    contract: Contract, scenario: Scenario
) -> None:
    pipeline = LocalPipeline(contract, scenario)
    day1 = scenario.day_start_ms(1)
    result = pipeline.run(day1 + int(5.9 * HOUR_MS), day1 + int(8.0 * HOUR_MS))
    found = {e.trip_id: e.on_time for e in result.trip_events if e.kind == "arrival_result"}

    # What the generator did, against the same deadline. An arrival closer than
    # 15 seconds to the deadline is left out: a packet comes every 10 seconds.
    decided_until = day1 + int(7.9 * HOUR_MS)
    expected: dict[str, bool] = {}
    for bus in scenario.buses:
        for actual in pipeline.simulator.actual_trips(bus.bus_id):
            planned = actual.trip
            if planned.scheduled_start_ms < day1:
                continue
            planned_ms = planned.scheduled_end_ms - planned.scheduled_start_ms
            deadline_ms = planned.scheduled_end_ms + min(planned_ms // 10, 900_000)
            if deadline_ms > decided_until or abs(actual.end_ms - deadline_ms) < 15_000:
                continue
            expected[planned.trip_id] = actual.end_ms <= deadline_ms

    slow = {t for t in expected if slow_stretch(t, scenario.daily_slow_share) > 1.0}
    assert slow and all(expected[t] is False for t in slow)
    assert {t: found.get(t) for t in expected} == expected
    assert sum(expected.values()) > len(expected) // 2  # most trips arrive in time


def start_fact(number: int, start_ms: int, *, on_time: bool) -> TripEvent:
    return TripEvent(
        event_id=f"S{number}:start_result", kind="start_result", trip_id=f"S{number}",
        bus_id="EB-001", route_id="R1", depot_id="D1", scheduled_start_ms=start_ms,
        deadline_ms=start_ms + 300_000, ts_ms=start_ms + 300_000, on_time=on_time,
        delay_s=None, evidence="window_closed",
    )  # fmt: skip


def test_at_the_cap_a_late_start_moves_no_money_anywhere(
    contract: Contract, scenario: Scenario
) -> None:
    """Both rules are 6% below their level: together above the cap of 10% of the fees."""
    due = scenario.month.opening_trips_due
    month = replace(
        scenario.month,
        opening_trips_on_time=due * 84 // 100,
        opening_arrivals_on_time=due * 74 // 100,
    )
    engine = Engine(contract, replace(scenario, month=month))
    start = scenario.day_start_ms() + 6 * HOUR_MS
    cap = FEES * 10 // 100
    for number in range(20):
        out = engine.on_trip_event(start_fact(number, start + number * MINUTE_MS, on_time=False))
        assert not any(isinstance(e, LedgerEntry) for e in out)  # the total did not move
        alert = next(e for e in out if isinstance(e, Alert))
        assert (alert.severity, alert.money_at_risk_paise) == ("notice", 0)
        summary = next(e for e in out if isinstance(e, MoneySummary))
        assert summary.total_paise == cap
    # A warning at the cap says the truth too: this start can cost nothing more.
    at_risk = replace(start_fact(99, start, on_time=False), event_id="S99:start_at_risk",
                      kind="start_at_risk", on_time=None)  # fmt: skip
    (warning,) = engine.on_trip_event(at_risk)
    assert isinstance(warning, Alert) and warning.money_at_risk_paise == 0


def test_the_best_month_end_counts_every_rule(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    speeding = replace(start_fact(1, start, on_time=False), event_id="S1:overspeed:1",
                       kind="overspeed", on_time=None)  # fmt: skip
    engine.on_trip_event(speeding)
    out = engine.on_trip_event(start_fact(2, start, on_time=False))
    summary = next(e for e in out if isinstance(e, MoneySummary))
    opening = scenario.month
    left = opening.scheduled_trips - opening.opening_trips_due - 1
    best_start = punctuality_money(
        contract.start_punctuality, contract, FEES,
        opening.scheduled_trips, opening.opening_trips_on_time + left,
    ).damages_paise  # fmt: skip
    # What is charged for an event stays. The arrival rule is met and stays met.
    assert summary.best_total_paise == best_start + 300_000
    assert 0 < summary.best_total_paise < summary.total_paise
