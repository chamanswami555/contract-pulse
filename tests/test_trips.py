from __future__ import annotations

from contract_pulse.events import Position, TripEvent
from contract_pulse.scenario import Stop, Trip
from contract_pulse.trips import TripMatcher

START = 1_795_912_200_000
ORIGIN = Stop("A", "A", 12.9500, 77.6000)
FAR = Stop("B", "B", 12.9600, 77.6000)
AT_STOP = (12.9500, 77.6000)
AWAY = (12.9510, 77.6000)  # about 111 m north of the stop


def trip(number: int, bus: str, start_ms: int) -> Trip:
    return Trip(
        trip_id=f"T{number}",
        bus_id=bus,
        route_id="R1",
        depot_id="D1",
        outbound=True,
        scheduled_start_ms=start_ms,
        scheduled_end_ms=start_ms + 2_400_000,
        origin=ORIGIN,
        destination=FAR,
    )


def position(bus: str, at_s: float, where: tuple[float, float], speed: float) -> Position:
    ts_ms = START + int(at_s * 1000)
    return Position(
        event_id=f"{bus}:{ts_ms}",
        bus_id=bus,
        imei="000000000000001",
        ts_ms=ts_ms,
        lat=where[0],
        lon=where[1],
        speed_kmh=speed,
        heading_deg=0.0,
        ignition=True,
        fix=True,
        live=True,
        seq=0,
    )


def matcher(plan: list[Trip], *, lateness_s: int = 30) -> TripMatcher:
    m = TripMatcher(plan, relaxation_s=300, warn_after_s=120, allowed_lateness_s=lateness_s)
    # The stream began two minutes before the first trip: another bus was already sending.
    m.on_position(position("B0", -120, AT_STOP, 0))
    return m


def feed(m: TripMatcher, positions: list[Position]) -> list[TripEvent]:
    events: list[TripEvent] = []
    for p in positions:
        events.extend(m.on_position(p))
    return events


def kinds(events: list[TripEvent]) -> list[tuple[str, str, bool | None]]:
    return [(e.trip_id, e.kind, e.on_time) for e in events]


def test_a_bus_that_leaves_on_time() -> None:
    m = matcher([trip(1, "B1", START)])
    events = feed(m, [position("B1", -30, AT_STOP, 0), position("B1", 20, AWAY, 22)])
    assert kinds(events) == [("T1", "start_result", True)]
    assert events[0].delay_s == 20
    assert events[0].evidence == "departed"


def test_leaving_exactly_at_the_end_of_the_relaxation_is_on_time() -> None:
    m = matcher([trip(1, "B1", START)], lateness_s=0)
    events = feed(m, [position("B1", 0, AT_STOP, 0), position("B1", 300, AWAY, 22)])
    assert ("T1", "start_result", True) in kinds(events)
    assert ("T1", "start_result", False) not in kinds(events)


def test_a_bus_at_the_stop_one_second_after_the_relaxation_is_late() -> None:
    m = matcher([trip(1, "B1", START)])
    waiting = [position("B1", s, AT_STOP, 0) for s in range(0, 300, 30)]
    events = feed(m, [*waiting, position("B1", 301, AT_STOP, 0), position("B1", 311, AWAY, 22)])
    assert ("T1", "start_result", False) in kinds(events)
    assert ("T1", "start_result", True) not in kinds(events)
    result = next(e for e in events if e.kind == "start_result")
    assert (result.delay_s, result.evidence) == (311, "departed")


def test_a_bus_that_left_between_two_packets_around_the_deadline_gets_no_result() -> None:
    """At the stop at 4:55, on the road at 5:05. The deadline is 5:00: nobody saw the side."""
    m = matcher([trip(1, "B1", START)])
    waiting = [position("B1", s, AT_STOP, 0) for s in range(-5, 300, 10)]
    events = feed(m, [*waiting, position("B1", 305, AWAY, 22), *clock(400)])
    assert kinds(events) == [("T1", "start_at_risk", None), ("T1", "start_unknown", None)]


def test_a_bus_does_not_stay_on_a_trip_that_nobody_saw_it_leave_for() -> None:
    """Trip 2 gets a late result while the bus is still on trip 1. Then the device is
    silent over the turn. The bus must be matched again for trip 3."""
    hour = 3_600_000
    trip2 = Trip(
        "T2", "B1", "R1", "D1", False, START + hour, START + 2 * hour - 1_200_000, FAR, ORIGIN
    )
    trip3 = Trip(
        "T3", "B1", "R1", "D1", True, START + 2 * hour, START + 3 * hour - 1_200_000, ORIGIN, FAR
    )
    m = matcher([trip(1, "B1", START), trip2, trip3])
    on_trip_1 = [position("B1", -30, AT_STOP, 0), position("B1", 20, AWAY, 22)]
    # Still on the road of trip 1 when the deadline of trip 2 passes (1:05:00).
    slow = [position("B1", s, AWAY, 22) for s in range(30, 3950, 10)]
    events = feed(m, [*on_trip_1, *slow])
    assert ("T2", "start_result", False) in kinds(events)
    # Silent from 1:05:40 for ten minutes, over the arrival and the turn. Then on its way back.
    back = [position("B1", s, AWAY, 22) for s in range(4550, 7000, 10)]
    at_origin = [position("B1", s, AT_STOP, 0) for s in range(7000, 7210, 10)]
    events = feed(m, [*back, *at_origin, position("B1", 7215, AWAY, 22)])
    assert ("T3", "start_result", True) in kinds(events)
    assert ("T3", "start_result", False) not in kinds(events)


def test_a_bus_that_stays_is_warned_then_counted_late_then_seen_leaving() -> None:
    # The bus has a next trip an hour later. It stays on its late trip until then.
    m = matcher([trip(1, "B1", START), trip(2, "B1", START + 3_600_000)])
    waiting = [position("B1", s, AT_STOP, 0) for s in range(-10, 400, 10)]
    events = feed(m, waiting)
    assert kinds(events) == [("T1", "start_at_risk", None), ("T1", "start_result", False)]
    warning, result = events
    assert warning.ts_ms == START + 120_000
    assert warning.deadline_ms == START + 300_000
    assert result.ts_ms == START + 300_000
    assert result.evidence == "window_closed"

    later = feed(m, [position("B1", 420, AWAY, 22)])
    assert kinds(later) == [("T1", "departed_late", None)]
    assert later[0].delay_s == 420


def test_a_warned_bus_that_leaves_in_time_is_on_time() -> None:
    m = matcher([trip(1, "B1", START)])
    events = feed(
        m,
        [position("B1", s, AT_STOP, 0) for s in range(0, 200, 10)]
        + [position("B1", 210, AWAY, 22)]
        + [position("B1", s, AWAY, 22) for s in range(220, 400, 10)],
    )
    assert kinds(events) == [("T1", "start_at_risk", None), ("T1", "start_result", True)]


def test_the_result_waits_for_a_packet_that_is_a_little_late() -> None:
    """Bus B2's newer packets must not close B1's window before B1's packet arrives."""
    m = matcher([trip(1, "B1", START)])
    feed(m, [position("B1", 0, AT_STOP, 0)])
    early = feed(m, [position("B2", 320, AWAY, 22)])  # another bus, 20 s after the deadline
    assert [e for e in early if e.kind == "start_result"] == []
    late_arrival = feed(m, [position("B1", 295, AWAY, 22)])  # left in time, packet came late
    assert ("T1", "start_result", True) in kinds(late_arrival)


def test_an_older_packet_of_the_same_bus_does_not_count_as_leaving() -> None:
    m = matcher([trip(1, "B1", START), trip(2, "B1", START + 3_600_000)])
    feed(m, [position("B1", 0, AT_STOP, 0), position("B1", 10, AWAY, 22)])
    events = feed(m, [position("B1", 5, AT_STOP, 0), position("B1", 3, AWAY, 22)])
    assert events == []


def test_a_position_without_a_gps_fix_cannot_start_a_trip() -> None:
    m = matcher([trip(1, "B1", START)])
    no_fix = position("B1", 20, AWAY, 22)
    no_fix = Position(**{**{n: getattr(no_fix, n) for n in no_fix.__slots__}, "fix": False})
    events = feed(m, [position("B1", 0, AT_STOP, 0), no_fix])
    assert events == []


def test_a_bus_must_be_seen_at_the_stop_before_it_can_leave_it() -> None:
    m = matcher([trip(1, "B1", START)])
    assert feed(m, [position("B1", 20, AWAY, 22)]) == []


def test_a_trip_planned_before_the_stream_began_gets_no_result() -> None:
    """The stream starts 10 minutes after trip 1 was due: nobody saw that start."""
    m = TripMatcher(
        [trip(1, "B1", START), trip(2, "B1", START + 3_600_000)],
        relaxation_s=300,
        warn_after_s=120,
    )
    waiting = [position("B1", s, AT_STOP, 0) for s in range(600, 1200, 10)]
    assert feed(m, waiting) == []
    # The next trip of the same bus is watched as usual.
    at_stop = [position("B1", 3590, AT_STOP, 0)]
    events = feed(m, [*at_stop, position("B1", 3620, AWAY, 22)])
    assert kinds(events) == [("T2", "start_result", True)]


def test_the_clock_waits_for_every_partition_of_the_input() -> None:
    """While a reader catches up, partition 0 is read 20 minutes ahead of partition 1.

    Bus B1 lives in partition 1 and left on time. It must not be counted late
    only because the other partition was read first.
    """
    m = TripMatcher(
        [trip(1, "B1", START), trip(2, "B2", START)],
        relaxation_s=300,
        warn_after_s=120,
        lanes=2,
    )
    ahead: list[TripEvent] = []
    ahead.extend(m.on_position(position("B2", -30, AT_STOP, 0), lane=0))
    ahead.extend(m.on_position(position("B2", 15, AWAY, 22), lane=0))
    for second in range(30, 1200, 10):
        ahead.extend(m.on_position(position("B2", second, AWAY, 22), lane=0))
    # Nothing is said yet: the positions wait for the other partition.
    assert ahead == []

    behind: list[TripEvent] = []
    behind.extend(m.on_position(position("B1", -30, AT_STOP, 0), lane=1))
    behind.extend(m.on_position(position("B1", 20, AWAY, 22), lane=1))
    # Now both partitions have reached 0:20, and the facts come in time order.
    assert kinds(behind) == [("T2", "start_result", True), ("T1", "start_result", True)]


def two_lane_run(order: str) -> list[TripEvent]:
    """Four buses in two partitions, read in one of three ways.

    B1 and B4 are in different partitions and leave at the same second. B2 never
    leaves. B3 leaves at 2:04, after its warning.
    """
    m = TripMatcher(
        [trip(1, "B1", START), trip(2, "B2", START), trip(3, "B3", START), trip(4, "B4", START)],
        relaxation_s=300,
        warn_after_s=120,
        lanes=2,
    )
    lane_of = {"B1": 0, "B2": 1, "B3": 1, "B4": 1}
    packets = []
    for second in range(-30, 500, 10):
        packets.append(position("B4", second, AT_STOP if second < 10 else AWAY, 22))
        packets.append(position("B1", second, AT_STOP if second < 10 else AWAY, 22))
        packets.append(position("B2", second + 1, AT_STOP, 0))  # it never leaves
        packets.append(position("B3", second + 4, AT_STOP if second < 120 else AWAY, 22))
    if order == "lane 0 first":
        packets.sort(key=lambda p: lane_of[p.bus_id])
    elif order == "lane 1 first":
        packets.sort(key=lambda p: -lane_of[p.bus_id])
    events: list[TripEvent] = []
    for packet in packets:
        events.extend(m.on_position(packet, lane=lane_of[packet.bus_id]))
    return events


def test_the_facts_do_not_depend_on_how_the_partitions_were_mixed() -> None:
    mixed = two_lane_run("mixed")
    assert ("T2", "start_result", False) in kinds(mixed)
    # The same second in two partitions: the order is by bus, not by which came first.
    assert kinds(mixed)[:2] == [("T1", "start_result", True), ("T4", "start_result", True)]
    assert ("T3", "start_result", True) in kinds(mixed)
    assert ("T3", "start_at_risk", None) in kinds(mixed)  # warned at 2:00, left at 2:04
    # One partition read to its end before the other: the same facts, in the same order,
    # up to the moment that both partitions have reached.
    for order in ("lane 0 first", "lane 1 first"):
        other = two_lane_run(order)
        assert other == mixed[: len(other)]
        assert len(other) >= len(mixed) - 2


def test_with_two_partitions_a_bus_that_stays_is_still_counted_late() -> None:
    m = TripMatcher(
        [trip(1, "B1", START), trip(2, "B2", START)],
        relaxation_s=300,
        warn_after_s=120,
        lanes=2,
    )
    events: list[TripEvent] = []
    for second in range(-30, 420, 10):
        events.extend(m.on_position(position("B1", second, AT_STOP, 0), lane=1))
        events.extend(m.on_position(position("B2", second, AT_STOP, 0), lane=0))
    assert sorted(kinds(events)) == sorted(
        [
            ("T1", "start_at_risk", None),
            ("T2", "start_at_risk", None),
            ("T1", "start_result", False),
            ("T2", "start_result", False),
        ]
    )


def test_a_bus_first_seen_after_the_planned_start_gets_no_result() -> None:
    """Another bus opened the stream earlier, but this bus's first packet shows it
    already moving: its start was not watched, so it is not counted late."""
    m = TripMatcher(
        [trip(1, "B1", START), trip(2, "B1", START + 3_600_000)],
        relaxation_s=300,
        warn_after_s=120,
    )
    m.on_position(position("B0", -120, AT_STOP, 0))
    moving = [position("B1", s, AWAY, 22) for s in range(7, 400, 10)]
    assert feed(m, moving) == []


def test_a_bus_seen_at_the_stop_just_before_the_start_is_judged() -> None:
    m = TripMatcher([trip(1, "B1", START)], relaxation_s=300, warn_after_s=120)
    events = feed(m, [position("B1", -10, AT_STOP, 0), position("B1", 7, AWAY, 22)])
    assert kinds(events) == [("T1", "start_result", True)]


# ---- No data is not a late bus: silence around the start ----


def clock(until_s: int) -> list[Position]:
    """Another bus keeps sending, so the time of the stream goes on."""
    return [position("B0", s, AT_STOP, 0) for s in range(0, until_s + 1, 10)]


def test_a_bus_that_goes_silent_at_the_stop_gets_no_warning_and_no_result() -> None:
    m = matcher([trip(1, "B1", START)])
    events = feed(m, [position("B1", -30, AT_STOP, 0), position("B1", 30, AT_STOP, 0), *clock(600)])
    assert events == []
    # It is on the road when it sends again. Nobody saw when it left.
    assert feed(m, [position("B1", 610, AWAY, 22), position("B1", 620, AWAY, 22)]) == []


def test_a_bus_seen_leaving_late_after_a_silence_gets_no_result() -> None:
    m = matcher([trip(1, "B1", START)], lateness_s=0)
    seen = [position("B1", s, AT_STOP, 0) for s in range(-30, 100, 10)]
    # Silent from 1:30 on. At 5:10 it is on the road: it left at some moment in between.
    events = feed(m, [*seen, position("B1", 310, AWAY, 22)])
    assert kinds(events) == []


def test_a_bus_seen_leaving_in_time_after_a_silence_is_on_time() -> None:
    m = matcher([trip(1, "B1", START)])
    events = feed(m, [position("B1", -30, AT_STOP, 0), position("B1", 200, AWAY, 22)])
    assert kinds(events) == [("T1", "start_result", True)]


def test_a_bus_back_at_the_stop_after_a_silence_is_warned_and_can_be_late() -> None:
    m = matcher([trip(1, "B1", START)])
    before = [position("B1", -30, AT_STOP, 0), position("B1", 30, AT_STOP, 0)]
    back = [position("B1", s, AT_STOP, 0) for s in range(200, 400, 10)]
    events = feed(m, [*before, *clock(190), *back])
    # No warning at 2:00, when it was silent. One at the next look after it came back.
    assert kinds(events) == [("T1", "start_at_risk", None), ("T1", "start_result", False)]
    assert events[0].ts_ms == START + 210_000
    assert events[1].evidence == "window_closed"


def test_a_warned_bus_that_goes_silent_gets_a_closing_fact_and_no_result() -> None:
    m = matcher([trip(1, "B1", START)])
    waiting = [position("B1", s, AT_STOP, 0) for s in range(-30, 150, 10)]
    events = feed(m, [*waiting, *clock(400)])
    assert kinds(events) == [("T1", "start_at_risk", None), ("T1", "start_unknown", None)]
    assert events[1].evidence == "no_data"


def test_after_a_start_that_was_set_aside_the_next_trip_of_the_bus_is_matched() -> None:
    back_trip = Trip(
        "T2", "B1", "R1", "D1", False,
        START + 3_600_000, START + 6_000_000, FAR, ORIGIN,
    )  # fmt: skip
    m = matcher([trip(1, "B1", START), back_trip])
    feed(m, [position("B1", -30, AT_STOP, 0), *clock(600)])  # silent at its first start
    at_far = (FAR.lat, FAR.lon)
    second = [position("B1", 3600 + s, at_far, 0) for s in range(-60, 30, 10)]
    events = feed(m, [*second, position("B1", 3640, AWAY, 22)])
    # Seen at the far stop: the first trip was run, though nobody saw its start.
    assert kinds(events) == [("T1", "trip_completed", None), ("T2", "start_result", True)]


def test_a_bus_seen_at_the_stop_after_the_deadline_is_late_whatever_comes_next() -> None:
    m = matcher([trip(1, "B1", START)])  # results wait 30 seconds for late packets
    waiting = [position("B1", s, AT_STOP, 0) for s in range(-30, 311, 10)]
    # Still at the stop at 5:10. Then silent, and on the road at 8:00.
    events = feed(m, [*waiting, position("B1", 480, AWAY, 22)])
    assert ("T1", "start_result", False) in kinds(events)
    result = next(e for e in events if e.kind == "start_result")
    assert (result.evidence, result.delay_s) == ("departed", 480)


def test_a_bus_silent_through_the_whole_watch_and_then_on_the_road_gets_no_result() -> None:
    m = matcher([trip(1, "B1", START)])
    # Seen long before the start, away from its stop. Silent until 5:10. Then on the road.
    after = [position("B1", s, AWAY, 22) for s in range(310, 400, 10)]
    events = feed(m, [position("B1", -200, AWAY, 0), *clock(300), *after])
    assert events == []


def test_plans_can_come_in_any_order() -> None:
    """The plan of a later day comes first. The trips of the bus stay in time order."""
    day = 86_400_000
    tomorrow = Trip("T9", "B1", "R1", "D1", True, START + day, START + day + 2_400_000, ORIGIN, FAR)
    m = matcher([tomorrow])
    m.add_trips([trip(1, "B1", START)])
    events = feed(m, [position("B1", -30, AT_STOP, 0), position("B1", 20, AWAY, 22)])
    assert kinds(events) == [("T1", "start_result", True)]
    # And tomorrow's trip is still matched in its turn.
    at = day // 1000
    events = feed(m, [position("B1", at - 30, AT_STOP, 0), position("B1", at + 15, AWAY, 22)])
    assert kinds(events) == [("T9", "start_result", True)]


def test_a_bus_seen_at_its_last_stop_has_run_the_trip_and_this_is_said_one_time() -> None:
    m = matcher([trip(1, "B1", START)])
    at_far = (FAR.lat, FAR.lon)
    events = feed(
        m,
        [
            position("B1", -30, AT_STOP, 0),
            position("B1", 20, AWAY, 22),
            position("B1", 2300, at_far, 0),
            position("B1", 2310, at_far, 0),
        ],
    )
    completed = [e for e in events if e.kind == "trip_completed"]
    assert [(e.trip_id, e.evidence, e.on_time) for e in completed] == [("T1", "at_last_stop", None)]
    assert completed[0].event_id == "T1:trip_completed"


def test_a_trip_that_arrives_late_is_still_a_trip_that_was_run() -> None:
    m = matcher([trip(1, "B1", START)])
    at_far = (FAR.lat, FAR.lon)
    late_s = 2400 + 1200  # 20 minutes after the planned arrival
    events = feed(
        m,
        [
            position("B1", -30, AT_STOP, 0),
            position("B1", 20, AWAY, 22),
            *[position("B1", s, AWAY, 22) for s in range(30, late_s, 10)],
            position("B1", late_s, at_far, 0),
        ],
    )
    assert ("T1", "trip_completed", None) in kinds(events)
    assert [e.delay_s for e in events if e.kind == "trip_completed"] == [1200]


def test_a_bus_that_is_never_seen_at_its_last_stop_has_no_such_fact() -> None:
    m = matcher([trip(1, "B1", START)])
    events = feed(
        m,
        [
            position("B1", -30, AT_STOP, 0),
            position("B1", 20, AWAY, 22),
            *[position("B1", s, AWAY, 22) for s in range(30, 4000, 10)],
        ],
    )
    assert "trip_completed" not in [e.kind for e in events]
