"""The overspeed infraction: found from the positions, charged by the contract file."""

from __future__ import annotations

from dataclasses import replace

from contract_pulse.contract import Contract
from contract_pulse.engine import Engine, punctuality_money
from contract_pulse.events import Alert, LedgerEntry, MoneySummary, Position, TripEvent
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, Stop, Trip, build_plan
from contract_pulse.simulator import Simulator, overspeed_leg
from contract_pulse.trips import TripMatcher

START = 1_795_912_200_000
ORIGIN = Stop("A", "A", 12.9500, 77.6000)
FAR = Stop("B", "B", 12.9900, 77.6000)
AT_STOP = (12.9500, 77.6000)
AWAY = (12.9520, 77.6000)
TRIP = Trip("T1", "B1", "R1", "D1", True, START, START + 2_400_000, ORIGIN, FAR)
FEES = 3_300_000_000


def position(at_s: int, where: tuple[float, float], speed: float) -> Position:
    ts_ms = START + at_s * 1000
    return Position(
        event_id=f"B1:{ts_ms}", bus_id="B1", imei="000000000000001", ts_ms=ts_ms,
        lat=where[0], lon=where[1], speed_kmh=speed, heading_deg=0.0,
        ignition=True, fix=True, live=True, seq=0,
    )  # fmt: skip


def matcher(limit: float | None = 50.0) -> TripMatcher:
    return TripMatcher(
        [TRIP], relaxation_s=300, warn_after_s=120, overspeed_kmh=limit, overspeed_min_s=20
    )


def speeds(m: TripMatcher, series: list[tuple[int, float]]) -> list[TripEvent]:
    events: list[TripEvent] = []
    for at_s, speed in series:
        events.extend(m.on_position(position(at_s, AWAY, speed)))
    return [e for e in events if e.kind == "overspeed"]


def depart(m: TripMatcher) -> None:
    m.on_position(position(-60, AT_STOP, 0))
    m.on_position(position(-10, AT_STOP, 0))
    m.on_position(position(10, AWAY, 22))


def test_twenty_seconds_above_the_limit_is_one_event() -> None:
    m = matcher()
    depart(m)
    found = speeds(m, [(100, 62), (110, 62), (120, 62), (130, 62), (140, 62)])
    assert len(found) == 1
    event = found[0]
    assert event.ts_ms == START + 120_000  # the moment the 20 seconds were full
    assert event.delay_s == 20
    assert event.trip_id == "T1"
    assert "62 km/h" in event.evidence and "limit 50 km/h" in event.evidence


def test_a_short_burst_is_not_an_event() -> None:
    m = matcher()
    depart(m)
    assert speeds(m, [(100, 62), (110, 62), (120, 40), (130, 62), (140, 40)]) == []


def test_a_second_episode_is_a_second_event() -> None:
    m = matcher()
    depart(m)
    series = [(100, 62), (110, 62), (120, 62), (130, 30), (200, 70), (210, 70), (220, 70)]
    found = speeds(m, series)
    assert [e.ts_ms for e in found] == [START + 120_000, START + 220_000]
    assert found[0].event_id != found[1].event_id


def test_no_event_at_the_limit_before_a_trip_or_without_a_rule() -> None:
    m = matcher()
    depart(m)
    assert speeds(m, [(100, 50), (110, 50), (120, 50), (130, 50)]) == []  # at the limit, not above
    unseen = matcher()  # never seen at its first stop, so it has not started a trip
    assert speeds(unseen, [(0, 62), (10, 62), (20, 62), (30, 62)]) == []
    no_rule = matcher(limit=None)
    depart(no_rule)
    assert speeds(no_rule, [(100, 90), (110, 90), (120, 90), (130, 90)]) == []


def overspeed_fact(number: int) -> TripEvent:
    ts_ms = START + number * 60_000
    return TripEvent(
        event_id=f"T{number}:overspeed:{ts_ms}", kind="overspeed", trip_id=f"T{number}",
        bus_id="EB-001", route_id="R1", depot_id="D1", scheduled_start_ms=ts_ms,
        deadline_ms=ts_ms, ts_ms=ts_ms, on_time=None, delay_s=20,
        evidence="62 km/h for 20 s, limit 50 km/h",
    )  # fmt: skip


def speeding_row(summary: MoneySummary) -> dict:  # type: ignore[type-arg]
    return next(item for item in summary.items if item["id"] == "overspeed")


def test_an_overspeed_event_costs_the_amount_in_the_contract_file(
    contract: Contract, scenario: Scenario
) -> None:
    assert contract.overspeed is not None and contract.overspeed.amount_paise == 300_000
    engine = Engine(contract, scenario)
    entry, alert, summary = engine.on_trip_event(overspeed_fact(1))
    assert isinstance(entry, LedgerEntry) and isinstance(alert, Alert)
    assert isinstance(summary, MoneySummary)
    assert (entry.kpi_id, entry.delta_paise, entry.clause) == (
        "overspeed", 300_000, "Schedule S, Table E"
    )  # fmt: skip
    assert (alert.rule_id, alert.severity, alert.money_at_risk_paise) == (
        "overspeed", "loss", 300_000
    )  # fmt: skip

    opening = scenario.month
    punctuality = punctuality_money(
        contract.start_punctuality, contract, FEES,
        opening.opening_trips_due, opening.opening_trips_on_time,
    ).damages_paise  # fmt: skip
    assert summary.total_paise == punctuality + 300_000
    assert [item["id"] for item in summary.items] == [
        "start_punctuality",
        "arrival_punctuality",
        "overspeed",
        "data_availability",
        "trip_frequency",
    ]
    assert speeding_row(summary)["money_paise"] == 300_000
    assert summary.counters["overspeed"] == 1


def test_overspeeding_is_in_a_category_without_a_cap(
    contract: Contract, scenario: Scenario
) -> None:
    assert contract.overspeed is not None and contract.overspeed.capped is False
    engine = Engine(contract, scenario)
    out: list = []  # type: ignore[type-arg]
    for number in range(551):  # 5% of the fees would be passed by the 551st event
        out = engine.on_trip_event(overspeed_fact(number))
    entry, alert, summary = out
    assert entry.delta_paise == 300_000 and entry.damages_paise == 551 * 300_000
    assert alert.severity == "loss"
    assert (speeding_row(summary)["money_paise"], speeding_row(summary)["capped"]) == (
        551 * 300_000,
        False,
    )


def test_charges_of_a_capped_category_stop_at_five_percent_of_the_fees(
    contract: Contract, scenario: Scenario
) -> None:
    assert contract.overspeed is not None
    capped_rule = replace(contract.overspeed, capped=True)
    engine = Engine(replace(contract, overspeed=capped_rule), scenario)
    cap = FEES * 5 // 100  # Rs 16.5 lakh: reached by the 550th event
    out: list = []  # type: ignore[type-arg]
    for number in range(551):
        out = engine.on_trip_event(overspeed_fact(number))
    entry, alert, summary = out
    assert entry.delta_paise == 0 and entry.damages_paise == cap
    assert alert.severity == "notice"
    assert speeding_row(summary) == {
        **speeding_row(summary), "money_paise": cap, "capped": True, "value": "551 this month"
    }  # fmt: skip


def test_the_engine_keeps_the_infraction_count_over_a_restart(
    contract: Contract, scenario: Scenario
) -> None:
    first = Engine(contract, scenario)
    saved = [first.on_trip_event(overspeed_fact(n), source=(0, n))[2] for n in range(3)]
    second = Engine(contract, scenario)
    second.restore(saved)
    assert second.on_trip_event(overspeed_fact(1), source=(0, 1)) == []  # counted before
    _, _, summary = second.on_trip_event(overspeed_fact(3), source=(0, 3))
    assert summary.counters["overspeed"] == 4
    assert speeding_row(summary)["money_paise"] == 4 * 300_000


def test_the_pipeline_finds_an_overspeed_episode_of_the_generator(
    contract: Contract, scenario: Scenario
) -> None:
    """Take a trip of day 0 that the generator drives too fast, and watch it."""
    legs = len(scenario.routes[0].stops) - 1
    trip = next(
        t
        for t in build_plan(scenario)
        if overspeed_leg(t.trip_id, scenario.overspeed_share, legs) is not None
        and t.trip_id not in {f.trip_id for f in scenario.faults}
    )
    pipeline = LocalPipeline(contract, scenario)
    result = pipeline.run(trip.scheduled_start_ms - 300_000, trip.scheduled_end_ms)
    found = [e for e in result.trip_events if e.kind == "overspeed" and e.trip_id == trip.trip_id]
    assert len(found) == 1
    # The device reports a speed that moves a little around 62 km/h, always above the limit.
    reported = int(found[0].evidence.split(" km/h")[0])
    assert 54 <= reported <= 70 and "limit 50 km/h" in found[0].evidence
    charged = [e for e in result.ledger if e.kpi_id == "overspeed" and e.trip_id == trip.trip_id]
    assert [e.delta_paise for e in charged] == [300_000]


def test_every_overspeed_episode_of_a_day_is_long_enough_to_be_found(scenario: Scenario) -> None:
    """The generator must not make an episode that a stop cuts short."""
    simulator = Simulator(scenario)
    legs = len(scenario.routes[0].stops) - 1
    flagged = [
        t
        for t in build_plan(scenario)
        if overspeed_leg(t.trip_id, scenario.overspeed_share, legs) is not None
    ]
    assert 15 <= len(flagged) <= 55  # the file asks for 2 percent of 1,640 trips
    by_id = {bus.bus_id: bus for bus in scenario.buses}
    for trip in flagged[:10]:
        actual = next(
            a for a in simulator.actual_trips(trip.bus_id) if a.trip.trip_id == trip.trip_id
        )
        above = [
            second
            for second in range(0, int((actual.end_ms - actual.start_ms) / 1000))
            if simulator.state_at(by_id[trip.bus_id], actual.start_ms + second * 1000).speed_kmh
            > 50
        ]
        assert len(above) == 45 and above[-1] - above[0] == 44  # one unbroken run of 45 seconds


def test_the_reported_speed_moves_a_little_and_the_bus_does_not(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    day = scenario.day_start_ms()
    bus = scenario.buses[0]
    speeds = set()
    places = []
    for second in range(6 * 3600 + 600, 6 * 3600 + 1500, 10):
        state = simulator.state_at(bus, day + second * 1000)
        places.append((state.lat, state.lon))
        if state.speed_kmh > 0:
            speeds.add(state.speed_kmh)
    cruise = scenario.route(bus.route_id).cruise_kmh
    assert len(speeds) > 5  # not one fixed number
    assert all(0.88 * cruise - 0.1 <= s <= 1.12 * cruise + 0.1 for s in speeds)
    # The same run again gives the same speeds and places: the wobble is not random.
    again = [
        simulator.state_at(bus, day + s * 1000) for s in range(6 * 3600 + 600, 6 * 3600 + 1500, 10)
    ]
    assert [(a.lat, a.lon) for a in again] == places
