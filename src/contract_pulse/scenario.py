"""The synthetic depot: routes, buses and the deployment plan of one day.

A scenario file (TOML) describes a depot that does not exist. From it this
module builds the deployment plan: every trip with its bus and its scheduled
start. The simulator drives buses along this plan, and the trip matcher checks
the live stream against it. In a real depot the plan comes from the
scheduling system; here both sides derive it from the same file.
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from contract_pulse.geo import distance_m

FAULT_KINDS = frozenset({"late_start"})
DAY_MS = 86_400_000
SERVICE_LEAD_S = 300
SERVICE_TAIL_S = 900


class ScenarioError(ValueError):
    """The scenario file is missing a value or holds one that makes no sense."""


@dataclass(frozen=True, slots=True)
class Stop:
    stop_id: str
    name: str
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class Route:
    route_id: str
    cruise_kmh: float
    dwell_s: int
    stops: tuple[Stop, ...]

    def leg_seconds(self) -> tuple[float, ...]:
        """Driving time of each leg between two stops, at cruise speed."""
        speed_ms = self.cruise_kmh / 3.6
        return tuple(
            distance_m(a.lat, a.lon, b.lat, b.lon) / speed_ms
            for a, b in zip(self.stops, self.stops[1:], strict=False)
        )

    def run_seconds(self) -> float:
        """Driving time plus the dwell at every stop between the two ends."""
        return sum(self.leg_seconds()) + self.dwell_s * (len(self.stops) - 2)

    def length_m(self) -> float:
        return sum(
            distance_m(a.lat, a.lon, b.lat, b.lon)
            for a, b in zip(self.stops, self.stops[1:], strict=False)
        )


@dataclass(frozen=True, slots=True)
class Bus:
    bus_id: str
    registration: str
    imei: str
    route_id: str
    index: int


@dataclass(frozen=True, slots=True)
class Trip:
    trip_id: str
    bus_id: str
    route_id: str
    depot_id: str
    outbound: bool
    scheduled_start_ms: int
    scheduled_end_ms: int
    origin: Stop
    destination: Stop


@dataclass(frozen=True, slots=True)
class Fault:
    trip_id: str
    kind: str
    delay_s: int


@dataclass(frozen=True, slots=True)
class MonthOpening:
    """Synthetic month-to-date figures from before the simulated day."""

    scheduled_trips: int
    opening_trips_due: int
    opening_trips_on_time: int
    opening_arrivals_on_time: int = 0
    opening_data_expected: int = 0  # bus-minutes, for data availability
    opening_data_received: int = 0


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    service_date: date
    utc_offset_minutes: int
    packet_interval_s: int
    depot_id: str
    depot_name: str
    first_start_s: int
    last_start_s: int
    layover_s: int
    routes: tuple[Route, ...]
    buses: tuple[Bus, ...]
    month: MonthOpening
    faults: tuple[Fault, ...]
    daily_late_share: float = 0.0
    daily_saved_share: float = 0.0
    overspeed_share: float = 0.0
    daily_slow_share: float = 0.0
    daily_silent_share: float = 0.0

    def route(self, route_id: str) -> Route:
        for route in self.routes:
            if route.route_id == route_id:
                return route
        raise KeyError(route_id)

    def day_start_ms(self, day: int = 0) -> int:
        """Local midnight of a service day, as epoch milliseconds.

        Day 0 is the service date of the file; day 1 is the day after it.
        """
        midnight = datetime.combine(self.service_date, datetime.min.time(), tzinfo=UTC)
        first = int((midnight - timedelta(minutes=self.utc_offset_minutes)).timestamp() * 1000)
        return first + day * DAY_MS

    def day_index(self, ts_ms: int) -> int:
        """The service day a moment belongs to (0 for the first day)."""
        return (ts_ms - self.day_start_ms()) // DAY_MS

    def service_window_ms(self, day: int) -> tuple[int, int]:
        """From a little before the first start of a day to a little after its last trip."""
        start = self.day_start_ms(day)
        longest_run_s = max(scheduled_run_s(route) for route in self.routes)
        return (
            start + (self.first_start_s - SERVICE_LEAD_S) * 1000,
            start + (self.last_start_s + longest_run_s + SERVICE_TAIL_S) * 1000,
        )

    def month_key(self, ts_ms: int) -> str:
        """Contract month of a moment, in the depot's local time, as YYYY-MM."""
        local = datetime.fromtimestamp(ts_ms / 1000, tz=UTC) + timedelta(
            minutes=self.utc_offset_minutes
        )
        return f"{local.year:04d}-{local.month:02d}"


def _need(table: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ScenarioError(f"{where}: '{key}' is missing")
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ScenarioError(f"{where}: '{key}' has the wrong type")
    return value


def _clock(text: str, where: str) -> int:
    """'HH:MM' as seconds after midnight."""
    try:
        hours, minutes = text.split(":")
        value = int(hours) * 3600 + int(minutes) * 60
    except ValueError:
        raise ScenarioError(f"{where}: '{text}' is not HH:MM") from None
    if not 0 <= value < 86400:
        raise ScenarioError(f"{where}: '{text}' is not a time of day")
    return value


def _share(table: dict[str, Any], key: str) -> float:
    """A share of the trips, 0 to 0.5. Missing means none."""
    value = table.get(key, 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 0.5:
        raise ScenarioError(f"daily_faults: '{key}' must be a number from 0 to 0.5")
    return float(value)


def _route(table: dict[str, Any]) -> Route:
    route_id = _need(table, "id", str, "route")
    where = f"route {route_id}"
    stops = tuple(
        Stop(
            stop_id=_need(s, "id", str, where),
            name=_need(s, "name", str, where),
            lat=float(_need(s, "lat", (int, float), where)),
            lon=float(_need(s, "lon", (int, float), where)),
        )
        for s in _need(table, "stops", list, where)
    )
    if len(stops) < 2:
        raise ScenarioError(f"{where}: a route needs 2 stops or more")
    for stop in stops:
        if not -90.0 <= stop.lat <= 90.0 or not -180.0 <= stop.lon <= 180.0:
            raise ScenarioError(f"{where}: stop {stop.stop_id} is not on the earth")
    cruise = float(_need(table, "cruise_kmh", (int, float), where))
    dwell = _need(table, "dwell_s", int, where)
    if not 1.0 <= cruise <= 120.0 or dwell < 0:
        raise ScenarioError(f"{where}: cruise speed or dwell is out of range")
    return Route(route_id=route_id, cruise_kmh=cruise, dwell_s=dwell, stops=stops)


def parse_scenario(data: dict[str, Any]) -> Scenario:
    depot = _need(data, "depot", dict, "scenario")
    timetable = _need(data, "timetable", dict, "scenario")
    month = _need(data, "month", dict, "scenario")
    routes = tuple(_route(r) for r in _need(data, "routes", list, "scenario"))
    if not routes:
        raise ScenarioError("scenario: no route")
    if len({r.route_id for r in routes}) != len(routes):
        raise ScenarioError("scenario: two routes have the same id")

    bus_count = _need(depot, "buses", int, "depot")
    if not 1 <= bus_count <= 5000:
        raise ScenarioError("depot: 'buses' must be between 1 and 5000")
    buses = tuple(
        Bus(
            bus_id=f"EB-{n + 1:03d}",
            registration=f"SY01EB{n + 1:04d}",
            imei=f"000000{n + 1:09d}",
            route_id=routes[n % len(routes)].route_id,
            index=n,
        )
        for n in range(bus_count)
    )

    opening = MonthOpening(
        scheduled_trips=_need(month, "scheduled_trips", int, "month"),
        opening_trips_due=_need(month, "opening_trips_due", int, "month"),
        opening_trips_on_time=_need(month, "opening_trips_on_time", int, "month"),
        opening_arrivals_on_time=month.get("opening_arrivals_on_time", 0),
        opening_data_expected=month.get("opening_data_expected", 0),
        opening_data_received=month.get("opening_data_received", 0),
    )
    if (
        type(opening.opening_data_expected) is not int
        or type(opening.opening_data_received) is not int
        or not 0 <= opening.opening_data_received <= opening.opening_data_expected
    ):
        raise ScenarioError("month: data received must be between 0 and the data expected")
    if (
        type(opening.opening_arrivals_on_time) is not int
        or not 0 <= opening.opening_arrivals_on_time <= opening.opening_trips_due
    ):
        raise ScenarioError("month: arrivals on time must be between 0 and the trips due")
    if not 0 <= opening.opening_trips_on_time <= opening.opening_trips_due:
        raise ScenarioError("month: on-time trips must be between 0 and the trips due")
    if opening.scheduled_trips < opening.opening_trips_due:
        raise ScenarioError("month: scheduled trips are fewer than the trips already due")

    daily = data.get("daily_faults", {})
    if not isinstance(daily, dict):
        raise ScenarioError("daily_faults: must be a table")
    faults = tuple(
        Fault(
            trip_id=_need(f, "trip_id", str, "fault"),
            kind=_need(f, "kind", str, "fault"),
            delay_s=_need(f, "delay_s", int, "fault"),
        )
        for f in data.get("faults", [])
    )
    for fault in faults:
        if fault.kind not in FAULT_KINDS or fault.delay_s < 0:
            raise ScenarioError(f"fault on {fault.trip_id}: unknown kind or negative delay")

    interval = _need(data, "packet_interval_s", int, "scenario")
    layover = _need(timetable, "layover_s", int, "timetable")
    if not 1 <= interval <= 300 or layover < 0:
        raise ScenarioError("scenario: packet interval or layover is out of range")
    first = _clock(_need(timetable, "first_start", str, "timetable"), "timetable")
    last = _clock(_need(timetable, "last_start", str, "timetable"), "timetable")
    if last < first:
        raise ScenarioError("timetable: the last start is before the first start")

    try:
        service_date = date.fromisoformat(_need(data, "service_date", str, "scenario"))
    except ValueError:
        raise ScenarioError("scenario: 'service_date' is not YYYY-MM-DD") from None

    return Scenario(
        name=_need(data, "name", str, "scenario"),
        service_date=service_date,
        utc_offset_minutes=_need(data, "utc_offset_minutes", int, "scenario"),
        packet_interval_s=interval,
        depot_id=_need(depot, "id", str, "depot"),
        depot_name=_need(depot, "name", str, "depot"),
        first_start_s=first,
        last_start_s=last,
        layover_s=layover,
        routes=routes,
        buses=buses,
        month=opening,
        faults=faults,
        daily_late_share=_share(daily, "late_share"),
        daily_saved_share=_share(daily, "saved_share"),
        overspeed_share=_share(daily, "overspeed_share"),
        daily_slow_share=_share(daily, "slow_share"),
        daily_silent_share=_share(daily, "silent_share"),
    )


def load_scenario(path: str | Path) -> Scenario:
    with Path(path).open("rb") as handle:
        return parse_scenario(tomllib.load(handle))


def scheduled_run_s(route: Route) -> int:
    """Scheduled trip time: the computed run time, rounded up to a whole minute."""
    return math.ceil(route.run_seconds() / 60) * 60


def build_plan(scenario: Scenario, day: int = 0) -> list[Trip]:
    """The deployment plan of one service day, sorted by scheduled start.

    The buses of a route start one headway apart from the first stop. Each bus
    then runs out and back, with a layover at each end, until the last start.
    """
    day_start_ms = scenario.day_start_ms(day)
    day_text = f"{scenario.service_date + timedelta(days=day):%Y%m%d}"
    plan: list[Trip] = []
    for route in scenario.routes:
        buses = [bus for bus in scenario.buses if bus.route_id == route.route_id]
        if not buses:
            continue
        run_s = scheduled_run_s(route)
        cycle_s = run_s + scenario.layover_s
        # Whole minutes, so the plan reads like a real timetable.
        headway_s = max(60, (2 * cycle_s // len(buses)) // 60 * 60)
        for position, bus in enumerate(buses):
            start_s = scenario.first_start_s + (position * headway_s) % (2 * cycle_s)
            number = 0
            while start_s <= scenario.last_start_s:
                outbound = number % 2 == 0
                origin, destination = (
                    (route.stops[0], route.stops[-1])
                    if outbound
                    else (route.stops[-1], route.stops[0])
                )
                number += 1
                plan.append(
                    Trip(
                        trip_id=f"{day_text}-{route.route_id}-{bus.bus_id}-{number:02d}",
                        bus_id=bus.bus_id,
                        route_id=route.route_id,
                        depot_id=scenario.depot_id,
                        outbound=outbound,
                        scheduled_start_ms=day_start_ms + start_s * 1000,
                        scheduled_end_ms=day_start_ms + (start_s + run_s) * 1000,
                        origin=origin,
                        destination=destination,
                    )
                )
                start_s += cycle_s
    plan.sort(key=lambda trip: (trip.scheduled_start_ms, trip.trip_id))
    return plan
