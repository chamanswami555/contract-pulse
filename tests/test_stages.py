"""The stages joined by topics, as on the platform, with an in-memory broker."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

import pytest

from contract_pulse.config import ROLES, ConfigError, load_settings, required_topics
from contract_pulse.contract import Contract
from contract_pulse.events import KpiState, Position, Rejected, TripEvent, from_json
from contract_pulse.gate import Gate
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator, sim_time_after
from contract_pulse.stages import Message, Stage, engine_stage, gate_stage, trips_stage

HOUR_MS = 3_600_000
ENV = {"CP_ROLE": "gate", "CP_PREFIX": "team"}


def run_through_topics(stages: list[Stage], first: list[Message]) -> dict[str, list[Message]]:
    """Deliver every message to the stage that reads its topic, until none is left."""
    readers = {stage.input_topic: stage for stage in stages}
    log: dict[str, list[Message]] = defaultdict(list)
    queue = list(first)
    while queue:
        message = queue.pop(0)
        log[message.topic].append(message)
        reader = readers.get(message.topic)
        if reader is not None:
            queue[0:0] = reader.handle(message)
    return log


def raw_messages(scenario: Scenario, topic: str, from_hour: float, to_hour: float) -> list[Message]:
    day = scenario.day_start_ms()
    packets = Simulator(scenario).packets(
        day + int(from_hour * HOUR_MS), day + int(to_hour * HOUR_MS)
    )
    return [Message(topic, imei, line) for _, imei, line in packets]


def test_topics_carry_the_same_result_as_the_direct_pipeline(
    contract: Contract, scenario: Scenario
) -> None:
    topics = load_settings(ENV).topics
    stages = [
        gate_stage(scenario, topics),
        trips_stage(contract, scenario, topics),
        engine_stage(contract, scenario, topics),
    ]
    log = run_through_topics(stages, raw_messages(scenario, topics.raw, 5.9, 7.0))

    day = scenario.day_start_ms()
    direct = LocalPipeline(contract, scenario).run(
        day + int(5.9 * HOUR_MS), day + int(7.0 * HOUR_MS)
    )
    assert [m.value for m in log[topics.trip_events]] == [e.to_json() for e in direct.facts]
    assert direct.data_windows and len(direct.facts) > len(direct.trip_events)
    money = [m.value for m in log[topics.money_state]]
    assert [v for v in money if '"type":"kpi_state"' in v] == [
        s.to_json() for s in direct.kpi_states
    ]
    assert [v for v in money if '"type":"money_summary"' in v] == [
        s.to_json() for s in direct.summaries
    ]
    assert len(money) == len(direct.kpi_states) + len(direct.summaries)
    assert [m.value for m in log[topics.money_ledger]] == [e.to_json() for e in direct.ledger]
    assert [m.value for m in log[topics.alerts]] == [a.to_json() for a in direct.alerts]
    assert log[topics.rejected] == []
    assert len(log[topics.money_ledger]) > 0

    keys = {m.key for m in log[topics.money_state]}
    assert keys == {
        "D1:2026-11:start_punctuality",
        "D1:2026-11:arrival_punctuality",
        "D1:2026-11:summary",
    }
    assert isinstance(from_json(log[topics.money_state][0].value), KpiState)


def test_a_replay_of_the_same_facts_changes_nothing(contract: Contract, scenario: Scenario) -> None:
    topics = load_settings(ENV).topics
    upstream = [gate_stage(scenario, topics), trips_stage(contract, scenario, topics)]
    facts = run_through_topics(upstream, raw_messages(scenario, topics.raw, 5.9, 6.6))[
        topics.trip_events
    ]
    engine = engine_stage(contract, scenario, topics)
    first = [out for fact in facts for out in engine.handle(fact)]
    again = [out for fact in facts for out in engine.handle(fact)]
    assert len(first) > 0
    assert again == []


def test_a_message_of_the_wrong_kind_is_skipped(contract: Contract, scenario: Scenario) -> None:
    topics = load_settings(ENV).topics
    engine = engine_stage(contract, scenario, topics)
    assert engine.handle(Message(topics.trip_events, "k", "not json")) == []
    assert engine.handle(Message(topics.trip_events, "k", '{"v":1,"type":"unknown"}')) == []
    assert engine.handle(Message(topics.trip_events, "k", '{"v":99,"type":"trip_event"}')) == []


def test_default_topics_start_with_the_prefix() -> None:
    settings = load_settings(ENV)
    assert settings.topics.raw == "team_cp_r1_telemetry_raw"
    assert settings.group == "team_cp_r1_gate"
    assert all(topic.startswith("team_") for topic in settings.topics.all())


def test_a_new_run_name_gives_a_fresh_set_of_topics() -> None:
    first = load_settings(ENV).topics.all()
    second = load_settings({**ENV, "CP_RUN": "r2"}).topics.all()
    assert set(first).isdisjoint(second)


@pytest.mark.parametrize(
    "env",
    [
        {"CP_PREFIX": "team"},
        {"CP_ROLE": "gate"},
        {"CP_ROLE": "boss", "CP_PREFIX": "team"},
        {**ENV, "CP_TOPIC_RAW": "other_telemetry_raw"},
        {**ENV, "CP_GROUP": "gate"},
        {**ENV, "CP_TOPIC_RAW": "teammate_telemetry_raw"},
        {**ENV, "CP_TOPIC_RAW": "team.telemetry.raw"},
        {**ENV, "CP_TOPIC_RAW": "team_x", "CP_TOPIC_CLEAN": "team_x"},
        {**ENV, "CP_TOPIC_ALERTS": "team_Alerts!"},
        {**ENV, "CP_RUN": "run 2"},
        {**ENV, "CP_SIM_SPEED": "fast"},
        {**ENV, "CP_SIM_SPEED": "9999"},
        {**ENV, "CP_SIM_START": "25:00"},
    ],
)
def test_a_wrong_setting_stops_the_start(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_settings(env)


def test_each_role_names_the_topics_it_cannot_work_without() -> None:
    topics = load_settings(ENV).topics
    assert required_topics("gate", topics) == (topics.raw, topics.clean, topics.rejected)
    assert required_topics("simulator", topics) == (topics.raw,)
    for role in ROLES:
        needed = required_topics(role, topics)
        assert needed and set(needed) <= set(topics.all())
        # The pipeline runs without the control topic; only demo faults need it.
        assert topics.control not in needed


def test_a_restart_of_every_block_counts_no_trip_twice(
    contract: Contract, scenario: Scenario
) -> None:
    """Rehearsal of an update on the platform: all five blocks stop and start again.

    The generator goes on at the simulated time that its clock would show,
    the gate and the trip matcher start empty, and the engine reads its
    counts back from its own output topic.
    """
    topics = load_settings(ENV).topics
    start = scenario.service_window_ms(0)[0]  # the first moment of the day's service
    speed = 10.0
    ran_for_s = 65 * 60 / speed  # the first run lasted 65 simulated minutes

    def facts_of(from_ms: int, to_ms: int, first_offset: int) -> list[Message]:
        upstream = [gate_stage(scenario, topics), trips_stage(contract, scenario, topics)]
        raw = [
            Message(topics.raw, imei, line)
            for _, imei, line in Simulator(scenario).packets(from_ms, to_ms)
        ]
        facts = run_through_topics(upstream, raw)[topics.trip_events]
        return [replace(fact, partition=0, offset=first_offset + n) for n, fact in enumerate(facts)]

    def start_results(facts: list[Message]) -> list[str]:
        events = [from_json(fact.value) for fact in facts]
        return [e.event_id for e in events if isinstance(e, TripEvent) and e.kind == "start_result"]

    stopped_at = sim_time_after(Simulator(scenario), start, speed, ran_for_s)
    assert stopped_at == start + 65 * 60_000
    before = facts_of(start, stopped_at, 0)
    engine = engine_stage(contract, scenario, topics)
    saved = [out for fact in before for out in engine.handle(fact)]
    money_states = [from_json(m.value) for m in saved if m.topic == topics.money_state]

    after = facts_of(stopped_at, stopped_at + HOUR_MS, len(before))
    restarted = engine_stage(contract, scenario, topics, restore_from=money_states)
    # The engine reads its input topic from the start: all of it is counted already.
    assert [out for fact in before for out in restarted.handle(fact)] == []
    written = [out for fact in after for out in restarted.handle(fact)]
    # Later the trip matcher starts again too. It reads its topic again and writes the
    # same facts a second time, at new places in the topic. They change nothing.
    last = len(before) + len(after)
    rewritten = [replace(fact, offset=last + n) for n, fact in enumerate(before + after)]
    assert [out for fact in rewritten for out in restarted.handle(fact)] == []

    judged = start_results(before) + start_results(after)
    assert len(judged) == len(set(judged)) and start_results(after)
    states = [from_json(m.value) for m in written if m.topic == topics.money_state]
    final = [s for s in states if isinstance(s, KpiState) and s.kpi_id == "start_punctuality"][-1]
    assert final.trips_due == scenario.month.opening_trips_due + len(judged)

    # Without the clock that goes on, the generator begins the day again,
    # and the same trips come a second time.
    again = facts_of(start, start + HOUR_MS, len(before))
    assert set(start_results(again)) & set(start_results(before))


def lines_at(scenario: Scenario, day: int, second: int) -> dict[str, str]:
    """One raw packet line for each device, in the 10 seconds from `second` of 06:00 of a day."""
    start = scenario.day_start_ms(day) + 6 * HOUR_MS + second * 1000
    return {imei: line for _ts, imei, line in Simulator(scenario).packets(start, start + 10_000)}


def test_one_device_with_a_clock_far_ahead_cannot_move_the_time_of_the_stream(
    scenario: Scenario,
) -> None:
    gate = Gate(scenario)
    now, future = lines_at(scenario, 0, 0), lines_at(scenario, 3, 0)
    devices = sorted(now)
    for imei in devices:
        assert isinstance(gate.process(now[imei]), Position)
    first = gate.process(future[devices[0]])
    assert isinstance(first, Rejected) and first.reason == "clock_ahead"
    # The fleet goes on, and that device too when its clock is right again.
    later = lines_at(scenario, 0, 10)
    assert all(isinstance(gate.process(later[imei]), Position) for imei in devices)
    # Its wrong time alone never becomes the time of the fleet, however often it comes.
    again = gate.process(lines_at(scenario, 3, 10)[devices[0]])
    assert isinstance(again, Rejected) and again.reason == "clock_ahead"


def test_three_devices_that_agree_on_a_new_time_move_the_stream(scenario: Scenario) -> None:
    """After a night without data the whole fleet reports the next day. That is no fault."""
    gate = Gate(scenario)
    now, next_day = lines_at(scenario, 0, 0), lines_at(scenario, 1, 0)
    devices = sorted(now)
    for imei in devices:
        gate.process(now[imei])
    kinds = [type(gate.process(next_day[imei])).__name__ for imei in devices[:5]]
    assert kinds == ["Rejected", "Rejected", "Position", "Position", "Position"]


def test_a_clean_packet_keeps_the_key_of_its_raw_packet(scenario: Scenario) -> None:
    topics = load_settings(ENV).topics
    stage = gate_stage(scenario, topics)
    imei, line = next(iter(lines_at(scenario, 0, 0).items()))
    (clean,) = stage.handle(Message(topics.raw, imei, line))
    assert (clean.topic, clean.key) == (topics.clean, imei)
