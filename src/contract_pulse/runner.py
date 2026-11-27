"""The loops that keep a block running: read, handle, write, repeat.

The loops know nothing about the broker. They talk to a `Source` and a
`Sink`; `kafka_io` gives the real ones, the tests give simple ones.

Delivery is at least once: outputs are flushed before the input position is
saved, so a crash can repeat a message and can never lose one. Repeats are
harmless because every output carries an id that is the same each time.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from contract_pulse.simulator import Simulator
from contract_pulse.stages import Message, Stage


class Source(Protocol):
    def poll(self, max_messages: int, timeout_s: float) -> list[Message]: ...
    def commit(self) -> None: ...
    def close(self) -> None: ...


class Sink(Protocol):
    def send(self, message: Message) -> None: ...
    def flush(self) -> None: ...


Log = Callable[..., None]


def log_json(event: str, **fields: object) -> None:
    """One JSON line on stdout. Never pass a secret or a full message here."""
    record = {"ts": round(time.time(), 3), "event": event, **fields}
    print(json.dumps(record, separators=(",", ":"), sort_keys=True), file=sys.stdout, flush=True)


@dataclass(slots=True)
class Stats:
    consumed: int = 0
    produced: int = 0
    failed: int = 0


def run_stage(
    stage: Stage,
    source: Source,
    sink: Sink,
    should_stop: Callable[[], bool],
    *,
    log: Log = log_json,
    batch_size: int = 500,
    poll_timeout_s: float = 1.0,
    report_every_s: float = 10.0,
    clock: Callable[[], float] = time.monotonic,
) -> Stats:
    """Run one stage until `should_stop()` is true. Returns the counts."""
    stats = Stats()
    next_report = clock() + report_every_s
    log("stage_started", stage=stage.name, input=stage.input_topic)
    try:
        while not should_stop():
            batch = source.poll(batch_size, poll_timeout_s)
            for message in batch:
                stats.consumed += 1
                try:
                    outputs = stage.handle(message)
                except Exception as error:  # one bad message must not stop the stream
                    stats.failed += 1
                    log("message_failed", stage=stage.name, key=message.key, error=repr(error))
                    continue
                for output in outputs:
                    sink.send(output)
                    stats.produced += 1
            if batch:
                sink.flush()
                source.commit()
            if clock() >= next_report:
                next_report = clock() + report_every_s
                log(
                    "stage_progress",
                    stage=stage.name,
                    consumed=stats.consumed,
                    produced=stats.produced,
                    failed=stats.failed,
                )
    finally:
        sink.flush()
        source.close()
        log(
            "stage_stopped",
            stage=stage.name,
            consumed=stats.consumed,
            produced=stats.produced,
            failed=stats.failed,
        )
    return stats


def run_simulator(
    simulator: Simulator,
    sink: Sink,
    topic: str,
    should_stop: Callable[[], bool],
    *,
    start_ms: int,
    speed: float,
    control: Source | None = None,
    log: Log = log_json,
    tick_s: float = 0.2,
    report_every_s: float = 10.0,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Write the packets of the synthetic fleet as the simulated clock moves.

    The simulated clock starts at `start_ms` and runs `speed` times faster
    than the real one. Returns the number of packets written.
    """
    started = now()
    sent_until_ms = start_ms
    written = 0
    next_report = started + report_every_s
    log("simulator_started", topic=topic, speed=speed, buses=len(simulator.scenario.buses))
    try:
        while not should_stop():
            sim_now_ms = start_ms + int((now() - started) * speed * 1000)
            if control is not None:
                for message in control.poll(20, 0.0):
                    try:
                        command = json.loads(message.value)
                    except ValueError:
                        command = None
                    delayed = simulator.apply_command(command, sent_until_ms)
                    log("simulator_command", accepted=bool(delayed), trips=delayed)
            for _ts_ms, imei, line in simulator.packets(sent_until_ms, sim_now_ms):
                sink.send(Message(topic, imei, line))
                written += 1
            sent_until_ms = sim_now_ms
            if now() >= next_report:
                next_report = now() + report_every_s
                sink.flush()  # also brings a delivery failure to the surface
                log("simulator_progress", written=written, sim_time_ms=sim_now_ms)
            sleep(tick_s)
    finally:
        sink.flush()
        if control is not None:
            control.close()
        log("simulator_stopped", written=written)
    return written
