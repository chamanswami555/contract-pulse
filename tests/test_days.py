"""Day after day: later days, the night, a new month, and a restart of the engine."""

from __future__ import annotations

from contract_pulse.board import Board
from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import Alert, KpiState, TripEvent
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import DAY_MS, Scenario, build_plan
from contract_pulse.simulator import (
    SimClock,
    Simulator,
    daily_delay_s,
    real_seconds_until,
    sim_time_after,
)

HOUR_MS = 3_600_000
MINUTE_MS = 60_000


def test_the_plan_of_the_next_day_is_the_same_timetable_one_day_later(scenario: Scenario) -> None:
    today, tomorrow = build_plan(scenario, 0), build_plan(scenario, 1)
    assert len(today) == len(tomorrow)
    assert all(trip.trip_id.startswith("20261128-") for trip in today)
    assert all(trip.trip_id.startswith("20261129-") for trip in tomorrow)
    assert [t.scheduled_start_ms + DAY_MS for t in today] == [
        t.scheduled_start_ms for t in tomorrow
    ]
    assert scenario.day_index(tomorrow[0].scheduled_start_ms) == 1


def test_the_clock_spends_no_time_on_the_night(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    _opens, closes = scenario.service_window_ms(0)
    next_opens = scenario.service_window_ms(1)[0]
    real = {"now": 0.0}
    clock = SimClock(simulator, closes - 2 * MINUTE_MS, 60.0, now=lambda: real["now"])

    real["now"] = 1.0  # one real second is one simulated minute
    assert clock.span() == (closes - 2 * MINUTE_MS, closes - MINUTE_MS)
    real["now"] = 4.0  # past the end of the day's service: jump, nothing to generate
    assert clock.span() == (next_opens, next_opens)
    real["now"] = 5.0  # and on from the next morning
    assert clock.span() == (next_opens, next_opens + MINUTE_MS)


def test_a_clock_that_starts_in_the_night_starts_at_the_next_service(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    clock = SimClock(simulator, scenario.day_start_ms() + 2 * HOUR_MS, 10.0, now=lambda: 0.0)
    assert clock.sent_until_ms == scenario.service_window_ms(0)[0]


def test_later_days_get_their_faults_from_a_fixed_rule(scenario: Scenario) -> None:
    trips = build_plan(scenario, 1)
    delays = [
        daily_delay_s(t.trip_id, scenario.daily_late_share, scenario.daily_saved_share)
        for t in trips
    ]
    late = sum(1 for d in delays if d > 300) / len(trips)
    saved = sum(1 for d in delays if 0 < d <= 300) / len(trips)
    assert 0.085 <= late <= 0.125  # the file asks for 0.105
    assert 0.025 <= saved <= 0.055  # the file asks for 0.04
    # The same day again gives the same faults; another day gives other ones.
    assert delays == [
        daily_delay_s(t.trip_id, scenario.daily_late_share, scenario.daily_saved_share)
        for t in build_plan(scenario, 1)
    ]
    other_day = [
        daily_delay_s(t.trip_id, scenario.daily_late_share, scenario.daily_saved_share)
        for t in build_plan(scenario, 2)
    ]
    assert other_day != delays


def test_the_pipeline_finds_the_late_starts_of_the_second_day(
    contract: Contract, scenario: Scenario
) -> None:
    pipeline = LocalPipeline(contract, scenario)
    day1 = scenario.day_start_ms(1)
    result = pipeline.run(day1 + int(5.9 * HOUR_MS), day1 + int(6.5 * HOUR_MS))

    decided_until = day1 + 6 * HOUR_MS + 24 * MINUTE_MS  # deadline passed, with the lateness
    first_trips = [
        t
        for t in build_plan(scenario, 1)
        if t.scheduled_start_ms <= decided_until and t.trip_id.endswith("-01")
    ]
    expected_late = {
        t.trip_id
        for t in first_trips
        if daily_delay_s(t.trip_id, scenario.daily_late_share, scenario.daily_saved_share) > 300
    }
    results = {e.trip_id: e for e in result.trip_events if e.kind == "start_result"}
    found_late = {
        trip_id
        for trip_id, e in results.items()
        if e.on_time is False and e.scheduled_start_ms <= decided_until
    }
    assert expected_late  # the second day has late starts in its first half hour
    assert found_late == expected_late
    assert all(trip_id.startswith("20261129-") for trip_id in results)
    # Nothing of the first day is judged: nobody watched it in this run.
    assert not any(trip_id.startswith("20261128-") for trip_id in results)


def result_event(number: int, start_ms: int, *, on_time: bool) -> TripEvent:
    return TripEvent(
        event_id=f"T{number}:start_result",
        kind="start_result",
        trip_id=f"T{number}",
        bus_id="EB-001",
        route_id="R1",
        depot_id="D1",
        scheduled_start_ms=start_ms,
        deadline_ms=start_ms + 300_000,
        ts_ms=start_ms + 300_000,
        on_time=on_time,
        delay_s=None,
        evidence="window_closed",
    )


def test_a_new_month_starts_from_zero(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    december = scenario.day_start_ms(3) + 6 * HOUR_MS  # 1 December, 06:00
    assert scenario.month_key(december) == "2026-12"
    out = engine.on_trip_event(result_event(1, december, on_time=False))
    state = next(e for e in out if isinstance(e, KpiState))
    assert (state.month, state.trips_due, state.trips_on_time) == ("2026-12", 1, 0)
    assert state.trips_left == len(build_plan(scenario)) * 31 - 1


def test_the_board_follows_the_new_month_and_ignores_a_late_state_of_the_old_one(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    engine = Engine(contract, scenario)
    november = scenario.day_start_ms(2) + 20 * HOUR_MS
    december = scenario.day_start_ms(3) + 6 * HOUR_MS
    old = engine.on_trip_event(result_event(1, november, on_time=True))
    new = engine.on_trip_event(result_event(2, december, on_time=False))
    for out in [*old, *new]:
        board.apply(out)
    # The new month has one trip. The old one had more than forty thousand.
    shot = board.snapshot()
    assert (shot["kpi"]["month"], shot["kpi"]["trips_due"]) == ("2026-12", 1)
    for out in old:  # a replay gives the state of the old month again
        board.apply(out)
    assert board.snapshot()["kpi"]["month"] == "2026-12"


def run_engine(engine: Engine, start_ms: int, numbers: range) -> tuple[list[KpiState], list[Alert]]:
    """Feed result facts as two input partitions would give them."""
    states: list[KpiState] = []
    alerts: list[Alert] = []
    for number in numbers:
        fact = result_event(number, start_ms + number * MINUTE_MS, on_time=number % 4 != 0)
        for out in engine.on_trip_event(fact, source=(number % 2, number // 2)):
            if isinstance(out, KpiState):
                states.append(out)
            elif isinstance(out, Alert):
                alerts.append(out)
    return states, alerts


def test_the_engine_continues_after_a_restart_and_counts_no_trip_twice(
    contract: Contract, scenario: Scenario
) -> None:
    start = scenario.day_start_ms() + 6 * HOUR_MS
    whole_run, _ = run_engine(Engine(contract, scenario), start, range(50))

    # The engine stops after fact 30. A new one starts, reads the saved states,
    # and is then given the whole input again, as after a restart.
    restarted = Engine(contract, scenario)
    restarted.restore(whole_run[:31])
    again, _ = run_engine(restarted, start, range(50))

    assert len(again) == 19  # only facts 31 to 49 are new
    assert again[-1].trips_due == whole_run[-1].trips_due
    assert again[-1].trips_on_time == whole_run[-1].trips_on_time
    assert again[-1].damages_paise == whole_run[-1].damages_paise
    assert again[-1].source_offsets == whole_run[-1].source_offsets == {"0": 24, "1": 24}


def test_with_nothing_saved_the_engine_starts_from_the_opening_figures(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    engine.restore([])
    states, _ = run_engine(engine, scenario.day_start_ms() + 6 * HOUR_MS, range(1))
    assert states[0].trips_due == scenario.month.opening_trips_due + 1


def test_the_board_starts_a_new_day_and_ignores_a_late_message_of_the_old_one(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    engine = Engine(contract, scenario)
    day0 = scenario.day_start_ms() + 6 * HOUR_MS
    day1 = scenario.day_start_ms(1) + 6 * HOUR_MS

    first_day = [result_event(n, day0 + n * MINUTE_MS, on_time=False) for n in range(3)]
    for fact in first_day:
        board.apply(fact)
        for out in engine.on_trip_event(fact):
            board.apply(out)
    shot = board.snapshot()
    assert (shot["today"]["late"], shot["starts"]["late"], len(shot["tape"])) == (3, 3, 3)

    next_day = result_event(10, day1, on_time=False)
    board.apply(next_day)
    for out in engine.on_trip_event(next_day):
        board.apply(out)
    shot = board.snapshot()
    assert (shot["today"]["late"], shot["starts"]["late"], shot["tape"]) == (1, 1, "l")
    assert len(shot["history"]) == 1

    # A message of the first day that comes late is not counted for the new day.
    straggler = result_event(4, day0 + 4 * MINUTE_MS, on_time=False)
    board.apply(straggler)
    assert board.snapshot()["starts"]["late"] == 1


def test_the_time_of_a_long_run_is_found_without_running_it(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    opens, closes = scenario.service_window_ms(0)
    service_ms = closes - opens
    speed = 60.0
    # Two whole days of service and ten minutes of the third, in real seconds.
    real_s = (2 * service_ms + 10 * MINUTE_MS) / (speed * 1000)
    reached = sim_time_after(simulator, opens, speed, real_s)
    assert reached == scenario.service_window_ms(2)[0] + 10 * MINUTE_MS
    assert real_seconds_until(simulator, opens, speed, reached) == real_s
    # Before the run began, and at its first moment, the clock is at the start.
    assert sim_time_after(simulator, opens, speed, -5.0) == opens
    assert sim_time_after(simulator, opens, speed, 0.0) == opens
    # A start time in the night is the next morning, as for the running clock.
    assert sim_time_after(simulator, closes + HOUR_MS, speed, 60.0) == (
        scenario.service_window_ms(1)[0] + HOUR_MS
    )


def test_a_clock_that_starts_again_is_where_the_first_clock_would_be(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    real = {"now": 0.0}
    first = SimClock(simulator, start, 10.0, now=lambda: real["now"])
    real["now"] = 3_000.0  # 50 real minutes at speed 10: 500 simulated minutes
    _from, first_now = first.span()
    again = SimClock(simulator, start, 10.0, now=lambda: 77.0, ran_for_s=3_000.0)
    assert again.sent_until_ms == first_now == start + 500 * MINUTE_MS
