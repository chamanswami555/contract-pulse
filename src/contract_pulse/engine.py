"""Stage 3, the contract engine: trip facts in, money out.

For each fact it updates the indicator of the month and answers:
- what would the damages be if the month closed now?
- what does the next late trip cost?
- how many on-time trips bring the depot back above the guaranteed level?

Every rupee comes from a rule in the contract file and from named events.
The engine never shows a figure that no rule produced.

All arithmetic is exact: percentages are fractions, money is integer paise.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from contract_pulse.contract import Contract, PunctualityRule
from contract_pulse.events import Alert, Event, KpiState, LedgerEntry, TripEvent
from contract_pulse.scenario import Scenario, build_plan
from contract_pulse.trips import AT_RISK, RESULT


def _fraction(value: Decimal) -> Fraction:
    return Fraction(value)


def _paise(value: Fraction) -> int:
    """Round an exact, non-negative amount to whole paise, half up."""
    whole, rest = divmod(value.numerator, value.denominator)
    return whole + (1 if 2 * rest >= value.denominator else 0)


def _pct_text(value: Fraction) -> str:
    """A percentage with 2 decimal places, as text (no float in a message)."""
    number = Decimal(value.numerator) / Decimal(value.denominator)
    return str(number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def rupees(paise: int) -> str:
    """Integer paise as text, for example 'Rs 1,234.56'."""
    sign = "-" if paise < 0 else ""
    whole, part = divmod(abs(paise), 100)
    return f"{sign}Rs {whole:,}.{part:02d}"


@dataclass(frozen=True, slots=True)
class Money:
    """The result of the punctuality rule for one pair of counts."""

    value_pct: Fraction
    shortfall_pct: Fraction
    damages_paise: int
    incentive_paise: int
    capped: bool


def punctuality_money(
    rule: PunctualityRule,
    contract: Contract,
    monthly_fees_paise: int,
    trips_due: int,
    trips_on_time: int,
) -> Money:
    """Damages or incentive if the month closed with these counts.

    With no trip due there is no percentage yet, so there is no money either.
    """
    if trips_due <= 0:
        return Money(Fraction(0), Fraction(0), 0, 0, False)
    guaranteed = _fraction(rule.guaranteed_pct)
    value = Fraction(100 * trips_on_time, trips_due)
    shortfall = max(Fraction(0), guaranteed - value)
    surplus = max(Fraction(0), value - guaranteed)
    if rule.step_mode == "full_percent":
        shortfall_charged = Fraction(shortfall.numerator // shortfall.denominator)
        surplus_paid = Fraction(surplus.numerator // surplus.denominator)
    else:
        shortfall_charged, surplus_paid = shortfall, surplus

    fees = Fraction(monthly_fees_paise)
    damages = fees * shortfall_charged * _fraction(rule.damages_pct_of_fees_per_pct) / 100
    incentive = fees * surplus_paid * _fraction(rule.incentive_pct_of_fees_per_pct) / 100
    damages_cap = fees * _fraction(contract.kpi_damages_cap_pct) / 100
    incentive_cap = fees * _fraction(contract.incentives_cap_pct) / 100
    capped = damages > damages_cap or incentive > incentive_cap
    return Money(
        value_pct=value,
        shortfall_pct=shortfall,
        damages_paise=_paise(min(damages, damages_cap)),
        incentive_paise=_paise(min(incentive, incentive_cap)),
        capped=capped,
    )


def trips_to_recover(rule: PunctualityRule, trips_due: int, trips_on_time: int) -> int:
    """How many more trips, all on time, bring the value back to the guaranteed level."""
    guaranteed = _fraction(rule.guaranteed_pct)
    need = (guaranteed * trips_due - 100 * trips_on_time) / (100 - guaranteed)
    if need <= 0:
        return 0
    return -(-need.numerator // need.denominator)  # ceiling


def late_trips_to_next_percent(rule: PunctualityRule, trips_due: int, trips_on_time: int) -> int:
    """How many more late trips move the shortfall to the next whole percent."""
    if trips_due <= 0:
        return 0
    guaranteed = _fraction(rule.guaranteed_pct)
    value = Fraction(100 * trips_on_time, trips_due)
    shortfall = max(Fraction(0), guaranteed - value)
    target = guaranteed - (shortfall.numerator // shortfall.denominator + 1)
    if target <= 0:
        return 0
    if trips_on_time == 0:
        return 0
    # Smallest n with 100 * on_time / (due + n) <= target.
    need = Fraction(100 * trips_on_time) / target - trips_due
    return max(0, -(-need.numerator // need.denominator))


@dataclass(slots=True)
class _Counts:
    due: int
    on_time: int
    damages_paise: int


class Engine:
    def __init__(self, contract: Contract, scenario: Scenario) -> None:
        self._contract = contract
        self._scenario = scenario
        self._rule = contract.start_punctuality
        self._fees_paise = contract.fees.monthly_fees_paise(len(scenario.buses))
        self._counts: dict[tuple[str, str], _Counts] = {}
        self._seen: set[str] = set()
        self._warned: dict[str, int] = {}  # trip id -> money at risk when the warning went out
        self._first_month = scenario.month_key(scenario.day_start_ms())
        self._trips_per_day = len(build_plan(scenario))
        self._offsets: dict[int, int] = {}  # input partition -> last offset counted
        self._restored: dict[int, int] = {}  # the same, as read back after a restart

    @property
    def monthly_fees_paise(self) -> int:
        return self._fees_paise

    def _counts_for(self, depot_id: str, month: str) -> _Counts:
        key = (depot_id, month)
        if key not in self._counts:
            # Only the first month has a history from before the stream began.
            opening = self._scenario.month
            due, on_time = (
                (opening.opening_trips_due, opening.opening_trips_on_time)
                if month == self._first_month
                else (0, 0)
            )
            money = punctuality_money(self._rule, self._contract, self._fees_paise, due, on_time)
            self._counts[key] = _Counts(due, on_time, money.damages_paise)
        return self._counts[key]

    def _scheduled_trips(self, month: str) -> int:
        """How many trips the plan has in a contract month."""
        if month == self._first_month:
            return self._scenario.month.scheduled_trips
        year, number = (int(part) for part in month.split("-"))
        return self._trips_per_day * calendar.monthrange(year, number)[1]

    def restore(self, states: list[KpiState]) -> None:
        """Continue from money states that were read back from the output topic.

        The broker keeps messages for a short time only, so after a restart
        the input cannot be read from the first trip of the month. The
        newest state of each month gives the counts back. Each state also
        says how far the input had been read; a trip fact at or before that
        point is already inside the counts and is skipped.
        """
        for state in states:
            if state.kpi_id != self._rule.kpi_id:
                continue
            key = (state.depot_id, state.month)
            known = self._counts.get(key)
            if known is None or state.trips_due > known.due:
                self._counts[key] = _Counts(
                    state.trips_due, state.trips_on_time, state.damages_paise
                )
            for partition, offset in state.source_offsets.items():
                number = int(partition)
                self._restored[number] = max(self._restored.get(number, -1), offset)
        self._offsets.update(self._restored)

    def on_trip_event(self, event: TripEvent, source: tuple[int, int] | None = None) -> list[Event]:
        """Take one trip fact. A fact seen before changes nothing (safe on replay).

        `source` is (partition, offset) of the fact in the input topic, when known.
        """
        if source is not None:
            partition, offset = source
            if offset <= self._restored.get(partition, -1):
                return []  # counted before the restart
            self._offsets[partition] = max(self._offsets.get(partition, -1), offset)
        if event.event_id in self._seen:
            return []
        self._seen.add(event.event_id)
        if event.kind == AT_RISK:
            return [self._at_risk_alert(event)]
        if event.kind == RESULT and event.on_time is not None:
            return self._on_result(event, event.on_time)
        return []

    def _late_cost_paise(self, counts: _Counts) -> int:
        """What the next trip costs if it starts late and not on time."""
        late = punctuality_money(
            self._rule, self._contract, self._fees_paise, counts.due + 1, counts.on_time
        )
        on_time = punctuality_money(
            self._rule, self._contract, self._fees_paise, counts.due + 1, counts.on_time + 1
        )
        return (late.damages_paise - late.incentive_paise) - (
            on_time.damages_paise - on_time.incentive_paise
        )

    def _at_risk_alert(self, event: TripEvent) -> Alert:
        month = self._scenario.month_key(event.scheduled_start_ms)
        counts = self._counts_for(event.depot_id, month)
        left_s = max(0, (event.deadline_ms - event.ts_ms) // 1000)
        at_risk = self._late_cost_paise(counts)
        self._warned[event.trip_id] = at_risk
        return Alert(
            event_id=f"{event.event_id}:alert",
            severity="warning",
            depot_id=event.depot_id,
            ts_ms=event.ts_ms,
            title=f"Bus {event.bus_id} has not left for its trip on route {event.route_id}",
            money_at_risk_paise=at_risk,
            deadline_ms=event.deadline_ms,
            action=(
                f"Get the bus out within {left_s} seconds, or send the standby bus. "
                "After the deadline this trip counts as a late start."
            ),
            trip_id=event.trip_id,
            bus_id=event.bus_id,
            route_id=event.route_id,
            clause=self._rule.clause,
            cause_event_id=event.event_id,
        )

    def _on_result(self, event: TripEvent, on_time: bool) -> list[Event]:
        month = self._scenario.month_key(event.scheduled_start_ms)
        counts = self._counts_for(event.depot_id, month)
        counts.due += 1
        if on_time:
            counts.on_time += 1
        money = punctuality_money(
            self._rule, self._contract, self._fees_paise, counts.due, counts.on_time
        )
        delta = money.damages_paise - counts.damages_paise
        counts.damages_paise = money.damages_paise
        # The best end of the month that is still possible: every trip left starts on time.
        trips_left = max(0, self._scheduled_trips(month) - counts.due)
        best = punctuality_money(
            self._rule,
            self._contract,
            self._fees_paise,
            counts.due + trips_left,
            counts.on_time + trips_left,
        )
        need = trips_to_recover(self._rule, counts.due, counts.on_time)

        out: list[Event] = [
            KpiState(
                event_id=f"{event.depot_id}:{month}:{self._rule.kpi_id}:{counts.due}",
                depot_id=event.depot_id,
                month=month,
                kpi_id=self._rule.kpi_id,
                clause=self._rule.clause,
                as_of_ms=event.ts_ms,
                trips_due=counts.due,
                trips_on_time=counts.on_time,
                value_pct=_pct_text(money.value_pct),
                guaranteed_pct=_pct_text(_fraction(self._rule.guaranteed_pct)),
                shortfall_pct=_pct_text(money.shortfall_pct),
                monthly_fees_paise=self._fees_paise,
                damages_paise=money.damages_paise,
                incentive_paise=money.incentive_paise,
                capped=money.capped,
                late_trip_cost_paise=self._late_cost_paise(counts),
                trips_to_recover=need,
                late_trips_to_next_percent=late_trips_to_next_percent(
                    self._rule, counts.due, counts.on_time
                ),
                trips_left=trips_left,
                best_possible_pct=_pct_text(best.value_pct),
                best_possible_damages_paise=best.damages_paise,
                source_offsets={str(p): o for p, o in sorted(self._offsets.items())},
            )
        ]
        warned_at_risk = self._warned.pop(event.trip_id, None)
        if on_time and warned_at_risk is not None:
            out.append(
                Alert(
                    event_id=f"{event.event_id}:saved",
                    severity="saved",
                    depot_id=event.depot_id,
                    ts_ms=event.ts_ms,
                    title=f"Saved: bus {event.bus_id} left in time, route {event.route_id}",
                    money_at_risk_paise=warned_at_risk,
                    deadline_ms=None,
                    action="The warning was acted on. No late start is counted for this trip.",
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    route_id=event.route_id,
                    clause=self._rule.clause,
                    cause_event_id=event.event_id,
                )
            )
        if delta != 0:
            direction = "up" if delta > 0 else "down"
            reason = "started on time" if on_time else "started late or did not start in time"
            out.append(
                LedgerEntry(
                    event_id=f"{event.event_id}:ledger",
                    depot_id=event.depot_id,
                    month=month,
                    kpi_id=self._rule.kpi_id,
                    clause=self._rule.clause,
                    ts_ms=event.ts_ms,
                    delta_paise=delta,
                    damages_paise=money.damages_paise,
                    cause_event_id=event.event_id,
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    explain=(
                        f"Trip {event.trip_id} {reason}. {self._rule.title} is now "
                        f"{_pct_text(money.value_pct)}% against {self._rule.guaranteed_pct}% "
                        f"(clause {self._rule.clause}). Damages if the month closed now went "
                        f"{direction} by {rupees(abs(delta))} to {rupees(money.damages_paise)}."
                    ),
                )
            )
        if not on_time:
            out.append(
                Alert(
                    event_id=f"{event.event_id}:alert",
                    severity="loss" if delta > 0 else "notice",
                    depot_id=event.depot_id,
                    ts_ms=event.ts_ms,
                    title=f"Late start: bus {event.bus_id}, route {event.route_id}",
                    money_at_risk_paise=max(0, delta),
                    deadline_ms=None,
                    action=(
                        f"{need} on-time starts bring the month back to the guaranteed level."
                        if need <= trips_left
                        else (
                            f"The month cannot reach the guaranteed level any more "
                            f"({trips_left:,} trips are left, {need:,} would be needed). "
                            f"Every late start avoided now saves "
                            f"{rupees(self._late_cost_paise(counts))}."
                        )
                    ),
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    route_id=event.route_id,
                    clause=self._rule.clause,
                    cause_event_id=event.event_id,
                )
            )
        return out
