from __future__ import annotations

from dataclasses import replace
from fractions import Fraction

from contract_pulse.contract import Contract
from contract_pulse.engine import (
    Engine,
    late_trips_to_next_percent,
    punctuality_money,
    trips_to_recover,
)
from contract_pulse.events import Alert, KpiState, LedgerEntry, TripEvent
from contract_pulse.scenario import Scenario

# 100 buses x Rs 55.00 x 6,000 km = Rs 3.3 crore = 3,300,000,000 paise.
FEES = 3_300_000_000


def money(contract: Contract, due: int, on_time: int, *, mode: str = "pro_rata"):  # type: ignore[no-untyped-def]
    rule = replace(contract.start_punctuality, step_mode=mode)
    return punctuality_money(rule, contract, FEES, due, on_time)


def test_monthly_fees_of_the_demo_depot(contract: Contract, scenario: Scenario) -> None:
    assert Engine(contract, scenario).monthly_fees_paise == FEES


def test_at_the_guaranteed_level_there_is_no_money(contract: Contract) -> None:
    result = money(contract, 1000, 900)
    assert (result.damages_paise, result.incentive_paise, result.capped) == (0, 0, False)


def test_one_percent_below_costs_one_percent_of_fees(contract: Contract) -> None:
    result = money(contract, 1000, 890)
    assert result.shortfall_pct == Fraction(1)
    assert result.damages_paise == 33_000_000  # Rs 3.3 lakh


def test_half_a_percent_pro_rata_and_full_percent(contract: Contract) -> None:
    assert money(contract, 1000, 895).damages_paise == 16_500_000
    assert money(contract, 1000, 895, mode="full_percent").damages_paise == 0
    assert money(contract, 1000, 885, mode="full_percent").damages_paise == 33_000_000


def test_damages_stop_at_the_cap(contract: Contract) -> None:
    result = money(contract, 1000, 700)  # 20% below; the cap is 10% of fees
    assert result.damages_paise == 330_000_000
    assert result.capped is True


def test_incentive_above_the_guaranteed_level(contract: Contract) -> None:
    result = money(contract, 1000, 950)  # 5% above, 0.05% of fees for each 1%
    assert result.incentive_paise == 8_250_000
    assert result.damages_paise == 0


def test_no_trip_due_means_no_money(contract: Contract) -> None:
    assert money(contract, 0, 0).damages_paise == 0


def test_damages_never_pass_the_cap_and_never_fall_when_more_trips_are_late(
    contract: Contract,
) -> None:
    cap = FEES // 10
    for due in (1, 7, 100, 999, 44_280):
        previous = -1
        for on_time in range(due, -1, -max(1, due // 50)):
            damages = money(contract, due, on_time).damages_paise
            assert 0 <= damages <= cap
            assert damages >= previous
            previous = damages


def test_trips_to_recover(contract: Contract) -> None:
    rule = contract.start_punctuality
    assert trips_to_recover(rule, 1000, 900) == 0
    need = trips_to_recover(rule, 1000, 890)
    assert need == 100
    assert Fraction(890 + need, 1000 + need) >= Fraction(9, 10)
    assert Fraction(890 + need - 1, 1000 + need - 1) < Fraction(9, 10)


def test_late_trips_to_next_percent(contract: Contract) -> None:
    rule = contract.start_punctuality
    need = late_trips_to_next_percent(rule, 1000, 895)  # 89.5% now, next whole percent is 89%
    assert need == 6
    assert Fraction(100 * 895, 1000 + need) <= 89
    assert Fraction(100 * 895, 1000 + need - 1) > 89


def result_event(number: int, *, on_time: bool) -> TripEvent:
    start = 1_795_912_200_000 + number * 60_000
    return TripEvent(
        event_id=f"T{number}:start_result",
        kind="start_result",
        trip_id=f"T{number}",
        bus_id="EB-001",
        route_id="R1",
        depot_id="D1",
        scheduled_start_ms=start,
        deadline_ms=start + 300_000,
        ts_ms=start + 300_000,
        on_time=on_time,
        delay_s=None,
        evidence="window_closed",
    )


def test_a_late_trip_moves_the_money_and_names_its_cause(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    opening = scenario.month
    # Use up the opening margin, so the next late trip must cost money.
    number = 0
    while True:
        out = engine.on_trip_event(result_event(number, on_time=False))
        state = next(e for e in out if isinstance(e, KpiState))
        number += 1
        if state.damages_paise > 0:
            break
    assert state.trips_due == opening.opening_trips_due + number
    assert state.trips_on_time == opening.opening_trips_on_time
    expected = punctuality_money(
        contract.start_punctuality, contract, FEES, state.trips_due, state.trips_on_time
    )
    assert state.damages_paise == expected.damages_paise

    entry = next(e for e in out if isinstance(e, LedgerEntry))
    assert entry.delta_paise == state.damages_paise
    assert entry.cause_event_id == f"T{number - 1}:start_result"
    assert entry.clause == "20.4"
    alert = next(e for e in out if isinstance(e, Alert))
    assert alert.severity == "loss"
    assert alert.money_at_risk_paise == entry.delta_paise


def test_the_same_fact_twice_counts_once(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    first = engine.on_trip_event(result_event(1, on_time=True))
    again = engine.on_trip_event(result_event(1, on_time=True))
    assert len(first) >= 1
    assert again == []


def test_ledger_entries_add_up_to_the_damages(contract: Contract, scenario: Scenario) -> None:
    engine = Engine(contract, scenario)
    total = 0
    last_damages = 0
    for number in range(400):
        for out in engine.on_trip_event(result_event(number, on_time=number % 3 == 0)):
            if isinstance(out, LedgerEntry):
                total += out.delta_paise
            if isinstance(out, KpiState):
                last_damages = out.damages_paise
    assert last_damages > 0
    assert total == last_damages
