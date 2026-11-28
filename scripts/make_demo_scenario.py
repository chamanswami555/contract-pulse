"""Write `scenarios/demo-depot.toml`, the synthetic depot of the demo.

Run:  uv run python scripts/make_demo_scenario.py

Everything is invented: the depot, the stops, the buses and the month-to-date
figures. The routes are simple corridors that leave one hub in five
directions, with a small bend at each stop. The same run always writes the
same file.
"""

from __future__ import annotations

import math
import tomllib
from pathlib import Path

from contract_pulse.scenario import build_plan, parse_scenario

OUT = Path(__file__).resolve().parent.parent / "scenarios" / "demo-depot.toml"

HUB_LAT, HUB_LON = 12.9500, 77.6000
ROUTES = 5
STOPS_PER_ROUTE = 15
STOP_SPACING_M = 1000.0
BUSES = 100
DAYS_BEFORE = 27
DAYS_IN_MONTH = 30
# The demo month is a hard one: the depot is already below the guaranteed 90%.
OPENING_ON_TIME_SHARE = 0.87

# Faults of the base demo: a blocked depot gate early in the morning.
GATE_BLOCK_FROM = "06:10"
GATE_BLOCK_TO = "06:40"
# Later days: about one start in ten is late, so the depot stays close to the line.
DAILY_LATE_SHARE = 0.105
DAILY_SAVED_SHARE = 0.04
# Every day, the first included: a bus goes over the speed limit on this share of the trips.
OVERSPEED_SHARE = 0.02
# Later days: this share of the trips runs slow (traffic) and arrives late.
DAILY_SLOW_SHARE = 0.06
# Before the simulated day, arrivals were a little above the guaranteed 80%.
OPENING_ARRIVALS_ON_TIME_SHARE = 0.823
# Later days: on this share of the bus-days the device of the bus is silent for a while.
DAILY_SILENT_SHARE = 0.5
# Before the simulated day: 27 days of about 16.5 service hours, in bus-minutes,
# with data availability a little above the 98% of the contract.
OPENING_DATA_BUS_MINUTES = BUSES * 27 * 990
OPENING_DATA_SHARE = 0.982
LATE_DELAY_S = 420  # 7 minutes: after the relaxation of 5 minutes
SAVED_DELAY_S = 200  # warned at 2 minutes, leaves before the relaxation ends


def route_stops(route_number: int) -> list[tuple[str, str, float, float]]:
    bearing = 360.0 / ROUTES * route_number + 20.0
    lat, lon = HUB_LAT, HUB_LON
    stops = []
    for n in range(STOPS_PER_ROUTE):
        stops.append(
            (
                f"R{route_number + 1}-{n + 1:02d}",
                f"Route {route_number + 1} stop {n + 1}",
                round(lat, 6),
                round(lon, 6),
            )
        )
        bend = 25.0 * math.sin(n * 1.7 + route_number)
        heading = math.radians(bearing + bend)
        lat += STOP_SPACING_M * math.cos(heading) / 111_320.0
        lon += STOP_SPACING_M * math.sin(heading) / (111_320.0 * math.cos(math.radians(lat)))
    return stops


def body(month: tuple[int, int, int], faults: list[tuple[str, int]]) -> str:
    lines = [
        "# A SYNTHETIC depot for the demo. No stop, bus or figure here is real.",
        "# Written by scripts/make_demo_scenario.py. Do not edit by hand.",
        "",
        'name = "demo-depot"',
        'service_date = "2026-11-28"',
        "utc_offset_minutes = 330",
        "packet_interval_s = 10",
        "",
        "[depot]",
        'id = "D1"',
        'name = "Depot 1 (synthetic)"',
        f"buses = {BUSES}",
        "",
        "[timetable]",
        'first_start = "06:00"',
        'last_start = "20:00"',
        "layover_s = 420",
        "",
        "# Month-to-date figures from before the simulated day (synthetic).",
        "[month]",
        f"scheduled_trips = {month[0]}",
        f"opening_trips_due = {month[1]}",
        f"opening_trips_on_time = {month[2]}",
        f"opening_arrivals_on_time = {math.ceil(month[1] * OPENING_ARRIVALS_ON_TIME_SHARE)}",
        f"opening_data_expected = {OPENING_DATA_BUS_MINUTES}",
        f"opening_data_received = {math.ceil(OPENING_DATA_BUS_MINUTES * OPENING_DATA_SHARE)}",
        "",
        "# From the second day on, a fixed share of the trips starts late (see the simulator).",
        "[daily_faults]",
        f"late_share = {DAILY_LATE_SHARE}",
        f"saved_share = {DAILY_SAVED_SHARE}",
        f"overspeed_share = {OVERSPEED_SHARE}",
        f"slow_share = {DAILY_SLOW_SHARE}",
        f"silent_share = {DAILY_SILENT_SHARE}",
    ]
    for number in range(ROUTES):
        lines += [
            "",
            "[[routes]]",
            f'id = "R{number + 1}"',
            "cruise_kmh = 22.0",
            "dwell_s = 20",
            "stops = [",
        ]
        lines += [
            f'  {{ id = "{sid}", name = "{name}", lat = {lat}, lon = {lon} }},'
            for sid, name, lat, lon in route_stops(number)
        ]
        lines.append("]")
    for trip_id, delay_s in faults:
        lines += [
            "",
            "[[faults]]",
            f'trip_id = "{trip_id}"',
            'kind = "late_start"',
            f"delay_s = {delay_s}",
        ]
    return "\n".join(lines) + "\n"


def seconds(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 3600 + int(minutes) * 60


def main() -> None:
    draft = parse_scenario(tomllib.loads(body((10**9, 0, 0), [])))
    plan = build_plan(draft)
    per_day = len(plan)
    due = per_day * DAYS_BEFORE
    month = (per_day * DAYS_IN_MONTH, due, math.ceil(due * OPENING_ON_TIME_SHARE))

    day_start = draft.day_start_ms()
    window = range(
        day_start + seconds(GATE_BLOCK_FROM) * 1000, day_start + seconds(GATE_BLOCK_TO) * 1000
    )
    blocked = [t for t in plan if t.scheduled_start_ms in window and t.route_id in ("R1", "R2")]
    faults = [
        (trip.trip_id, SAVED_DELAY_S if index % 4 == 3 else LATE_DELAY_S)
        for index, trip in enumerate(blocked)
    ]

    text = body(month, faults)
    parse_scenario(tomllib.loads(text))  # the file must load before it is written
    OUT.write_text(text, encoding="ascii")
    print(f"{OUT.name}: {per_day} trips a day, {len(faults)} faults, month {month}")


if __name__ == "__main__":
    main()
