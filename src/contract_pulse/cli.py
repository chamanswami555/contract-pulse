"""Command line entry point.

`contract-pulse run-local` runs the generator and all stages in one process,
with no broker, and prints what the pipeline found. It is the quickest way to
see the logic work on a laptop.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from contract_pulse.contract import ContractError, load_contract
from contract_pulse.engine import rupees
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, ScenarioError, load_scenario


def _clock_ms(scenario: Scenario, text: str) -> int:
    hours, _, minutes = text.partition(":")
    return scenario.day_start_ms() + (int(hours) * 3600 + int(minutes or 0) * 60) * 1000


def _local(scenario: Scenario, ts_ms: int) -> str:
    moment = datetime.fromtimestamp(ts_ms / 1000, tz=UTC) + timedelta(
        minutes=scenario.utc_offset_minutes
    )
    return moment.strftime("%H:%M:%S")


def run_local(args: argparse.Namespace) -> int:
    try:
        contract = load_contract(args.contract)
        scenario = load_scenario(args.scenario)
    except (OSError, ContractError, ScenarioError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    pipeline = LocalPipeline(contract, scenario)
    result = pipeline.run(_clock_ms(scenario, args.start), _clock_ms(scenario, args.end))

    print(f"contract : {contract.title}")
    print(f"depot    : {scenario.depot_name}, {len(scenario.buses)} buses")
    print(f"fees     : {rupees(pipeline.engine.monthly_fees_paise)} for each month")
    print(f"span     : {args.start} to {args.end}, {result.packets} packets")
    print(f"rejected : {dict(result.rejected) or 'none'}")
    print()
    for alert in result.alerts:
        when = _local(scenario, alert.ts_ms)
        print(f"{when}  {alert.severity:<7}  {alert.title}  [{rupees(alert.money_at_risk_paise)}]")
    print()
    if result.kpi_states:
        final = result.kpi_states[-1]
        peak = max(result.kpi_states, key=lambda state: state.damages_paise)
        print(f"start punctuality now : {final.value_pct}% (guaranteed {final.guaranteed_pct}%)")
        print(f"trips due / on time   : {final.trips_due} / {final.trips_on_time}")
        print(f"damages if month ends : {rupees(final.damages_paise)}")
        print(
            f"highest in this span  : {rupees(peak.damages_paise)} "
            f"at {_local(scenario, peak.as_of_ms)}"
        )
        print(f"next late start costs : {rupees(final.late_trip_cost_paise)}")
        print(f"on-time starts needed : {final.trips_to_recover}")
    else:
        print("no trip was due in this span")
    return 0


def main(argv: list[str] | None = None) -> int:
    root = Path.cwd()
    parser = argparse.ArgumentParser(prog="contract-pulse", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    local = commands.add_parser("run-local", help="run all stages in one process")
    local.add_argument("--contract", default=str(root / "contracts" / "ebus-gcc.toml"))
    local.add_argument("--scenario", default=str(root / "scenarios" / "demo-depot.toml"))
    local.add_argument("--start", default="05:55", help="local time HH:MM")
    local.add_argument("--end", default="07:30", help="local time HH:MM")
    local.set_defaults(handler=run_local)
    args = parser.parse_args(argv)
    handler = args.handler
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
