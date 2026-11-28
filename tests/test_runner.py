"""The run loops, with a simple source and sink in place of the broker."""

from __future__ import annotations

from pathlib import Path

import pytest

from contract_pulse.config import ConfigError, load_env_file, load_kafka_settings
from contract_pulse.kafka_io import drain
from contract_pulse.runner import run_simulator, run_stage
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator
from contract_pulse.stages import Message, Stage


class ListSource:
    def __init__(self, batches: list[list[Message]], journal: list[str]) -> None:
        self._batches = list(batches)
        self._journal = journal
        self.closed = False

    def poll(self, max_messages: int, timeout_s: float) -> list[Message]:
        return self._batches.pop(0) if self._batches else []

    def commit(self) -> None:
        self._journal.append("commit")

    def close(self) -> None:
        self.closed = True

    def empty(self) -> bool:
        return not self._batches


class ListSink:
    def __init__(self, journal: list[str]) -> None:
        self._journal = journal
        self.sent: list[Message] = []

    def send(self, message: Message) -> None:
        self.sent.append(message)

    def flush(self) -> None:
        self._journal.append("flush")


def quiet(*_args: object, **_fields: object) -> None:
    return None


def doubling_stage() -> Stage:
    def handle(message: Message) -> list[Message]:
        if message.value == "boom":
            raise RuntimeError("bad message")
        return [Message("out", message.key, message.value * 2)]

    return Stage("double", "in", handle)


def test_outputs_are_flushed_before_the_input_position_is_saved() -> None:
    journal: list[str] = []
    source = ListSource([[Message("in", "k", "a"), Message("in", "k", "b")]], journal)
    sink = ListSink(journal)
    stats = run_stage(doubling_stage(), source, sink, source.empty, log=quiet)
    assert [m.value for m in sink.sent] == ["aa", "bb"]
    assert journal[:2] == ["flush", "commit"]
    assert (stats.consumed, stats.produced, stats.failed) == (2, 2, 0)
    assert source.closed is True


def test_one_bad_message_is_counted_and_the_stream_goes_on() -> None:
    journal: list[str] = []
    batch = [Message("in", "k", "a"), Message("in", "k", "boom"), Message("in", "k", "c")]
    source = ListSource([batch], journal)
    sink = ListSink(journal)
    stats = run_stage(doubling_stage(), source, sink, source.empty, log=quiet)
    assert [m.value for m in sink.sent] == ["aa", "cc"]
    assert (stats.consumed, stats.produced, stats.failed) == (3, 2, 1)


def test_an_empty_poll_saves_no_position() -> None:
    journal: list[str] = []
    source = ListSource([[]], journal)
    run_stage(doubling_stage(), source, ListSink(journal), source.empty, log=quiet)
    assert "commit" not in journal


def test_the_simulator_loop_follows_the_simulated_clock(scenario: Scenario) -> None:
    """Three ticks of 1 real second at speed 30 give 90 simulated seconds of packets."""
    journal: list[str] = []
    sink = ListSink(journal)
    real = {"now": 0.0}
    ticks = {"left": 4}

    def sleep(_seconds: float) -> None:
        real["now"] += 1.0
        ticks["left"] -= 1

    start_ms = scenario.day_start_ms() + 6 * 3_600_000
    written = run_simulator(
        Simulator(scenario),
        sink,
        "raw",
        lambda: ticks["left"] <= 0,
        start_ms=start_ms,
        speed=30.0,
        log=quiet,
        now=lambda: real["now"],
        sleep=sleep,
    )
    expected = list(Simulator(scenario).packets(start_ms, start_ms + 90_000))
    assert written == len(expected) == len(scenario.buses) * 9
    assert [m.value for m in sink.sent] == [line for _, _, line in expected]
    assert journal[-1] == "flush"


def test_an_env_file_is_read_as_plain_text(tmp_path: Path) -> None:
    file = tmp_path / "settings.env"
    file.write_text(
        "# a comment\n\nKAFKA_SASL_USERNAME=team\nKAFKA_SASL_PASSWORD=a=b $HOME `id` 'x'\n",
        encoding="utf-8",
    )
    assert load_env_file(file) == {
        "KAFKA_SASL_USERNAME": "team",
        "KAFKA_SASL_PASSWORD": "a=b $HOME `id` 'x'",
    }


@pytest.mark.parametrize("line", ["no equals sign", "lower=case", "=value", "export A=b"])
def test_an_env_file_with_a_wrong_line_is_refused(tmp_path: Path, line: str) -> None:
    file = tmp_path / "settings.env"
    file.write_text(f"GOOD=1\n{line}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 2"):
        load_env_file(file)


KAFKA_ENV = {
    "KAFKA_BOOTSTRAP_SERVERS": "broker.example:9093",
    "KAFKA_SASL_USERNAME": "team",
    "KAFKA_SASL_PASSWORD": "not-a-real-password",
}


def test_kafka_settings_for_the_client_and_a_hidden_password() -> None:
    kafka = load_kafka_settings(KAFKA_ENV)
    assert kafka.client_config() == {
        "bootstrap.servers": "broker.example:9093",
        "security.protocol": "SASL_PLAINTEXT",
        "sasl.mechanism": "SCRAM-SHA-512",
        "sasl.username": "team",
        "sasl.password": "not-a-real-password",
    }
    assert "not-a-real-password" not in repr(kafka)


@pytest.mark.parametrize(
    "change",
    [
        {"KAFKA_BOOTSTRAP_SERVERS": ""},
        {"KAFKA_SASL_USERNAME": ""},
        {"KAFKA_SASL_PASSWORD": ""},
        {"KAFKA_SASL_PASSWORD": "changeme"},
        {"KAFKA_SASL_PASSWORD": "<password>"},
        {"KAFKA_SECURITY_PROTOCOL": "TELNET"},
        {"KAFKA_SASL_MECHANISM": "GUESS"},
    ],
)
def test_a_missing_or_placeholder_kafka_setting_stops_the_start(change: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_kafka_settings({**KAFKA_ENV, **change})


def test_a_simulator_that_starts_again_goes_on_at_the_right_simulated_time(
    scenario: Scenario,
) -> None:
    """The run began 100 real seconds ago. At speed 30 that is 50 simulated minutes."""
    journal: list[str] = []
    sink = ListSink(journal)
    real = {"now": 500.0}
    ticks = {"left": 2}
    logged: list[dict[str, object]] = []

    def sleep(_seconds: float) -> None:
        real["now"] += 1.0
        ticks["left"] -= 1

    start_ms = scenario.day_start_ms() + 6 * 3_600_000
    run_simulator(
        Simulator(scenario),
        sink,
        "raw",
        lambda: ticks["left"] <= 0,
        start_ms=start_ms,
        speed=30.0,
        log=lambda event, **fields: logged.append({"event": event, **fields}),
        now=lambda: real["now"],
        sleep=sleep,
        epoch_s=1_795_824_000.0,
        wall=lambda: 1_795_824_100.0,
    )
    resumed_ms = start_ms + 100 * 30 * 1000
    expected = list(Simulator(scenario).packets(resumed_ms, resumed_ms + 30_000))
    assert expected and [m.value for m in sink.sent] == [line for _, _, line in expected]
    started = logged[0]
    assert started["event"] == "simulator_started"
    assert started["epoch"] == "2026-11-28T00:00:00Z"  # the epoch it was given, to keep
    assert started["sim_time_ms"] == resumed_ms


def test_a_first_start_logs_the_epoch_to_keep(scenario: Scenario) -> None:
    logged: list[dict[str, object]] = []
    run_simulator(
        Simulator(scenario),
        ListSink([]),
        "raw",
        lambda: True,
        start_ms=scenario.day_start_ms() + 6 * 3_600_000,
        speed=10.0,
        log=lambda event, **fields: logged.append({"event": event, **fields}),
        wall=lambda: 1_795_824_100.0,
    )
    assert logged[0]["epoch"] == "2026-11-28T00:01:40Z"
    assert logged[0]["sim_time_ms"] == scenario.day_start_ms() + 6 * 3_600_000


def test_reading_to_the_end_does_not_stop_at_an_empty_poll() -> None:
    """Two partitions with data and one empty. The broker answers slowly at first."""
    a, b, c, d, e = (
        Message("t", "k", "a", partition=0, offset=7),
        Message("t", "k", "b", partition=1, offset=40),
        Message("t", "k", "c", partition=0, offset=8),
        Message("t", "k", "d", partition=1, offset=41),
        Message("t", "k", "new, after the end", partition=1, offset=42),
    )
    batches: list[list[Message | int]] = [[], [], [a, b, 2], [], [c, 1], [e, 0], [d]]
    read = drain(lambda: batches.pop(0), {0, 1, 2})
    assert [m.value for m in read] == ["a", "b", "c"]
    assert batches == [[d]]  # it stopped when the last partition reached its end


def test_reading_to_the_end_gives_up_with_an_error_not_with_a_part() -> None:
    real = {"now": 0.0}

    def poll() -> list[Message | int]:
        real["now"] += 50.0
        return []

    with pytest.raises(RuntimeError, match="end of the topic"):
        drain(poll, {0}, timeout_s=120.0, clock=lambda: real["now"])
    assert drain(poll, set()) == []
