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


def test_leaving_one_second_after_the_relaxation_is_late() -> None:
    m = matcher([trip(1, "B1", START)], lateness_s=0)
    events = feed(m, [position("B1", 0, AT_STOP, 0), position("B1", 301, AWAY, 22)])
    assert kinds(events) == [("T1", "start_result", False)]
    assert events[0].delay_s == 301


def test_a_bus_that_stays_is_warned_then_counted_late_then_seen_leaving() -> None:
    m = matcher([trip(1, "B1", START), trip(2, "B2", START + 3_600_000)])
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
    # Only B2's own start is known so far; nothing is said about B1.
    assert kinds(ahead) == [("T2", "start_result", True)]

    behind: list[TripEvent] = []
    behind.extend(m.on_position(position("B1", -30, AT_STOP, 0), lane=1))
    behind.extend(m.on_position(position("B1", 20, AWAY, 22), lane=1))
    assert kinds(behind) == [("T1", "start_result", True)]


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
