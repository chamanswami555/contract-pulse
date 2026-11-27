"""The dashboard block: reads the output topics and serves the screen.

One thread reads the topics into the board. The web server answers from the
board. The money topics are read from the start, so a restart shows the same
picture again; positions are read from now on, because only the newest
position of a bus matters.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

import uvicorn

from contract_pulse.board import Board
from contract_pulse.config import KafkaSettings, Settings
from contract_pulse.contract import Contract
from contract_pulse.events import Position, from_json
from contract_pulse.kafka_io import KafkaSink, KafkaSource
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.runner import Log, Source, log_json
from contract_pulse.scenario import Scenario
from contract_pulse.stages import Message
from contract_pulse.web import create_app

RETRY_AFTER_S = 3.0


def feed_board(
    board: Board,
    sources: list[Source],
    should_stop: Callable[[], bool],
    *,
    log: Log = log_json,
    poll_timeout_s: float = 0.1,
) -> int:
    """Read every source in turn into the board. Returns the messages applied."""
    applied = 0
    while not should_stop():
        try:
            for source in sources:
                for message in source.poll(500, poll_timeout_s):
                    try:
                        board.apply(from_json(message.value))
                        applied += 1
                    except ValueError:
                        continue  # not one of our messages: skip it
        except Exception as error:  # the screen must survive a broker hiccup
            log("board_feed_error", error=repr(error))
            time.sleep(RETRY_AFTER_S)
    return applied


def serve_preview(
    contract: Contract,
    scenario: Scenario,
    *,
    port: int,
    start_ms: int,
    speed: float,
    control_token: str,
) -> int:
    """The screen with no broker: the generator and all stages run in this process.

    For a look at the screen on a laptop. It binds to this machine only.
    """
    pipeline = LocalPipeline(contract, scenario)
    board = Board()
    stop = threading.Event()
    commands: list[dict[str, Any]] = []
    lock = threading.Lock()

    def run() -> None:
        started = time.monotonic()
        sent_until_ms = start_ms
        while not stop.is_set():
            sim_now_ms = start_ms + int((time.monotonic() - started) * speed * 1000)
            with lock:
                pending, commands[:] = list(commands), []
            for command in pending:
                pipeline.simulator.apply_command(command, sent_until_ms)
            for _ts, _imei, line in pipeline.simulator.packets(sent_until_ms, sim_now_ms):
                checked = pipeline.gate.process(line)
                board.apply(checked)
                for trip_event in (
                    pipeline.matcher.on_position(checked) if isinstance(checked, Position) else []
                ):
                    board.apply(trip_event)
                    for out in pipeline.engine.on_trip_event(trip_event):
                        board.apply(out)
            sent_until_ms = sim_now_ms
            time.sleep(0.2)

    def publish(command: dict[str, Any]) -> None:
        with lock:
            commands.append(command)

    worker = threading.Thread(target=run, name="preview-pipeline", daemon=True)
    worker.start()
    app = create_app(board, contract, scenario, publish=publish, control_token=control_token)
    log_json("preview_started", port=port, speed=speed)
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    finally:
        stop.set()
        worker.join(timeout=5)
    return 0


def serve(
    settings: Settings,
    kafka: KafkaSettings,
    contract: Contract,
    scenario: Scenario,
    *,
    control_ready: bool = True,
) -> int:
    board = Board()
    topics = settings.topics
    sources: list[Source] = [
        KafkaSource(kafka, topic, settings.group, replay=True)
        for topic in (topics.trip_events, topics.money_state, topics.money_ledger, topics.alerts)
    ]
    sources.append(KafkaSource(kafka, topics.clean, settings.group, replay=True, from_end=True))

    stop = threading.Event()
    feeder = threading.Thread(
        target=feed_board, args=(board, sources, stop.is_set), name="board-feeder", daemon=True
    )
    feeder.start()

    sink = KafkaSink(kafka)
    send_lock = threading.Lock()

    def publish(command: dict[str, Any]) -> None:
        with send_lock:
            sink.send(Message(topics.control, "command", json.dumps(command)))
            sink.flush()

    # With no control topic there is nowhere to send a demo fault: the route stays closed.
    app = create_app(
        board,
        contract,
        scenario,
        publish=publish if control_ready else None,
        control_token=settings.control_token,
    )
    log_json(
        "dashboard_started",
        port=settings.http_port,
        control=bool(settings.control_token) and control_ready,
    )
    try:
        # uvicorn handles SIGTERM and SIGINT and returns when the server has closed.
        uvicorn.run(app, host="0.0.0.0", port=settings.http_port, log_level="warning")
    finally:
        stop.set()
        feeder.join(timeout=5)
        for source in sources:
            source.close()
        sink.flush()
        log_json("dashboard_stopped")
    return 0
