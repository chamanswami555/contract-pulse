"""Command line entry point.

- `contract-pulse run-local`: the generator and all stages in one process,
  with no broker. The quickest way to see the logic work on a laptop.
- `contract-pulse run`: one block (the role in `CP_ROLE`) against the broker.
  This is what the container runs on the platform.
- `contract-pulse tail`: print the newest messages of one topic.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any

from contract_pulse.config import (
    STAGE_ROLES,
    ConfigError,
    KafkaSettings,
    Settings,
    load_env_file,
    load_kafka_settings,
    load_settings,
    required_topics,
)
from contract_pulse.contract import ContractError, load_contract
from contract_pulse.engine import rupees
from contract_pulse.events import Event, KpiState, MoneySummary, from_json
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario, ScenarioError, load_scenario


def simulator_clock(settings: Settings, scenario: Scenario) -> dict[str, Any]:
    """The clock of the simulator role, in the names `run_simulator` takes."""
    return {
        "start_ms": _clock_ms(scenario, settings.sim_start),
        "speed": settings.sim_speed,
        "epoch_s": settings.sim_epoch_s,
    }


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
    starts = result.states_of("start_punctuality")
    if starts:
        final = starts[-1]
        peak = max(starts, key=lambda state: state.damages_paise)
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


class _StopFlag:
    """Set by SIGTERM or SIGINT, so a block finishes its batch and closes cleanly."""

    def __init__(self) -> None:
        self.stop = False
        signal.signal(signal.SIGTERM, self._set)
        signal.signal(signal.SIGINT, self._set)

    def _set(self, _signal: int, _frame: FrameType | None) -> None:
        self.stop = True

    def __call__(self) -> bool:
        return self.stop


def _saved_money_states(kafka: KafkaSettings, settings: Settings) -> list[Event]:
    """Read the money states that are still in the output topic (the engine's memory)."""
    from contract_pulse.kafka_io import KafkaSource

    source = KafkaSource(kafka, settings.topics.money_state, settings.group, replay=True)
    states: list[Event] = []
    idle = 0
    try:
        while idle < 3:
            batch = source.poll(1000, 1.0)
            idle = 0 if batch else idle + 1
            for message in batch:
                try:
                    event = from_json(message.value)
                except ValueError:
                    continue
                if isinstance(event, KpiState | MoneySummary):
                    states.append(event)
    finally:
        source.close()
    return states


def run_block(_args: argparse.Namespace) -> int:
    # The broker client is imported here, so `run-local` works without it.
    from contract_pulse.kafka_io import KafkaSink, KafkaSource, ensure_topics, partition_count
    from contract_pulse.runner import log_json, run_simulator, run_stage
    from contract_pulse.simulator import Simulator
    from contract_pulse.stages import build_stage

    try:
        settings = load_settings(os.environ)
        kafka = load_kafka_settings(os.environ)
        contract = load_contract(settings.contract_path)
        scenario = load_scenario(settings.scenario_path)
    except (OSError, ConfigError, ContractError, ScenarioError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    created, missing = ensure_topics(kafka, settings.topics.all())
    needed = [t for t in required_topics(settings.role, settings.topics) if t in missing]
    if needed:
        print(
            f"error: these topics do not exist and this user may not create them: "
            f"{', '.join(needed)}. Create them in the Kafka dashboard, then start again.",
            file=sys.stderr,
        )
        return 2
    control_ready = settings.topics.control not in missing
    log_json(
        "topics_ready",
        role=settings.role,
        run=settings.run,
        created=created,
        missing=missing,
        demo_faults=control_ready,
    )
    if settings.role == "dashboard":
        from contract_pulse.dashboard import serve

        return serve(settings, kafka, contract, scenario, control_ready=control_ready)
    stop = _StopFlag()
    sink = KafkaSink(kafka)
    if settings.role == "simulator":
        run_simulator(
            Simulator(scenario),
            sink,
            settings.topics.raw,
            stop,
            **simulator_clock(settings, scenario),
            # Only commands that come from now on: an old command must not act again.
            control=(
                KafkaSource(
                    kafka, settings.topics.control, settings.group, replay=True, from_end=True
                )
                if control_ready
                else None
            ),
        )
        return 0
    if settings.role in STAGE_ROLES:
        input_topic = {
            "gate": settings.topics.raw,
            "trips": settings.topics.clean,
            "engine": settings.topics.trip_events,
        }[settings.role]
        partitions = partition_count(kafka, input_topic)
        log_json("input_topic", topic=input_topic, partitions=partitions)
        saved = _saved_money_states(kafka, settings) if settings.role == "engine" else []
        if settings.role == "engine":
            log_json("engine_restore", states_read=len(saved))
        stage = build_stage(
            settings, contract, scenario, input_partitions=partitions, restore_from=saved
        )
        # The gate keeps no state that matters, so it continues where it stopped.
        # The other stages rebuild their state by reading their topic from the start.
        source = KafkaSource(
            kafka, stage.input_topic, settings.group, replay=settings.role != "gate"
        )
        run_stage(stage, source, sink, stop)
        return 0
    print(f"error: role {settings.role} cannot run", file=sys.stderr)
    return 2


def preview(args: argparse.Namespace) -> int:
    from contract_pulse.dashboard import serve_preview

    try:
        contract = load_contract(args.contract)
        scenario = load_scenario(args.scenario)
    except (OSError, ContractError, ScenarioError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"open http://127.0.0.1:{args.port}/  (Ctrl+C stops it)")
    return serve_preview(
        contract,
        scenario,
        port=args.port,
        start_ms=_clock_ms(scenario, args.start),
        speed=args.speed,
        control_token=os.environ.get("CP_CONTROL_TOKEN", ""),
    )


def make_topics(_args: argparse.Namespace) -> int:
    from contract_pulse.kafka_io import ensure_topics

    try:
        # The topic names do not depend on the role; any role gives the same set.
        settings = load_settings({"CP_ROLE": "gate", **os.environ})
        kafka = load_kafka_settings(os.environ)
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    created, missing = ensure_topics(kafka, settings.topics.all())
    for topic in settings.topics.all():
        state = "created" if topic in created else "MISSING" if topic in missing else "exists "
        print(f"{state}  {topic}")
    if missing:
        print("This user may not create topics. Create the missing ones in the Kafka dashboard.")
    return 1 if missing else 0


def tail(args: argparse.Namespace) -> int:
    from contract_pulse.kafka_io import KafkaSource

    try:
        kafka = load_kafka_settings(os.environ)
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    prefix = os.environ.get("CP_PREFIX", "")
    if not prefix or not args.topic.startswith(f"{prefix}_"):
        print("error: set CP_PREFIX, and name a topic that starts with it", file=sys.stderr)
        return 2
    source = KafkaSource(kafka, args.topic, f"{prefix}_cp_tail", replay=True)
    kept: list[str] = []
    total = 0
    idle = 0
    try:
        while idle < args.idle_polls:
            batch = source.poll(1000, 1.0)
            idle = 0 if batch else idle + 1
            total += len(batch)
            kept = (kept + [f"{m.key}  {m.value}" for m in batch])[-args.last :]
    finally:
        source.close()
    for line in kept:
        print(line[: args.width])
    print(f"-- {total} messages in {args.topic}, the newest {len(kept)} shown")
    return 0


def main(argv: list[str] | None = None) -> int:
    root = Path.cwd()
    parser = argparse.ArgumentParser(prog="contract-pulse", description=__doc__)
    parser.add_argument("--env-file", help="read settings from a KEY=VALUE file")
    commands = parser.add_subparsers(dest="command", required=True)

    local = commands.add_parser("run-local", help="run all stages in one process, no broker")
    local.add_argument("--contract", default=str(root / "contracts" / "ebus-gcc.toml"))
    local.add_argument("--scenario", default=str(root / "scenarios" / "demo-depot.toml"))
    local.add_argument("--start", default="05:55", help="local time HH:MM")
    local.add_argument("--end", default="07:30", help="local time HH:MM")
    local.set_defaults(handler=run_local)

    block = commands.add_parser("run", help="run one block (CP_ROLE) against the broker")
    block.set_defaults(handler=run_block)

    tail_parser = commands.add_parser("tail", help="print the newest messages of a topic")
    tail_parser.add_argument("topic")
    tail_parser.add_argument("--last", type=int, default=10)
    tail_parser.add_argument("--width", type=int, default=400)
    tail_parser.add_argument("--idle-polls", type=int, default=3)
    tail_parser.set_defaults(handler=tail)

    topics_parser = commands.add_parser("topics", help="create the topics of this run")
    topics_parser.set_defaults(handler=make_topics)

    preview_parser = commands.add_parser(
        "preview", help="serve the screen on this machine, no broker needed"
    )
    preview_parser.add_argument("--contract", default=str(root / "contracts" / "ebus-gcc.toml"))
    preview_parser.add_argument("--scenario", default=str(root / "scenarios" / "demo-depot.toml"))
    preview_parser.add_argument("--port", type=int, default=8080)
    preview_parser.add_argument("--start", default="06:05", help="local time HH:MM")
    preview_parser.add_argument("--speed", type=float, default=10.0)
    preview_parser.set_defaults(handler=preview)

    args = parser.parse_args(argv)
    if args.env_file:
        try:
            for key, value in load_env_file(args.env_file).items():
                os.environ.setdefault(key, value)  # a variable that is already set wins
        except (OSError, ConfigError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    handler = args.handler
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
