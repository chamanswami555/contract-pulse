"""The board, the web routes and the demo commands, with no broker."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from contract_pulse.board import Board
from contract_pulse.contract import Contract
from contract_pulse.dashboard import feed_board
from contract_pulse.engine import Engine
from contract_pulse.events import Alert, MoneySummary, Position, TripEvent
from contract_pulse.gate import Gate
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.runner import run_simulator
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator
from contract_pulse.stages import Message
from contract_pulse.web import Picture, create_app, sse_events

HOUR_MS = 3_600_000
TESTS = Path(__file__).parent
STATIC = TESTS.parent / "src" / "contract_pulse" / "static"
TOKEN = "a-test-token-of-24-chars"


def morning_board(contract: Contract, scenario: Scenario) -> tuple[Board, LocalPipeline]:
    """A board fed with everything the pipeline wrote between 05:54 and 07:30."""
    pipeline = LocalPipeline(contract, scenario)
    board = Board()
    positions = Gate(scenario)  # its own gate: the pipeline's gate would see a duplicate
    day = scenario.day_start_ms()
    for _ts, _imei, line in pipeline.simulator.packets(
        day + int(5.9 * HOUR_MS), day + int(7.5 * HOUR_MS)
    ):
        board.apply(positions.process(line))
        for out in pipeline.feed(line):
            board.apply(out)
    for fact in pipeline.result.facts:  # the trip facts and the data windows
        board.apply(fact)
    return board, pipeline


@pytest.fixture(scope="module")
def morning(contract: Contract, scenario: Scenario) -> tuple[Board, LocalPipeline]:
    return morning_board(contract, scenario)


def test_the_board_shows_what_the_pipeline_wrote(
    morning: tuple[Board, LocalPipeline], scenario: Scenario
) -> None:
    board, pipeline = morning
    result = pipeline.result
    shot = board.snapshot()
    final = result.states_of("start_punctuality")[-1]
    assert shot["kpi"]["trips_due"] == final.trips_due
    assert shot["kpi"]["damages_paise"] == final.damages_paise

    saved = [a for a in result.alerts if a.severity == "saved"]
    late = [
        a
        for a in result.alerts
        if a.severity in ("loss", "notice") and a.rule_id == "start_punctuality"
    ]
    speeding = [a for a in result.alerts if a.rule_id == "overspeed"]
    assert shot["today"]["infractions"] == len(speeding) > 0
    assert shot["today"]["infraction_paise"] == 300_000 * len(speeding)
    assert shot["summary"]["total_paise"] == result.summaries[-1].total_paise
    warnings = [a for a in result.alerts if a.severity == "warning"]
    assert shot["today"]["warnings"] == len(warnings) == 12
    assert shot["today"]["saved"] == len(saved) == 3
    assert shot["today"]["late"] == len(late) == 9
    assert shot["today"]["saved_paise"] == sum(a.money_at_risk_paise for a in saved)
    assert shot["today"]["loss_paise"] == sum(a.money_at_risk_paise for a in late)
    assert shot["today"]["ledger_sum_paise"] == sum(e.delta_paise for e in result.ledger)
    assert shot["open_warnings"] == []  # every warning ended as saved or late
    assert len(shot["buses"]) == len(scenario.buses)
    # The chart follows the total of all rules, one point for each five minutes.
    assert shot["history"][-1][1] == result.summaries[-1].total_paise
    times = [point[0] for point in shot["history"]]
    assert times == sorted(times) and len({t // 300_000 for t in times}) == len(times)
    assert "ledger" not in shot  # the ledger has its own route
    assert all(entry["delta_paise"] > 0 for entry in board.ledger())
    # What the board took from the pipeline, by kind.
    taken = shot["pipeline"]
    assert taken["trip_facts"] == len(result.trip_events)
    assert taken["data_windows"] == len(result.data_windows) > 0
    assert taken["money_messages"] == len(result.kpi_states) + len(result.summaries)
    assert taken["last_window"] == [500, 500]
    assert shot["today"]["no_data"] == 0

    # One mark for each start, in order: o on time, s saved, l late.
    results = [e for e in result.trip_events if e.kind == "start_result"]
    assert shot["starts"] == {"on_time": len(results) - 12, "saved": 3, "late": 9}
    assert len(shot["tape"]) == min(180, len(results))
    assert set(shot["tape"]) <= {"o", "s", "l"}


def test_the_same_message_twice_changes_no_count(
    morning: tuple[Board, LocalPipeline],
) -> None:
    board, pipeline = morning
    before = board.snapshot()["today"]
    for alert in pipeline.result.alerts:
        board.apply(alert)
    for entry in pipeline.result.ledger:
        board.apply(entry)
    starts = pipeline.result.states_of("start_punctuality")
    board.apply(starts[0])  # an old state after a newer one
    after = board.snapshot()
    assert after["today"] == before
    assert after["kpi"]["trips_due"] == starts[-1].trips_due


def test_a_warning_stays_open_until_its_trip_is_settled(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board()
    pipeline = LocalPipeline(contract, scenario)
    day = scenario.day_start_ms()
    # Stop at 06:13: the first two buses were warned at 06:12 and are not settled yet.
    for _ts, _imei, line in pipeline.simulator.packets(
        day + int(5.9 * HOUR_MS), day + 6 * HOUR_MS + 13 * 60_000
    ):
        for out in pipeline.feed(line):
            board.apply(out)
    shot = board.snapshot()
    assert len(shot["open_warnings"]) == 2
    assert {w["severity"] for w in shot["open_warnings"]} == {"warning"}


def test_a_warning_with_no_result_leaves_the_list_two_minutes_after_its_deadline(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    bus = scenario.buses[0]
    at_risk = TripEvent(
        event_id="T1:start_at_risk", kind="start_at_risk", trip_id="T1", bus_id=bus.bus_id,
        route_id="R1", depot_id="D1", scheduled_start_ms=start, deadline_ms=start + 300_000,
        ts_ms=start + 120_000, on_time=None, delay_s=None, evidence="not_departed",
    )  # fmt: skip
    for out in engine.on_trip_event(at_risk):
        board.apply(out)

    def seen_at(ms: int) -> Position:
        return Position(
            event_id=f"p:{ms}", bus_id=bus.bus_id, imei=bus.imei, ts_ms=ms, lat=12.95, lon=77.6,
            speed_kmh=0.0, heading_deg=0.0, ignition=True, fix=True, live=True, seq=0,
        )  # fmt: skip

    board.apply(seen_at(start + 300_000 + 120_000))  # two minutes after the deadline
    shot = board.snapshot()
    assert [w["trip_id"] for w in shot["open_warnings"]] == ["T1"]
    assert shot["buses"][0][4] == "at_risk"
    board.apply(seen_at(start + 300_000 + 121_000))  # one second more
    shot = board.snapshot()
    assert shot["open_warnings"] == []
    assert shot["buses"][0][4] == "parked"
    assert shot["today"]["warnings"] == 1  # it stays in the count of the day


class ListSource:
    def __init__(self, messages: list[Message]) -> None:
        self._messages = list(messages)

    def poll(self, max_messages: int, timeout_s: float) -> list[Message]:
        batch, self._messages = self._messages, []
        return batch

    def commit(self) -> None:
        return None

    def close(self) -> None:
        return None

    def empty(self) -> bool:
        return not self._messages


def test_the_feeder_skips_what_is_not_a_message(
    morning: tuple[Board, LocalPipeline],
) -> None:
    _, pipeline = morning
    good = [Message("t", "k", a.to_json()) for a in pipeline.result.alerts[:3]]
    source = ListSource([Message("t", "k", "not json"), *good, Message("t", "k", '{"v":1}')])
    board = Board()
    applied = feed_board(board, [source], source.empty, log=lambda *a, **k: None)
    assert applied == 3
    assert len(board.snapshot()["alerts"]) == 3


def client(
    board: Board, contract: Contract, scenario: Scenario, sent: list[dict[str, Any]], token: str
) -> TestClient:
    app = create_app(board, contract, scenario, publish=sent.append, control_token=token)
    return TestClient(app)


def test_read_routes_and_security_headers(
    morning: tuple[Board, LocalPipeline], contract: Contract, scenario: Scenario
) -> None:
    board, _ = morning
    web = client(board, contract, scenario, [], TOKEN)
    meta = web.get("/api/meta")
    assert meta.status_code == 200
    assert meta.json()["synthetic"] is True
    assert meta.json()["rule"]["clause"] == "20.4"
    assert len(meta.json()["routes"]) == len(scenario.routes)
    assert meta.json()["can_control"] is True
    assert "default-src 'self'" in meta.headers["content-security-policy"]
    assert meta.headers["x-content-type-options"] == "nosniff"

    state = web.get("/api/state")
    assert state.status_code == 200
    assert state.json()["today"]["warnings"] == 12
    assert web.get("/healthz").json() == {"ok": True}
    ledger = web.get("/api/ledger").json()
    assert ledger and {"clause", "explain", "delta_paise", "cause_event_id"} <= set(ledger[0])
    opening = meta.json()["opening"]
    assert (opening["month"], opening["trips_due"]) == ("2026-11", scenario.month.opening_trips_due)
    page = web.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]


FAULT = {"route_id": "R3", "count": 5, "delay_s": 420}


def test_a_fault_needs_the_token(contract: Contract, scenario: Scenario) -> None:
    sent: list[dict[str, Any]] = []
    web = client(Board(), contract, scenario, sent, TOKEN)
    assert web.post("/api/fault", json=FAULT).status_code == 401
    wrong = web.post("/api/fault", json=FAULT, headers={"X-Control-Token": TOKEN[:-1] + "x"})
    assert wrong.status_code == 401
    assert sent == []

    ok = web.post("/api/fault", json=FAULT, headers={"X-Control-Token": TOKEN})
    assert ok.status_code == 202
    assert sent == [{"cmd": "delay_next_starts", **FAULT}]

    # A second request at once is refused: one fault in two seconds at most.
    again = web.post("/api/fault", json=FAULT, headers={"X-Control-Token": TOKEN})
    assert again.status_code == 429
    assert len(sent) == 1


def test_with_no_token_set_the_fault_route_is_closed(
    contract: Contract, scenario: Scenario
) -> None:
    sent: list[dict[str, Any]] = []
    web = client(Board(), contract, scenario, sent, "")
    assert web.get("/api/meta").json()["can_control"] is False
    assert web.post("/api/fault", json=FAULT, headers={"X-Control-Token": ""}).status_code == 403
    assert sent == []


@pytest.mark.parametrize(
    "body",
    [
        {**FAULT, "route_id": "R99"},
        {**FAULT, "count": 0},
        {**FAULT, "count": 51},
        {**FAULT, "count": "5"},
        {**FAULT, "count": True},
        {**FAULT, "delay_s": 0},
        {**FAULT, "delay_s": 3601},
        {"route_id": "R3"},
    ],
)
def test_a_fault_out_of_range_is_refused(
    contract: Contract, scenario: Scenario, body: dict[str, Any]
) -> None:
    sent: list[dict[str, Any]] = []
    web = client(Board(), contract, scenario, sent, TOKEN)
    response = web.post("/api/fault", json=body, headers={"X-Control-Token": TOKEN})
    assert response.status_code == 422
    assert sent == []


def test_a_body_that_is_not_json_or_too_large_is_refused(
    contract: Contract, scenario: Scenario
) -> None:
    web = client(Board(), contract, scenario, [], TOKEN)
    headers = {"X-Control-Token": TOKEN}
    assert web.post("/api/fault", content=b"{", headers=headers).status_code == 400
    assert web.post("/api/fault", content=b"[1]", headers=headers).status_code == 400
    assert web.post("/api/fault", content=b" " * 3000, headers=headers).status_code == 413
    # A body that does not say its size is not read at all.
    sent: list[dict[str, Any]] = []
    web = client(Board(), contract, scenario, sent, TOKEN)
    pieces = iter([b'{"route_id":"R3",', b'"count":5,"delay_s":420}'])
    assert web.post("/api/fault", content=pieces, headers=headers).status_code == 413
    assert sent == []


def test_an_older_summary_does_not_take_the_place_of_a_newer_one(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    start = scenario.day_start_ms() + 6 * HOUR_MS

    def summary(minute: int, total: int) -> MoneySummary:
        return MoneySummary(
            event_id=f"s{minute}", depot_id="D1", month="2026-11", as_of_ms=start + minute * 60_000,
            monthly_fees_paise=1, total_paise=total,
        )  # fmt: skip

    for minute, total in ((0, 100), (20, 300), (7, 200)):  # the last one is older
        board.apply(summary(minute, total))
    shot = board.snapshot()
    assert shot["summary"]["event_id"] == "s20"
    assert [point[1] for point in shot["history"]] == [100, 300]


def test_a_warned_bus_that_went_silent_is_counted_and_leaves_the_list(
    contract: Contract, scenario: Scenario
) -> None:
    board = Board(scenario.utc_offset_minutes)
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS

    def fact(kind: str) -> TripEvent:
        return TripEvent(
            event_id=f"T1:{kind}", kind=kind, trip_id="T1", bus_id="EB-001", route_id="R1",
            depot_id="D1", scheduled_start_ms=start, deadline_ms=start + 300_000,
            ts_ms=start + 120_000, on_time=None, delay_s=None, evidence="x",
        )  # fmt: skip

    for kind in ("start_at_risk", "start_unknown"):
        for out in engine.on_trip_event(fact(kind)):
            board.apply(out)
    shot = board.snapshot()
    assert (shot["today"]["warnings"], shot["today"]["no_data"]) == (1, 1)
    assert shot["open_warnings"] == []


def test_the_stream_sends_the_picture_only_when_it_changed(
    morning: tuple[Board, LocalPipeline],
) -> None:
    board, pipeline = morning
    loops = {"left": 3}

    async def is_disconnected() -> bool:
        loops["left"] -= 1
        return loops["left"] < 0

    async def no_sleep(_seconds: float) -> None:
        return None

    picture = Picture(board)

    async def collect() -> list[str]:
        return [chunk async for chunk in sse_events(picture, is_disconnected, sleep=no_sleep)]

    chunks = asyncio.run(collect())
    assert len(chunks) == 1  # three loops, one picture: nothing changed in between
    assert chunks[0].startswith("data: ") and chunks[0].endswith("\n\n")
    final = pipeline.result.states_of("start_punctuality")[-1]
    first = json.loads(chunks[0][6:])
    assert first["kpi"]["trips_due"] == final.trips_due
    assert set(first) == set(board.snapshot())  # the first message is the whole picture


def test_after_the_first_message_a_viewer_gets_only_the_parts_that_changed(
    morning: tuple[Board, LocalPipeline], scenario: Scenario
) -> None:
    board, _ = morning
    picture = Picture(board)
    bus = scenario.buses[0]
    loops = {"done": 0}

    async def is_disconnected() -> bool:
        return loops["done"] >= 2

    async def one_bus_moves(_seconds: float) -> None:
        loops["done"] += 1
        ts_ms = board.snapshot()["sim_time_ms"] + 10_000
        board.apply(
            Position(
                event_id=f"p:{ts_ms}",
                bus_id=bus.bus_id,
                imei=bus.imei,
                ts_ms=ts_ms,
                lat=12.9,
                lon=77.6,
                speed_kmh=20.0,
                heading_deg=0.0,
                ignition=True,
                fix=True,
                live=True,
                seq=0,
            )
        )

    async def collect() -> list[str]:
        return [c async for c in sse_events(picture, is_disconnected, sleep=one_bus_moves)]

    whole, change = (json.loads(chunk[6:]) for chunk in asyncio.run(collect()))
    assert set(change) == {"version", "sim_time_ms", "buses", "pipeline"}
    assert len(json.dumps(change)) < len(json.dumps(whole)) // 4
    # The text of the picture is made once for a version, for every viewer.
    assert picture.parts()[1] is picture.parts()[1]
    assert json.loads(picture.full()) == board.snapshot()


def test_a_command_delays_the_next_starts_of_one_route(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    now = scenario.day_start_ms() + 7 * HOUR_MS
    command = {"cmd": "delay_next_starts", "route_id": "R3", "count": 4, "delay_s": 420}
    delayed = simulator.apply_command(command, now)
    assert len(delayed) == 4
    by_id = {trip.trip_id: trip for trip in simulator.plan}
    assert all(by_id[t].route_id == "R3" and by_id[t].scheduled_start_ms > now for t in delayed)
    for trip_id in delayed:
        actual = next(
            a for a in simulator.actual_trips(by_id[trip_id].bus_id) if a.trip.trip_id == trip_id
        )
        assert actual.start_ms - actual.trip.scheduled_start_ms >= 420_000
    # The same command again takes the four trips after those, not the same ones.
    assert set(simulator.apply_command(command, now)).isdisjoint(delayed)


@pytest.mark.parametrize(
    "command",
    [
        None,
        "delay",
        [],
        {"cmd": "shutdown"},
        {"cmd": "delay_next_starts", "route_id": "R99", "count": 3, "delay_s": 420},
        {"cmd": "delay_next_starts", "route_id": "R3", "count": 500, "delay_s": 420},
        {"cmd": "delay_next_starts", "route_id": "R3", "count": 3, "delay_s": -5},
        {"cmd": "delay_next_starts", "route_id": "R3", "count": 3.5, "delay_s": 420},
        {"cmd": "delay_next_starts", "route_id": ["R3"], "count": 3, "delay_s": 420},
    ],
)
def test_a_wrong_command_changes_nothing(scenario: Scenario, command: object) -> None:
    simulator = Simulator(scenario)
    assert simulator.apply_command(command, scenario.day_start_ms() + 7 * HOUR_MS) == []


def test_the_simulator_loop_applies_a_command_from_the_control_topic(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    command = {"cmd": "delay_next_starts", "route_id": "R4", "count": 2, "delay_s": 600}
    control = ListSource([Message("control", "command", json.dumps(command))])
    logged: list[tuple[str, dict[str, Any]]] = []
    ticks = {"left": 2}

    class Sink:
        def send(self, message: Message) -> None:
            return None

        def flush(self) -> None:
            return None

    def sleep(_seconds: float) -> None:
        ticks["left"] -= 1

    run_simulator(
        simulator,
        Sink(),
        "raw",
        lambda: ticks["left"] <= 0,
        start_ms=scenario.day_start_ms() + 7 * HOUR_MS,
        speed=30.0,
        control=control,
        log=lambda event, **fields: logged.append((event, fields)),
        now=lambda: 0.0,
        sleep=sleep,
    )
    commands = [fields for event, fields in logged if event == "simulator_command"]
    assert len(commands) == 1
    assert commands[0]["accepted"] is True
    assert len(commands[0]["trips"]) == 2


def test_the_page_is_one_document_that_works_under_any_path_prefix(
    contract: Contract, scenario: Scenario
) -> None:
    """Behind an ingress the screen lives under a path that the server never sees.

    So the page must not name any address of its own: the style and the script
    are inside it, and the policy allows exactly those two blocks by hash.
    """
    web = client(Board(), contract, scenario, [], TOKEN)
    page = web.get("/")
    html = page.text
    assert 'href="/' not in html and 'src="/' not in html and '"/api/' not in html
    assert "<!--STYLE-->" not in html and "<!--SCRIPT-->" not in html and "<!--ICON-->" not in html
    assert "const BASE = location.pathname" in html

    policy = page.headers["content-security-policy"]
    style = html[html.index("<style>") + 7 : html.index("</style>")]
    script = html[html.index("<script>") + 8 : html.index("</script>")]
    for block, kind in ((style, "style-src"), (script, "script-src")):
        digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
        assert f"{kind} 'sha256-{digest}'" in policy
    assert "unsafe-inline" not in policy


def test_the_board_counts_what_the_gate_refused_by_reason(scenario: Scenario) -> None:
    board = Board(scenario.utc_offset_minutes)
    gate = Gate(scenario)
    # A telematics message of another source: valid JSON, but not a packet of this fleet.
    foreign = '{"deviceId":"SIM-0001","timestamp":1795930000000,"latitude":12.97,"speed":41.2}'
    for raw in (foreign, foreign + " ", "$" + "x" * 5000):
        board.apply(gate.process(raw))
    assert board.snapshot()["pipeline"]["refused"] == {"bad_frame": 2, "too_long": 1}
    assert board.snapshot()["pipeline"]["positions"] == 0


def test_the_page_script_draws_a_filled_picture_without_an_error(
    contract: Contract, scenario: Scenario, tmp_path: Path
) -> None:
    """The script of the screen runs in Node against a small stand-in for a browser.

    It gets real answers of the routes: a morning with late starts, starts in time after a
    warning and refused packets, and then, as a message of the stream, a moment with open
    warnings. Every list must be drawn, and nothing may go to the error console.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is not installed")
    board, _ = morning_board(contract, scenario)
    gate = Gate(scenario)
    for raw in ('{"vehicleId":"X1","speed":22.4}', '{"vehicleId":"X2","speed":30.1}'):
        board.apply(gate.process(raw))
    web = client(board, contract, scenario, [], TOKEN)
    state = web.get("/api/state").json()
    kinds = {alert["severity"] for alert in state["alerts"]}
    assert {"loss", "saved"} <= kinds  # the picture has both kinds of row to draw

    early = Board(scenario.utc_offset_minutes)
    pipeline = LocalPipeline(contract, scenario)
    day = scenario.day_start_ms()
    for _ts, _imei, line in pipeline.simulator.packets(
        day + int(5.9 * HOUR_MS), day + 6 * HOUR_MS + 13 * 60_000
    ):
        for out in pipeline.feed(line):
            early.apply(out)
    later = early.snapshot()
    assert len(later["open_warnings"]) == 2

    files = {"meta": web.get("/api/meta").json(), "state": state, "later": later}
    for name, content in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(content))
    done = subprocess.run(
        [
            node,
            str(TESTS / "page_harness.js"),
            str(STATIC / "app.js"),
            str(STATIC / "index.html"),
            *(str(tmp_path / f"{name}.json") for name in files),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    drawn = json.loads(done.stdout)
    assert drawn["problems"] == [], drawn["problems"]
    rows = sum(1 for alert in state["alerts"] if alert["severity"] != "warning")
    assert drawn["after_first"]["event_rows"] == min(14, rows)
    assert drawn["after_first"]["first_event"] != ""
    assert drawn["after_first"]["rule_rows"] == len(state["summary"]["items"])
    assert "Refused by the gate: 2 not in the packet format" in drawn["after_first"]["gate"]
    assert drawn["after_first"]["where_routes"] == len(state["where"]["routes"]) > 0
    assert drawn["after_first"]["where_buses"] == len(state["where"]["buses"]) > 0
    assert drawn["after_first"]["where_hidden"] is False
    assert drawn["queue_items"] == 2
    assert drawn["status"] == "Live, synthetic data"
    assert drawn["stream_url"] == "/some-prefix/api/stream"


def test_the_money_of_the_day_is_also_shown_by_route_and_by_bus(
    morning: tuple[Board, LocalPipeline],
) -> None:
    board, _ = morning
    shot = board.snapshot()
    routes, buses = shot["where"]["routes"], shot["where"]["buses"]
    today = shot["today"]
    # The rows of the routes add up to the figures of the day: nothing is counted twice or lost.
    assert sum(row["late"] for row in routes) == today["late"]
    assert sum(row["late_paise"] for row in routes) == today["loss_paise"]
    assert sum(row["saved"] for row in routes) == today["saved"]
    assert sum(row["saved_paise"] for row in routes) == today["saved_paise"]
    assert sum(row["speed"] for row in routes) == today["infractions"]
    assert today["late"] > 0 and today["saved"] > 0
    # The buses are those that cost money today, the most costly first, five at most.
    costs = [row["late_paise"] + row["speed_paise"] for row in buses]
    assert 0 < len(buses) <= 5
    assert costs == sorted(costs, reverse=True) and min(costs) > 0


def test_a_new_day_starts_the_tables_by_route_and_by_bus_again(
    contract: Contract, scenario: Scenario
) -> None:
    board, _ = morning_board(contract, scenario)
    assert len(board.snapshot()["where"]["routes"]) > 1
    board.apply(
        Alert(
            event_id="next-day:alert",
            severity="loss",
            depot_id="D1",
            ts_ms=scenario.day_start_ms(1) + 7 * HOUR_MS,
            title="Late start",
            money_at_risk_paise=74_500,
            deadline_ms=None,
            action="",
            trip_id="next-day-trip",
            bus_id="EB-001",
            route_id="R1",
            clause="20.4",
            cause_event_id="next-day:cause",
        )
    )
    where = board.snapshot()["where"]
    assert [row["route_id"] for row in where["routes"]] == ["R1"]
    assert where["routes"][0]["late"] == 1 and where["routes"][0]["late_paise"] == 74_500
    assert [row["bus_id"] for row in where["buses"]] == ["EB-001"]
