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


def opening_damages(contract: Contract, scenario: Scenario) -> int:
    opening = scenario.month
    return punctuality_money(
        contract.start_punctuality,
        contract,
        FEES,
        opening.opening_trips_due,
        opening.opening_trips_on_time,
    ).damages_paise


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
    before = opening_damages(contract, scenario)
    assert before > 0  # the demo month starts below the guaranteed level

    out = engine.on_trip_event(result_event(0, on_time=False))
    state = next(e for e in out if isinstance(e, KpiState))
    assert state.trips_due == opening.opening_trips_due + 1
    assert state.trips_on_time == opening.opening_trips_on_time
    expected = punctuality_money(
        contract.start_punctuality, contract, FEES, state.trips_due, state.trips_on_time
    )
    assert state.damages_paise == expected.damages_paise > before

    entry = next(e for e in out if isinstance(e, LedgerEntry))
    assert entry.delta_paise == state.damages_paise - before
    assert entry.cause_event_id == "T0:start_result"
    assert entry.clause == "20.4"
    alert = next(e for e in out if isinstance(e, Alert))
    assert alert.severity == "loss"
    # The alert carries the price of the late start: late against in time. That is more
    # than the change of the figure, because a start in time would have taken it down.
    in_time = punctuality_money(
        contract.start_punctuality, contract, FEES,
        opening.opening_trips_due + 1, opening.opening_trips_on_time + 1,
    ).damages_paise  # fmt: skip
    assert alert.money_at_risk_paise == state.damages_paise - in_time > entry.delta_paise


def test_the_best_end_of_the_month_that_is_still_possible(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    opening = scenario.month
    out = engine.on_trip_event(result_event(0, on_time=False))
    state = next(e for e in out if isinstance(e, KpiState))
    left = opening.scheduled_trips - opening.opening_trips_due - 1
    assert state.trips_left == left
    best = punctuality_money(
        contract.start_punctuality,
        contract,
        FEES,
        opening.scheduled_trips,
        opening.opening_trips_on_time + left,
    )
    assert state.best_possible_damages_paise == best.damages_paise
    assert state.best_possible_damages_paise < state.damages_paise
    # In the demo month the guaranteed level is out of reach, and the alert says so.
    assert state.trips_to_recover > state.trips_left
    alert = next(e for e in out if isinstance(e, Alert))
    assert "cannot reach the guaranteed level" in alert.action


def at_risk_event(number: int) -> TripEvent:
    result = result_event(number, on_time=True)
    return TripEvent(
        **{
            **{name: getattr(result, name) for name in result.__slots__},
            "event_id": f"T{number}:start_at_risk",
            "kind": "start_at_risk",
            "on_time": None,
            "ts_ms": result.scheduled_start_ms + 120_000,
            "evidence": "not_departed",
        }
    )


def test_a_warned_trip_that_starts_in_time_is_reported_as_saved(
    contract: Contract, scenario: Scenario
) -> None:
    engine = Engine(contract, scenario)
    (warning,) = engine.on_trip_event(at_risk_event(1))
    assert isinstance(warning, Alert)
    assert warning.severity == "warning"
    assert warning.money_at_risk_paise > 0

    out = engine.on_trip_event(result_event(1, on_time=True))
    saved = [e for e in out if isinstance(e, Alert)]
    assert [a.severity for a in saved] == ["saved"]
    assert saved[0].money_at_risk_paise == warning.money_at_risk_paise

    # A trip that was never warned gives no "saved" message.
    quiet = engine.on_trip_event(result_event(2, on_time=True))
    assert [e for e in quiet if isinstance(e, Alert)] == []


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
    assert total == last_damages - opening_damages(contract, scenario)


def test_a_warning_for_a_trip_that_is_settled_is_not_sent(
    contract: Contract, scenario: Scenario
) -> None:
    """A trip matcher that reads its topic again can write a warning it did not write before."""
    start = scenario.day_start_ms() + 6 * 3_600_000

    def fact(trip: str, kind: str, on_time: bool | None) -> TripEvent:
        return TripEvent(
            event_id=f"{trip}:{kind}", kind=kind, trip_id=trip, bus_id="EB-001", route_id="R1",
            depot_id="D1", scheduled_start_ms=start, deadline_ms=start + 300_000,
            ts_ms=start + 124_000, on_time=on_time, delay_s=None, evidence="x",
        )  # fmt: skip

    engine = Engine(contract, scenario)
    assert engine.on_trip_event(fact("T1", "start_result", True)) != []
    assert engine.on_trip_event(fact("T1", "start_at_risk", None)) == []
    assert engine.on_trip_event(fact("T2", "start_unknown", None)) != []
    assert engine.on_trip_event(fact("T2", "start_at_risk", None)) == []
    # A trip with no result yet still gets its warning.
    (alert,) = engine.on_trip_event(fact("T3", "start_at_risk", None))
    assert isinstance(alert, Alert) and alert.severity == "warning"
