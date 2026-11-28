"""The data generator: synthetic buses that drive the deployment plan.

Every value this module makes is synthetic. The position of a bus is a pure
function of the time, the plan and the faults, so the same scenario always
gives the same stream, on every machine and on every replay.

A fault changes what a bus does (for example: it starts a trip late). The
simulator never writes a result such as "late"; the pipeline must find that
out from the positions alone.

The generator runs day after day. Day 0 follows the faults written in the
scenario file. Every later day gets its own faults, chosen from the trip ids
with a fixed rule, so each day differs and each day is the same on a replay.
"""

from __future__ import annotations

import time
import zlib
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from contract_pulse.ais140 import LocationPacket, encode
from contract_pulse.geo import bearing_deg, interpolate
from contract_pulse.scenario import Bus, Fault, Route, Scenario, Stop, Trip, build_plan

IGNITION_LEAD_MS = 300_000
MAX_COMMAND_TRIPS = 50
MAX_COMMAND_DELAY_S = 3600
DAILY_LATE_DELAY_S = (360, 600)  # after the relaxation: counted late
DAILY_SAVED_DELAY_S = (150, 280)  # warned, and away before the relaxation ends
OVERSPEED_FROM_S = 40
OVERSPEED_TO_S = 85
OVERSPEED_KMH = 62.0


@dataclass(frozen=True, slots=True)
class ActualTrip:
    trip: Trip
    start_ms: int
    end_ms: int
    stretch: float = 1.0


@dataclass(frozen=True, slots=True)
class BusState:
    lat: float
    lon: float
    speed_kmh: float
    heading_deg: float
    ignition: bool


def slow_stretch(trip_id: str, share: float) -> float:
    """How much longer a trip of a later day takes (1.0 for most trips).

    Chosen from the trip id alone. A slow trip takes 20 to 35 percent longer.
    """
    draw = zlib.crc32(b"slow:" + trip_id.encode("ascii")) / 2**32
    if draw >= share:
        return 1.0
    return 1.20 + 0.15 * (draw / share)


def silent_spell(
    bus_id: str, day: int, share: float, opens_ms: int, closes_ms: int
) -> tuple[int, int] | None:
    """The span of a later day in which the device of a bus sends nothing, if any.

    Chosen from the bus and the day alone. `share` is the share of bus-days
    with one spell. A spell lasts 8 to 30 minutes.
    """
    name = f"{bus_id}:{day}".encode("ascii")
    draw = zlib.crc32(b"silent:" + name) / 2**32
    if draw >= share:
        return None
    length_ms = int((8 + 22 * draw / share) * 60_000)
    place = zlib.crc32(b"silent-at:" + name) / 2**32
    start_ms = opens_ms + int(place * max(0, closes_ms - opens_ms - length_ms))
    return start_ms, start_ms + length_ms


def speed_wobble(bus_id: str, ts_ms: int) -> float:
    """A factor near 1 for the speed a device reports: no bus holds one speed.

    Chosen from the bus and the half minute alone, between 0.88 and 1.12. It
    changes what the device reports, not where the bus is.
    """
    draw = zlib.crc32(f"speed:{bus_id}:{ts_ms // 30_000}".encode("ascii")) / 2**32
    return 0.88 + 0.24 * draw


def actual_times(
    trips: list[Trip],
    route: Route,
    delays: dict[str, int],
    min_turnaround_s: int,
    stretches: dict[str, float] | None = None,
) -> list[ActualTrip]:
    """When each trip of one bus really starts and ends, given the delays.

    A late trip pushes the next one if the bus is not back in time: a bus
    cannot start before it has arrived and turned around.
    """
    run_ms = int(route.run_seconds() * 1000)
    actual: list[ActualTrip] = []
    free_at_ms = 0
    for trip in trips:
        wanted = trip.scheduled_start_ms + delays.get(trip.trip_id, 0) * 1000
        start_ms = max(wanted, free_at_ms)
        stretch = (stretches or {}).get(trip.trip_id, 1.0)
        end_ms = start_ms + int(run_ms * stretch)
        actual.append(ActualTrip(trip=trip, start_ms=start_ms, end_ms=end_ms, stretch=stretch))
        free_at_ms = end_ms + min_turnaround_s * 1000
    return actual


def daily_delay_s(trip_id: str, late_share: float, saved_share: float) -> int:
    """The delay a trip of a later day gets, from its id alone (0 for most trips)."""
    draw = zlib.crc32(trip_id.encode("ascii")) / 2**32
    spread = zlib.crc32(b"spread:" + trip_id.encode("ascii")) / 2**32
    if draw < late_share:
        low, high = DAILY_LATE_DELAY_S
    elif draw < late_share + saved_share:
        low, high = DAILY_SAVED_DELAY_S
    else:
        return 0
    return low + int(spread * (high - low))


def overspeed_leg(trip_id: str, share: float, legs: int) -> int | None:
    """The leg of a trip on which the bus goes over the speed limit, or None.

    Chosen from the trip id alone, like the daily delays. The episode starts
    40 seconds into that leg and lasts 45 seconds, so no stop interrupts it.
    """
    draw = zlib.crc32(b"speed:" + trip_id.encode("ascii")) / 2**32
    if draw >= share or legs < 1:
        return None
    return min(legs - 1, int(draw / share * legs))


def _on_route(
    route: Route, outbound: bool, elapsed_s: float, fast_leg: int | None = None
) -> tuple[float, float, float, float]:
    """Position, speed and heading `elapsed_s` seconds after the start of a trip."""
    stops: tuple[Stop, ...] = route.stops if outbound else route.stops[::-1]
    legs = route.leg_seconds() if outbound else route.leg_seconds()[::-1]
    remaining = elapsed_s
    for index, leg_s in enumerate(legs):
        here, there = stops[index], stops[index + 1]
        if remaining < leg_s:
            lat, lon = interpolate(here.lat, here.lon, there.lat, there.lon, remaining / leg_s)
            heading = bearing_deg(here.lat, here.lon, there.lat, there.lon)
            fast = index == fast_leg and OVERSPEED_FROM_S <= remaining < OVERSPEED_TO_S
            return lat, lon, OVERSPEED_KMH if fast else route.cruise_kmh, heading
        remaining -= leg_s
        if index < len(legs) - 1:
            if remaining < route.dwell_s:
                return there.lat, there.lon, 0.0, 0.0
            remaining -= route.dwell_s
    last = stops[-1]
    return last.lat, last.lon, 0.0, 0.0


def sim_time_after(simulator: Simulator, start_ms: int, speed: float, real_s: float) -> int:
    """The simulated time after `real_s` real seconds of a run that began at `start_ms`.

    The clock spends no time on the night, so a day costs its service
    hours divided by the speed. This is a pure function of its inputs: a
    generator that starts again can find the moment where it must go on.
    """
    scenario = simulator.scenario
    position_ms = simulator.skip_night(start_ms)
    left_ms = int(max(0.0, real_s) * speed * 1000)
    while True:
        day = max(0, scenario.day_index(position_ms))
        closes_ms = scenario.service_window_ms(day)[1]
        if position_ms + left_ms <= closes_ms:
            return position_ms + left_ms
        left_ms -= closes_ms - position_ms
        position_ms = scenario.service_window_ms(day + 1)[0]


def real_seconds_until(simulator: Simulator, start_ms: int, speed: float, sim_ms: int) -> float:
    """How long a run that began at `start_ms` takes to reach `sim_ms`: the inverse."""
    scenario = simulator.scenario
    position_ms = simulator.skip_night(start_ms)
    target_ms = max(position_ms, simulator.skip_night(sim_ms))
    spent_ms = 0
    while True:
        day = max(0, scenario.day_index(position_ms))
        closes_ms = scenario.service_window_ms(day)[1]
        if target_ms <= closes_ms:
            return (spent_ms + target_ms - position_ms) / (speed * 1000)
        spent_ms += closes_ms - position_ms
        position_ms = scenario.service_window_ms(day + 1)[0]


class SimClock:
    """The simulated clock: `speed` times real time, with no time spent on the night.

    `ran_for_s` is how long the run has been going on already. With 0 the
    clock starts at `start_ms`. After a restart of the generator it is the
    real time since the first start, and the clock goes on from there.
    """

    def __init__(
        self,
        simulator: Simulator,
        start_ms: int,
        speed: float,
        now: Callable[[], float] = time.monotonic,
        *,
        ran_for_s: float = 0.0,
    ) -> None:
        self._simulator = simulator
        self._speed = speed
        self._now = now
        self._base_real = now()
        self._base_sim_ms = sim_time_after(simulator, start_ms, speed, ran_for_s)
        self.sent_until_ms = self._base_sim_ms

    def span(self) -> tuple[int, int]:
        """The next piece of simulated time to generate, as (from, to).

        When the service of a day is over, the clock jumps to the start of
        the next day's service and the piece is empty for that one call.
        """
        sim_now_ms = self._base_sim_ms + int((self._now() - self._base_real) * self._speed * 1000)
        target_ms = self._simulator.skip_night(sim_now_ms)
        if target_ms > sim_now_ms:
            self._base_sim_ms, self._base_real = target_ms, self._now()
            self.sent_until_ms = target_ms
            return target_ms, target_ms
        from_ms, self.sent_until_ms = self.sent_until_ms, sim_now_ms
        return from_ms, sim_now_ms


class Simulator:
    """Makes the location packets of every bus of a scenario."""

    def __init__(self, scenario: Scenario, *, min_turnaround_s: int = 60) -> None:
        self.scenario = scenario
        self._min_turnaround_s = min_turnaround_s
        self._day_start_ms = scenario.day_start_ms()
        self._delays: dict[str, int] = {}
        self._stretches: dict[str, float] = {}
        self._silent: dict[tuple[str, int], tuple[int, int]] = {}  # (bus, day) -> spell
        self._days: dict[int, list[Trip]] = {}
        self._trips_by_bus: dict[str, list[Trip]] = {bus.bus_id: [] for bus in scenario.buses}
        self._bus_by_trip: dict[str, str] = {}
        self._actual: dict[str, list[ActualTrip]] = {bus.bus_id: [] for bus in scenario.buses}
        self._ends: dict[str, list[int]] = {bus.bus_id: [] for bus in scenario.buses}
        self._by_phase: dict[int, list[Bus]] = {}
        self._windows: dict[int, tuple[int, int]] = {}
        for bus in scenario.buses:
            self._by_phase.setdefault(self._phase_s(bus), []).append(bus)
        self.ensure_day(0)
        for fault in scenario.faults:
            self.add_fault(fault)

    @property
    def plan(self) -> list[Trip]:
        """Every trip of the days loaded so far, sorted by scheduled start."""
        return [trip for day in sorted(self._days) for trip in self._days[day]]

    def ensure_day(self, day: int) -> None:
        """Load the plan of a day, and of every day before it, if not yet loaded."""
        for index in range(0, day + 1):
            if index in self._days:
                continue
            trips = build_plan(self.scenario, index)
            self._days[index] = trips
            for trip in trips:
                self._trips_by_bus[trip.bus_id].append(trip)
                self._bus_by_trip[trip.trip_id] = trip.bus_id
                if index > 0:
                    delay_s = daily_delay_s(
                        trip.trip_id,
                        self.scenario.daily_late_share,
                        self.scenario.daily_saved_share,
                    )
                    if delay_s:
                        self._delays[trip.trip_id] = delay_s
                    stretch = slow_stretch(trip.trip_id, self.scenario.daily_slow_share)
                    if stretch > 1.0:
                        self._stretches[trip.trip_id] = stretch
            for bus in self.scenario.buses:
                self._recompute(bus.bus_id)
                if index > 0:
                    spell = silent_spell(
                        bus.bus_id, index, self.scenario.daily_silent_share, *self._window(index)
                    )
                    if spell is not None:
                        self._silent[(bus.bus_id, index)] = spell

    def _phase_s(self, bus: Bus) -> int:
        """Buses report at different seconds, so packets do not come in bursts."""
        return (bus.index * 7) % self.scenario.packet_interval_s

    def _recompute(self, bus_id: str) -> None:
        trips = self._trips_by_bus[bus_id]
        if trips:
            route = self.scenario.route(trips[0].route_id)
            self._actual[bus_id] = actual_times(
                trips, route, self._delays, self._min_turnaround_s, self._stretches
            )
            self._ends[bus_id] = [item.end_ms for item in self._actual[bus_id]]

    def add_fault(self, fault: Fault, *, now_ms: int | None = None) -> None:
        """Put a fault on a trip. With `now_ms`, refuses a trip that has already started."""
        bus_id = self._bus_by_trip.get(fault.trip_id)
        if bus_id is None:
            raise KeyError(f"no trip {fault.trip_id} in the plan")
        if fault.kind != "late_start":
            raise ValueError(f"unknown fault kind {fault.kind}")
        if now_ms is not None:
            for actual in self._actual[bus_id]:
                if actual.trip.trip_id == fault.trip_id and actual.start_ms <= now_ms:
                    raise ValueError(f"trip {fault.trip_id} has already started")
        self._delays[fault.trip_id] = fault.delay_s
        self._recompute(bus_id)

    def actual_trips(self, bus_id: str) -> list[ActualTrip]:
        return list(self._actual[bus_id])

    def _window(self, day: int) -> tuple[int, int]:
        if day not in self._windows:
            self._windows[day] = self.scenario.service_window_ms(day)
        return self._windows[day]

    def skip_night(self, ts_ms: int) -> int:
        """The next moment worth simulating.

        Inside the service hours of a day this is the moment itself. After
        the last trip of a day it is the start of the next day's service:
        the generator does not spend real time on a depot that sleeps.
        """
        day = max(0, self.scenario.day_index(ts_ms))
        opens_ms, closes_ms = self._window(day)
        if ts_ms < opens_ms:
            return opens_ms
        if ts_ms <= closes_ms:
            return ts_ms
        return self._window(day + 1)[0]

    def apply_command(self, command: object, now_ms: int) -> list[str]:
        """Apply one demo command. Returns the ids of the trips it delayed.

        The only command is `delay_next_starts`: the next `count` trips of a
        route that have not started yet start `delay_s` seconds late. A command
        that is unknown or out of range changes nothing: the control topic is
        input from outside and is not trusted.
        """
        if not isinstance(command, dict) or command.get("cmd") != "delay_next_starts":
            return []
        route_id, count, delay_s = (
            command.get("route_id"),
            command.get("count"),
            command.get("delay_s"),
        )
        if not isinstance(route_id, str) or type(count) is not int or type(delay_s) is not int:
            return []
        if not 1 <= count <= MAX_COMMAND_TRIPS or not 1 <= delay_s <= MAX_COMMAND_DELAY_S:
            return []
        self.ensure_day(max(0, self.scenario.day_index(now_ms)) + 1)
        changed: list[str] = []
        for trip in self.plan:
            if len(changed) == count:
                break
            if trip.route_id != route_id or trip.scheduled_start_ms <= now_ms:
                continue
            if trip.trip_id in self._delays:  # already held back: take the next one
                continue
            try:
                self.add_fault(Fault(trip.trip_id, "late_start", delay_s), now_ms=now_ms)
            except ValueError:  # the trip has started after all
                continue
            changed.append(trip.trip_id)
        return changed

    def state_at(self, bus: Bus, ts_ms: int) -> BusState:
        """Where the bus is at a moment, and what it is doing."""
        actual = self._actual[bus.bus_id]
        route = self.scenario.route(bus.route_id)
        # The first trip that is not over yet. The search does not grow with the days.
        index = bisect_right(self._ends[bus.bus_id], ts_ms)
        parked = actual[index - 1].trip.destination if index > 0 else route.stops[0]
        upcoming: ActualTrip | None = actual[index] if index < len(actual) else None
        if upcoming is not None and ts_ms >= upcoming.start_ms:
            item = upcoming
            fast_leg = overspeed_leg(
                item.trip.trip_id, self.scenario.overspeed_share, len(route.stops) - 1
            )
            lat, lon, speed, heading = _on_route(
                route,
                item.trip.outbound,
                (ts_ms - item.start_ms) / 1000 / item.stretch,
                fast_leg,
            )
            if item.stretch > 1.0 and speed <= route.cruise_kmh:
                speed = speed / item.stretch
            speed = round(speed * speed_wobble(bus.bus_id, ts_ms), 1)
            return BusState(lat, lon, speed, heading, ignition=True)
        if upcoming is not None:
            # After a trip the bus waits where it arrived. Once the service of the
            # next trip's day has opened, it stands at that trip's first stop.
            day = self.scenario.day_index(upcoming.trip.scheduled_start_ms)
            if ts_ms >= self._window(day)[0]:
                parked = upcoming.trip.origin
        ignition = upcoming is not None and upcoming.start_ms - ts_ms <= IGNITION_LEAD_MS
        return BusState(parked.lat, parked.lon, 0.0, 0.0, ignition=ignition)

    def packets(self, from_ms: int, to_ms: int) -> Iterator[tuple[int, str, str]]:
        """Packets with `from_ms <= time < to_ms`, in time order.

        Yields (time in ms, device IMEI, packet line).
        """
        self.ensure_day(max(0, self.scenario.day_index(to_ms)) + 1)
        interval = self.scenario.packet_interval_s
        first_s = -(-(from_ms - self._day_start_ms) // 1000)  # ceiling division
        last_s = -(-(to_ms - self._day_start_ms) // 1000)
        for second in range(first_s, last_s):
            ts_ms = self._day_start_ms + second * 1000
            day = self.scenario.day_index(ts_ms)
            for bus in self._by_phase.get(second % interval, ()):
                spell = self._silent.get((bus.bus_id, day))
                if spell is not None and spell[0] <= ts_ms < spell[1]:
                    continue  # the device is silent
                state = self.state_at(bus, ts_ms)
                packet = LocationPacket(
                    vendor="SYNTH",
                    firmware="1.0",
                    packet_type="NR",
                    live=True,
                    imei=bus.imei,
                    registration=bus.registration,
                    fix=True,
                    ts_ms=ts_ms,
                    lat=state.lat,
                    lon=state.lon,
                    speed_kmh=state.speed_kmh,
                    heading_deg=state.heading_deg,
                    satellites=12,
                    ignition=state.ignition,
                    emergency=False,
                    tamper=False,
                    seq=(second - self._phase_s(bus)) // interval % 1_000_000,
                )
                yield ts_ms, bus.imei, encode(packet)
