"""The data generator: synthetic buses that drive the deployment plan.

Every value this module makes is synthetic. The position of a bus is a pure
function of the time, the plan and the faults, so the same scenario always
gives the same stream, on every machine and on every replay.

A fault changes what a bus does (for example: it starts a trip late). The
simulator never writes a result such as "late"; the pipeline must find that
out from the positions alone.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from contract_pulse.ais140 import LocationPacket, encode
from contract_pulse.geo import bearing_deg, interpolate
from contract_pulse.scenario import Bus, Fault, Route, Scenario, Stop, Trip, build_plan

IGNITION_LEAD_MS = 300_000
MAX_COMMAND_TRIPS = 50
MAX_COMMAND_DELAY_S = 3600


@dataclass(frozen=True, slots=True)
class ActualTrip:
    trip: Trip
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class BusState:
    lat: float
    lon: float
    speed_kmh: float
    heading_deg: float
    ignition: bool


def actual_times(
    trips: list[Trip], route: Route, delays: dict[str, int], min_turnaround_s: int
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
        actual.append(ActualTrip(trip=trip, start_ms=start_ms, end_ms=start_ms + run_ms))
        free_at_ms = start_ms + run_ms + min_turnaround_s * 1000
    return actual


def _on_route(route: Route, outbound: bool, elapsed_s: float) -> tuple[float, float, float, float]:
    """Position, speed and heading `elapsed_s` seconds after the start of a trip."""
    stops: tuple[Stop, ...] = route.stops if outbound else route.stops[::-1]
    legs = route.leg_seconds() if outbound else route.leg_seconds()[::-1]
    remaining = elapsed_s
    for index, leg_s in enumerate(legs):
        here, there = stops[index], stops[index + 1]
        if remaining < leg_s:
            lat, lon = interpolate(here.lat, here.lon, there.lat, there.lon, remaining / leg_s)
            heading = bearing_deg(here.lat, here.lon, there.lat, there.lon)
            return lat, lon, route.cruise_kmh, heading
        remaining -= leg_s
        if index < len(legs) - 1:
            if remaining < route.dwell_s:
                return there.lat, there.lon, 0.0, 0.0
            remaining -= route.dwell_s
    last = stops[-1]
    return last.lat, last.lon, 0.0, 0.0


class Simulator:
    """Makes the location packets of every bus of a scenario."""

    def __init__(self, scenario: Scenario, *, min_turnaround_s: int = 60) -> None:
        self.scenario = scenario
        self.plan = build_plan(scenario)
        self._min_turnaround_s = min_turnaround_s
        self._day_start_ms = scenario.day_start_ms()
        self._delays: dict[str, int] = {}
        self._trips_by_bus: dict[str, list[Trip]] = {bus.bus_id: [] for bus in scenario.buses}
        for trip in self.plan:
            self._trips_by_bus[trip.bus_id].append(trip)
        self._bus_by_trip = {trip.trip_id: trip.bus_id for trip in self.plan}
        self._actual: dict[str, list[ActualTrip]] = {}
        self._by_phase: dict[int, list[Bus]] = {}
        for bus in scenario.buses:
            self._by_phase.setdefault(self._phase_s(bus), []).append(bus)
            self._recompute(bus.bus_id)
        for fault in scenario.faults:
            self.add_fault(fault)

    def _phase_s(self, bus: Bus) -> int:
        """Buses report at different seconds, so packets do not come in bursts."""
        return (bus.index * 7) % self.scenario.packet_interval_s

    def _recompute(self, bus_id: str) -> None:
        trips = self._trips_by_bus[bus_id]
        if trips:
            route = self.scenario.route(trips[0].route_id)
            self._actual[bus_id] = actual_times(trips, route, self._delays, self._min_turnaround_s)
        else:
            self._actual[bus_id] = []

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
        changed: list[str] = []
        for trip in self.plan:
            if len(changed) == count:
                break
            if trip.route_id != route_id or trip.trip_id in self._delays:
                continue
            if trip.scheduled_start_ms <= now_ms:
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
        parked = route.stops[0]
        next_start_ms: int | None = None
        for item in actual:
            if ts_ms < item.start_ms:
                next_start_ms = item.start_ms
                break
            if ts_ms < item.end_ms:
                lat, lon, speed, heading = _on_route(
                    route, item.trip.outbound, (ts_ms - item.start_ms) / 1000
                )
                return BusState(lat, lon, speed, heading, ignition=True)
            parked = item.trip.destination
        ignition = next_start_ms is not None and next_start_ms - ts_ms <= IGNITION_LEAD_MS
        return BusState(parked.lat, parked.lon, 0.0, 0.0, ignition=ignition)

    def packets(self, from_ms: int, to_ms: int) -> Iterator[tuple[int, str, str]]:
        """Packets with `from_ms <= time < to_ms`, in time order.

        Yields (time in ms, device IMEI, packet line).
        """
        interval = self.scenario.packet_interval_s
        first_s = -(-(from_ms - self._day_start_ms) // 1000)  # ceiling division
        last_s = -(-(to_ms - self._day_start_ms) // 1000)
        for second in range(first_s, last_s):
            ts_ms = self._day_start_ms + second * 1000
            for bus in self._by_phase.get(second % interval, ()):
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
