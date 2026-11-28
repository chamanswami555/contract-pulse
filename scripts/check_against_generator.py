"""Compare what the pipeline finds with what the generator really did.

Runs whole simulated days through all blocks in one process. For every trip
the generator knows the true start and arrival. The script counts the late
results that are false (the bus was in time) and the on-time results that are
false (the bus was late). Both must be 0. A trip with no result is not a
fault: a silent device, or a deadline between two packets, gives none.

Usage: uv run python scripts/check_against_generator.py [days]   (default 2)
"""

from __future__ import annotations

import sys
from pathlib import Path

from contract_pulse.contract import load_contract
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Trip, load_scenario

ROOT = Path(__file__).resolve().parent.parent
HOUR_MS = 3_600_000
# A packet comes every 10 seconds, so an arrival this close to its deadline can fall on
# either side of it. Those trips are not compared.
EDGE_MS = 15_000


def arrival_deadline_ms(trip: Trip) -> int:
    planned_ms = trip.scheduled_end_ms - trip.scheduled_start_ms
    return trip.scheduled_end_ms + min(planned_ms // 10, 900_000)


def main() -> int:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    contract = load_contract(ROOT / "contracts" / "ebus-gcc.toml")
    scenario = load_scenario(ROOT / "scenarios" / "demo-depot.toml")
    relaxation_ms = contract.start_punctuality.relaxation_s * 1000
    pipeline = LocalPipeline(contract, scenario)
    wrong = 0
    for day in range(days):
        seen = len(pipeline.result.trip_events)
        start = scenario.day_start_ms(day)
        pipeline.run(start + int(5.5 * HOUR_MS), start + int(23.5 * HOUR_MS))
        facts = pipeline.result.trip_events[seen:]
        truth = {
            actual.trip.trip_id: actual
            for bus in scenario.buses
            for actual in pipeline.simulator.actual_trips(bus.bus_id)
            if scenario.day_index(actual.trip.scheduled_start_ms) == day
        }
        late_start = {
            trip_id
            for trip_id, actual in truth.items()
            if actual.start_ms - actual.trip.scheduled_start_ms > relaxation_ms
        }
        late_arrival = {
            trip_id
            for trip_id, actual in truth.items()
            if actual.end_ms > arrival_deadline_ms(actual.trip) + EDGE_MS
        }
        in_time_arrival = {
            trip_id
            for trip_id, actual in truth.items()
            if actual.end_ms < arrival_deadline_ms(actual.trip) - EDGE_MS
        }
        starts = {f.trip_id: f.on_time for f in facts if f.kind == "start_result"}
        arrivals = {f.trip_id: f.on_time for f in facts if f.kind == "arrival_result"}
        false_late = (
            len({t for t, ok in starts.items() if ok is False} - late_start),
            len({t for t, ok in arrivals.items() if ok is False} & in_time_arrival),
        )
        false_on_time = (
            len({t for t, ok in starts.items() if ok is True} & late_start),
            len({t for t, ok in arrivals.items() if ok is True} & late_arrival),
        )
        wrong += sum(false_late) + sum(false_on_time)
        print(
            f"day {day}: {len(truth)} trips. "
            f"starts: {len(starts)} with a result, {len(late_start)} truly late, "
            f"false late {false_late[0]}, false on time {false_on_time[0]}. "
            f"arrivals: {len(arrivals)} with a result, {len(late_arrival)} truly late, "
            f"false late {false_late[1]}, false on time {false_on_time[1]}."
        )
    print("no false result" if wrong == 0 else f"{wrong} false results")
    return 0 if wrong == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
