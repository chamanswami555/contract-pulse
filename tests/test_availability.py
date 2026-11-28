"""Data availability: bus-minutes counted from the stream, a step deduction in the engine."""

from __future__ import annotations

from dataclasses import replace

from contract_pulse.availability import DataWatch
from contract_pulse.contract import Contract
from contract_pulse.engine import Engine
from contract_pulse.events import DataWindow, LedgerEntry, MoneySummary, Position
from contract_pulse.pipeline import LocalPipeline
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import Simulator, silent_spell

HOUR_MS = 3_600_000
MINUTE_MS = 60_000
FEES = 3_300_000_000
T0 = 1_795_912_200_000  # a whole minute, and the start of a window of five minutes
FLEET = ("B1", "B2", "B3", "B4")


def packet(bus: str, at_s: int) -> Position:
    ts_ms = T0 + at_s * 1000
    return Position(
        event_id=f"{bus}:{ts_ms}", bus_id=bus, imei="000000000000001", ts_ms=ts_ms,
        lat=12.95, lon=77.6, speed_kmh=0.0, heading_deg=0.0,
        ignition=True, fix=True, live=True, seq=0,
    )  # fmt: skip


def watch_with(silent: dict[str, range], minutes: int = 12) -> DataWatch:
    """Every bus sends twice a minute for `minutes` minutes, but not in its silent seconds."""
    watch = DataWatch("D1", FLEET, window_s=300)
    for at_s in range(0, minutes * 60, 30):
        for bus in FLEET:
            if at_s not in silent.get(bus, range(0)):
                watch.on_position(packet(bus, at_s))
    return watch


def test_a_fleet_that_sends_all_the_time_is_fully_there() -> None:
    watch = watch_with({})
    first, second = watch.close(T0 + 10 * MINUTE_MS)
    # The first minute of the stream is not a full minute for sure, so it is not measured.
    assert (first.start_ms, first.expected, first.received) == (T0, 4 * 4, 16)
    assert (second.start_ms, second.expected, second.received) == (T0 + 5 * MINUTE_MS, 20, 20)
    assert first.silent_buses == second.silent_buses == []
    assert first.event_id == f"D1:data:{T0}"


def test_a_silent_bus_is_missing_for_its_silent_minutes_only() -> None:
    # B2 sends nothing from 6:00 to 8:00, B3 nothing in the whole second window.
    watch = watch_with({"B2": range(360, 480), "B3": range(300, 600)})
    _, second = watch.close(T0 + 10 * MINUTE_MS)
    assert (second.expected, second.received) == (20, 20 - 2 - 5)
    assert second.silent_buses == ["B3"]  # B2 was heard in the window, B3 not once


def test_a_window_is_closed_once_and_a_late_packet_is_not_counted() -> None:
    watch = watch_with({"B4": range(0, 300)})
    assert watch.close(T0 + 4 * MINUTE_MS) == []  # the first window has not ended
    (first,) = watch.close(T0 + 6 * MINUTE_MS)
    assert first.received == 12
    for at_s in (70, 130, 190):  # three minutes in a row, after their window was closed
        watch.on_position(packet("B4", at_s))
    (second,) = watch.close(T0 + 11 * MINUTE_MS)
    assert second.start_ms == T0 + 5 * MINUTE_MS
    assert watch.close(T0 + 11 * MINUTE_MS) == []


def test_minutes_with_no_bus_at_all_are_not_measured() -> None:
    watch = DataWatch("D1", FLEET, window_s=300)
    # Data in minutes 0 to 2, nothing at all in minutes 3 to 6, data again in minutes 7 to 9.
    for minute in (0, 1, 2, 7, 8, 9):
        for bus in FLEET:
            watch.on_position(packet(bus, minute * 60 + 5))
    windows = watch.close(T0 + 10 * MINUTE_MS)
    # Only minute 1 and minute 8 have data on both sides.
    assert [(w.start_ms, w.expected, w.received) for w in windows] == [
        (T0, 4, 4),
        (T0 + 5 * MINUTE_MS, 4, 4),
    ]


def test_a_bus_that_is_not_of_the_fleet_is_not_counted() -> None:
    watch = watch_with({})
    for at_s in range(0, 600, 30):
        watch.on_position(packet("STRANGER", at_s))
    first, _ = watch.close(T0 + 10 * MINUTE_MS)
    assert first.received == 16


def window(number: int, start_ms: int, expected: int, received: int) -> DataWindow:
    return DataWindow(
        event_id=f"D1:data:{start_ms + number * 300_000}",
        depot_id="D1",
        start_ms=start_ms + number * 300_000,
        end_ms=start_ms + (number + 1) * 300_000,
        expected=expected,
        received=received,
        silent_buses=["EB-007"] if received < expected else [],
    )


def data_row(summary: MoneySummary) -> dict:  # type: ignore[type-arg]
    return next(item for item in summary.items if item["id"] == "data_availability")


def test_the_contract_file_carries_the_data_rule(contract: Contract) -> None:
    rule = contract.data_availability
    assert rule is not None
    assert (float(rule.guaranteed_pct), float(rule.deduction_pct_of_fees)) == (98.0, 1.0)
    assert rule.window_s == 300


def test_above_the_level_there_is_no_deduction_and_the_note_gives_the_room(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    (summary,) = engine.on_data_window(window(0, start, 500, 495))
    assert isinstance(summary, MoneySummary)
    opening = scenario.month
    expected = opening.opening_data_expected + 500
    received = opening.opening_data_received + 495
    assert (summary.counters["data_expected"], summary.counters["data_received"]) == (
        expected,
        received,
    )
    row = data_row(summary)
    assert (row["value"], row["money_paise"], row["capped"]) == ("98.20%", 0, False)
    spare_minutes = received * 100 // 98 - expected
    assert f"{spare_minutes // 60:,} bus-hours of silence are left" in row["note"]
    assert row["note"].endswith("Silent in the last window: EB-007.")


def test_below_the_level_one_percent_of_the_fees_is_deducted_with_no_cap(
    contract: Contract, scenario: Scenario
) -> None:
    thin = replace(
        scenario,
        month=replace(scenario.month, opening_data_expected=10_000, opening_data_received=9_800),
    )
    engine = Engine(contract, thin)
    start = scenario.day_start_ms() + 6 * HOUR_MS
    before = engine.on_data_window(window(0, start, 500, 500))[-1]
    assert isinstance(before, MoneySummary) and data_row(before)["money_paise"] == 0

    entry, summary = engine.on_data_window(window(1, start, 500, 400))  # 100 bus-minutes lost
    assert isinstance(entry, LedgerEntry) and isinstance(summary, MoneySummary)
    assert (entry.kpi_id, entry.delta_paise, entry.clause) == (
        "data_availability",
        FEES // 100,
        "Schedule S, part 3",
    )
    assert "below the level" in entry.explain
    assert data_row(summary)["money_paise"] == FEES // 100
    assert summary.total_paise == before.total_paise + FEES // 100
    assert "bring it back" in data_row(summary)["note"]

    # Far below: the deduction is a step, not a slope. It stays 1%.
    (worse,) = engine.on_data_window(window(2, start, 5_000, 0))
    assert isinstance(worse, MoneySummary) and data_row(worse)["money_paise"] == FEES // 100

    # Enough full data brings the month back, and the ledger takes the money off again.
    back, recovered = engine.on_data_window(window(3, start, 400_000, 400_000))
    assert isinstance(back, LedgerEntry) and back.delta_paise == -FEES // 100
    assert isinstance(recovered, MoneySummary) and data_row(recovered)["money_paise"] == 0


def test_exactly_at_the_level_nothing_is_deducted(contract: Contract, scenario: Scenario) -> None:
    exact = replace(
        scenario,
        month=replace(scenario.month, opening_data_expected=10_000, opening_data_received=9_800),
    )
    start = scenario.day_start_ms() + 6 * HOUR_MS
    (summary,) = Engine(contract, exact).on_data_window(window(0, start, 100, 98))
    assert isinstance(summary, MoneySummary)
    assert (data_row(summary)["value"], data_row(summary)["money_paise"]) == ("98.00%", 0)
    assert "0 bus-hours of silence are left" in data_row(summary)["note"]


def test_the_same_window_twice_is_counted_once(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    fact = window(0, scenario.day_start_ms() + 6 * HOUR_MS, 500, 480)
    assert engine.on_data_window(fact) != []
    assert engine.on_data_window(fact) == []


def test_data_counts_continue_after_a_restart(contract: Contract, scenario: Scenario) -> None:
    start = scenario.day_start_ms() + 6 * HOUR_MS

    def run(engine: Engine, numbers: range) -> list[MoneySummary]:
        out: list[MoneySummary] = []
        for number in numbers:
            written = engine.on_fact(window(number, start, 500, 490), source=(0, number))
            out.extend(e for e in written if isinstance(e, MoneySummary))
        return out

    whole_run = run(Engine(contract, scenario), range(20))
    restarted = Engine(contract, scenario)
    restarted.restore(whole_run[:8])
    again = run(restarted, range(20))  # the whole input again, as after a restart
    assert len(again) == 12
    assert again[-1].counters == whole_run[-1].counters


def test_data_counts_of_a_new_month_start_from_zero(contract: Contract, scenario: Scenario) -> None:
    december = scenario.day_start_ms(3) + 6 * HOUR_MS
    (summary,) = Engine(contract, scenario).on_data_window(window(0, december, 500, 499))
    assert isinstance(summary, MoneySummary)
    assert (summary.month, summary.counters["data_expected"]) == ("2026-12", 500)
    assert data_row(summary)["value"] == "99.80%"


def test_the_generator_keeps_a_device_silent_for_its_spell(scenario: Scenario) -> None:
    simulator = Simulator(scenario)
    simulator.ensure_day(1)
    opens_ms, closes_ms = scenario.service_window_ms(1)
    spells = {
        bus.bus_id: spell
        for bus in scenario.buses
        if (spell := silent_spell(bus.bus_id, 1, scenario.daily_silent_share, opens_ms, closes_ms))
    }
    assert 0 < len(spells) < len(scenario.buses)  # some devices, not all
    bus_id, (from_ms, to_ms) = sorted(spells.items())[0]
    assert opens_ms <= from_ms and to_ms <= closes_ms
    assert 8 * MINUTE_MS <= to_ms - from_ms <= 30 * MINUTE_MS
    imei = next(bus.imei for bus in scenario.buses if bus.bus_id == bus_id)
    sent = [
        ts_ms
        for ts_ms, device, _line in simulator.packets(from_ms - MINUTE_MS, to_ms + MINUTE_MS)
        if device == imei
    ]
    assert sent and all(not from_ms <= ts_ms < to_ms for ts_ms in sent)
    assert len(sent) == 2 * 60 // scenario.packet_interval_s  # one minute on each side
    # The first day has no spell: its story is the blocked gate.
    assert not any(day == 0 for _bus, day in simulator._silent)


def test_the_pipeline_counts_what_the_generator_kept_silent(
    contract: Contract, scenario: Scenario
) -> None:
    pipeline = LocalPipeline(contract, scenario)
    day1 = scenario.day_start_ms(1)
    from_ms, to_ms = day1 + int(5.9 * HOUR_MS), day1 + int(7.5 * HOUR_MS)
    result = pipeline.run(from_ms, to_ms)
    assert result.data_windows
    last_end = result.data_windows[-1].end_ms
    first_start = result.data_windows[0].start_ms
    # Minutes that the generator kept silent, inside the measured span, by bus.
    lost = 0
    for (_bus, day), (spell_from, spell_to) in pipeline.simulator._silent.items():
        if day != 1:
            continue
        for minute in range(first_start // MINUTE_MS, last_end // MINUTE_MS):
            if spell_from <= minute * MINUTE_MS and (minute + 1) * MINUTE_MS <= spell_to:
                lost += 1
    expected = sum(w.expected for w in result.data_windows)
    received = sum(w.received for w in result.data_windows)
    assert lost > 0
    # A minute that a spell covers in full is lost. A minute that it only touches is not.
    assert expected - received == lost
    assert result.summaries[-1].counters["data_expected"] == (
        scenario.month.opening_data_expected + expected
    )
