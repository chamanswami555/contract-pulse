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
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any

from contract_pulse.contract import Contract, DataRule, InfractionRule, PunctualityRule
from contract_pulse.events import (
    Alert,
    DataWindow,
    Event,
    KpiState,
    LedgerEntry,
    MoneySummary,
    TripEvent,
)
from contract_pulse.scenario import Scenario, build_plan
from contract_pulse.trips import ARRIVAL, AT_RISK, COMPLETED, OVERSPEED, RESULT, UNKNOWN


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
        self._infractions: dict[tuple[str, str], int] = {}  # (depot, month) -> events
        self._arrivals: dict[tuple[str, str], _Counts] = {}
        self._summary_ms: dict[tuple[str, str], int] = {}  # time of the newest summary
        self._data: dict[tuple[str, str], list[int]] = {}  # bus-minutes [expected, received]
        self._silent_now: list[str] = []  # buses with no data in the newest window
        # Trip frequency, measured only. A trip is counted as scheduled when its due
        # moment (planned arrival plus a wait) has passed on the clock of the facts.
        self._clock_ms = 0
        self._freq_from_ms: int | None = None  # trips that start before this are not counted
        self._freq_until_ms = 0  # every trip due at or before this moment is counted
        self._freq: dict[
            tuple[str, str], list[int]
        ] = {}  # (depot, month) -> [scheduled, completed]
        self._freq_early: set[str] = set()  # trips seen at their last stop before they are due
        self._freq_carry = (
            0  # such trips from before a restart: the ids are lost, the number is not
        )
        self._due: dict[int, tuple[list[tuple[int, int, str, str]], dict[str, int]]] = {}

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

    def restore(self, states: Sequence[Event]) -> None:
        """Continue from money states that were read back from the output topic.

        The broker keeps messages for a short time only, so after a restart
        the input cannot be read from the first trip of the month. The
        newest state of each month gives the counts back. Each state also
        says how far the input had been read; a trip fact at or before that
        point is already inside the counts and is skipped.
        """
        newest_freq: dict[tuple[str, str], tuple[int, int, int, int]] = {}
        for state in states:
            if isinstance(state, MoneySummary):
                key = (state.depot_id, state.month)
                self._infractions[key] = max(
                    self._infractions.get(key, 0), state.counters.get("overspeed", 0)
                )
                self._summary_ms[key] = max(self._summary_ms.get(key, 0), state.as_of_ms)
                expected = state.counters.get("data_expected", 0)
                if expected > self._data.get(key, [0, 0])[0]:
                    self._data[key] = [expected, state.counters.get("data_received", 0)]
                until = state.counters.get("freq_until_ms", 0)
                if until > 0 and until >= newest_freq.get(key, (0, 0, 0, 0))[0]:
                    newest_freq[key] = (
                        until,
                        state.counters.get("freq_scheduled", 0),
                        state.counters.get("freq_completed", 0),
                        state.counters.get("freq_early", 0),
                    )
                    if until >= self._freq_until_ms:
                        self._freq_until_ms = until
                        self._freq_from_ms = state.counters.get("freq_from_ms", until)
                        self._freq_carry = state.counters.get("freq_early", 0)
            if not isinstance(state, KpiState | MoneySummary):
                continue
            for partition, offset in state.source_offsets.items():
                number = int(partition)
                self._restored[number] = max(self._restored.get(number, -1), offset)
            if isinstance(state, KpiState) and state.kpi_id == "arrival_punctuality":
                arrival_key = (state.depot_id, state.month)
                seen = self._arrivals.get(arrival_key)
                if seen is None or state.trips_due > seen.due:
                    self._arrivals[arrival_key] = _Counts(
                        state.trips_due, state.trips_on_time, state.damages_paise
                    )
            if not isinstance(state, KpiState) or state.kpi_id != self._rule.kpi_id:
                continue
            key = (state.depot_id, state.month)
            known = self._counts.get(key)
            if known is None or state.trips_due > known.due:
                self._counts[key] = _Counts(
                    state.trips_due, state.trips_on_time, state.damages_paise
                )
        self._offsets.update(self._restored)
        for key, (_until, scheduled, completed, _early) in newest_freq.items():
            self._freq[key] = [scheduled, completed]
        self._clock_ms = max(self._clock_ms, self._freq_until_ms)

    def on_fact(
        self, fact: TripEvent | DataWindow, source: tuple[int, int] | None = None
    ) -> list[Event]:
        """Take one fact of the trip matcher stage, of either kind."""
        if isinstance(fact, DataWindow):
            return self.on_data_window(fact, source)
        return self.on_trip_event(fact, source)

    def _is_new(self, event_id: str, source: tuple[int, int] | None) -> bool:
        """Is this fact new? One seen before changes nothing (safe on replay).

        `source` is (partition, offset) of the fact in the input topic, when known.
        """
        if source is not None:
            partition, offset = source
            if offset <= self._restored.get(partition, -1):
                # Counted before the restart. Keep the id: the trip matcher reads its
                # topic again at each start and writes the same facts a second time.
                self._seen.add(event_id)
                return False
            self._offsets[partition] = max(self._offsets.get(partition, -1), offset)
        if event_id in self._seen:
            return False
        self._seen.add(event_id)
        return True

    def on_trip_event(self, event: TripEvent, source: tuple[int, int] | None = None) -> list[Event]:
        """Take one trip fact. `source` is its place in the input topic, when known."""
        if not self._is_new(event.event_id, source):
            return []
        self._tick(event.ts_ms)
        if event.kind == COMPLETED:
            if not self._on_completed(event):
                return []
            # The count is in the summary, so a block that starts again has it.
            month = self._scenario.month_key(event.scheduled_start_ms)
            return [self._summary(event.depot_id, month, event.ts_ms)]
        if event.kind == AT_RISK:
            # A trip matcher that reads its topic again can write a warning that it
            # did not write the first time. If the trip is settled, the warning is old.
            settled = (f"{event.trip_id}:{RESULT}", f"{event.trip_id}:{UNKNOWN}")
            if any(event_id in self._seen for event_id in settled):
                return []
            return [self._at_risk_alert(event)]
        if event.kind == RESULT and event.on_time is not None:
            return self._on_result(event, event.on_time)
        if event.kind == UNKNOWN:
            return [self._no_data_alert(event)]
        arrival_rule = self._contract.arrival_punctuality
        if event.kind == ARRIVAL and event.on_time is not None and arrival_rule is not None:
            return self._on_arrival(event, event.on_time, arrival_rule)
        if event.kind == OVERSPEED and self._contract.overspeed is not None:
            return self._on_overspeed(event, self._contract.overspeed)
        return []

    def _plan_due(self, day: int) -> tuple[list[tuple[int, int, str, str]], dict[str, int]]:
        """The trips of one service day by their due moment, and the due moment of each."""
        if day not in self._due:
            rule = self._contract.trip_frequency
            wait_ms = (rule.due_after_s if rule is not None else 0) * 1000
            rows = sorted(
                (
                    trip.scheduled_end_ms + wait_ms,
                    trip.scheduled_start_ms,
                    trip.trip_id,
                    trip.depot_id,
                )
                for trip in build_plan(self._scenario, day)
            )
            self._due[day] = (rows, {trip_id: due for due, _start, trip_id, _depot in rows})
            for old in [known for known in self._due if known < day - 2]:
                del self._due[old]
        return self._due[day]

    def _tick(self, ts_ms: int) -> None:
        """Move the clock of the facts on, and count the trips that became due.

        Trip frequency is measured only. Nothing here touches the money.
        """
        self._clock_ms = max(self._clock_ms, ts_ms)
        if self._contract.trip_frequency is None:
            return
        if self._freq_from_ms is None:
            self._freq_from_ms = self._freq_until_ms = self._clock_ms
            return
        if self._clock_ms <= self._freq_until_ms:
            return
        first_day = max(0, self._scenario.day_index(self._freq_until_ms) - 1)
        for day in range(first_day, self._scenario.day_index(self._clock_ms) + 1):
            rows, _ = self._plan_due(day)
            for due_ms, start_ms, trip_id, depot_id in rows:
                if due_ms > self._clock_ms:
                    break
                if due_ms <= self._freq_until_ms or start_ms < self._freq_from_ms:
                    continue
                counts = self._freq.setdefault(
                    (depot_id, self._scenario.month_key(start_ms)), [0, 0]
                )
                counts[0] += 1
                if trip_id in self._freq_early:
                    self._freq_early.discard(trip_id)
                    counts[1] += 1
                elif self._freq_carry > 0:
                    # Seen at its last stop before a restart; only the number was kept.
                    self._freq_carry -= 1
                    counts[1] += 1
        self._freq_until_ms = self._clock_ms

    def _on_completed(self, event: TripEvent) -> bool:
        """A bus was seen at the last stop of its trip: the trip was run.

        Returns True when the fact was counted.
        """
        if self._contract.trip_frequency is None or self._freq_from_ms is None:
            return False
        start_ms = event.scheduled_start_ms
        if start_ms < self._freq_from_ms:
            return False
        _, due_of = self._plan_due(self._scenario.day_index(start_ms))
        due_ms = due_of.get(event.trip_id)
        if due_ms is None:
            return False  # not a trip of the plan
        if due_ms <= self._freq_until_ms:
            # It was counted as scheduled already: it came in later than the wait.
            counts = self._freq.setdefault(
                (event.depot_id, self._scenario.month_key(start_ms)), [0, 0]
            )
            counts[1] += 1
        else:
            self._freq_early.add(event.trip_id)
        return True

    def _infraction_money(self, rule: InfractionRule, count: int) -> tuple[int, bool]:
        """The charge for `count` infractions of a month, and if the cap cut it."""
        if not rule.capped:
            return count * rule.amount_paise, False
        cap = _paise(
            Fraction(self._fees_paise) * _fraction(self._contract.infractions_cap_pct) / 100
        )
        amount = count * rule.amount_paise
        return min(amount, cap), amount > cap

    def _summary(self, depot_id: str, month: str, ts_ms: int) -> MoneySummary:
        """Every rule of the contract with its money, and the total.

        A result that the clock settles carries the time of its deadline,
        which can be before the time of a summary already written. The
        time of a summary never goes back, so a reader that keeps the
        newest summary keeps the one with the most facts in it.
        """
        ts_ms = max(ts_ms, self._summary_ms.get((depot_id, month), 0))
        self._summary_ms[(depot_id, month)] = ts_ms
        counts = self._counts_for(depot_id, month)
        money = punctuality_money(
            self._rule, self._contract, self._fees_paise, counts.due, counts.on_time
        )
        items: list[dict[str, Any]] = [
            {
                "id": self._rule.kpi_id,
                "title": self._rule.title,
                "clause": self._rule.clause,
                "value": f"{_pct_text(money.value_pct)}%",
                "target": f"{self._rule.guaranteed_pct}% or more",
                "money_paise": money.damages_paise,
                "capped": money.capped,
                "note": "",
            }
        ]
        total = money.damages_paise
        arrival = self._contract.arrival_punctuality
        arrival_due = 0
        if arrival is not None:
            arrived = self._arrival_counts(depot_id, month, arrival)
            arrival_due = arrived.due
            arrival_money = punctuality_money(
                arrival, self._contract, self._fees_paise, arrived.due, arrived.on_time
            )
            # Clause 20.4.5: each of the two is charged. Clause 20.10: one cap for both.
            cap = _paise(
                Fraction(self._fees_paise) * _fraction(self._contract.kpi_damages_cap_pct) / 100
            )
            both_paise = money.damages_paise + arrival_money.damages_paise
            total = self._punctuality_paise(depot_id, month)
            note = ""
            if money.damages_paise > 0 and arrival_money.damages_paise > 0:
                # The proviso of 20.4.5 needs a finding of the Authority. Show what it is worth.
                relief = total - max(money.damages_paise, arrival_money.damages_paise)
                note = (
                    "Both punctuality rules are charged. If the Authority finds that the "
                    "late arrivals are a direct result of the late starts, it charges only "
                    f"one of the two (clause 20.4.5): {rupees(relief)} less."
                )
            items[0]["capped"] = money.capped or both_paise > cap
            items.append(
                {
                    "id": arrival.kpi_id,
                    "title": arrival.title,
                    "clause": arrival.clause,
                    "value": (
                        f"{_pct_text(arrival_money.value_pct)}%" if arrived.due else "no trip yet"
                    ),
                    "target": f"{arrival.guaranteed_pct}% or more",
                    "money_paise": arrival_money.damages_paise,
                    "capped": arrival_money.capped or both_paise > cap,
                    "note": note,
                }
            )
        events = self._infractions.get((depot_id, month), 0)
        over = self._contract.overspeed
        if over is not None:
            charged, capped = self._infraction_money(over, events)
            items.append(
                {
                    "id": over.infraction_id,
                    "title": over.title,
                    "clause": over.clause,
                    "value": f"{events} this month",
                    "target": f"none; {rupees(over.amount_paise)} each",
                    "money_paise": charged,
                    "capped": capped,
                    "note": "",
                }
            )
            total += charged
        data_rule = self._contract.data_availability
        expected, received = self._data_counts(depot_id, month)
        if data_rule is not None:
            deducted = self._data_money(data_rule, expected, received)
            items.append(
                {
                    "id": data_rule.rule_id,
                    "title": data_rule.title,
                    "clause": data_rule.clause,
                    "value": (
                        f"{_pct_text(Fraction(100 * received, expected))}%"
                        if expected
                        else "no data yet"
                    ),
                    "target": f"{data_rule.guaranteed_pct}% or more",
                    "money_paise": deducted,
                    "capped": False,
                    "note": self._data_note(data_rule, expected, received),
                }
            )
            total += deducted
        frequency = self._contract.trip_frequency
        scheduled, completed = self._freq.get((depot_id, month), [0, 0])
        completed = min(completed, scheduled)
        if frequency is not None:
            items.append(
                {
                    "id": frequency.rule_id,
                    "title": frequency.title,
                    "clause": frequency.clause,
                    "value": (
                        f"{_pct_text(Fraction(100 * completed, scheduled))}%"
                        if scheduled
                        else "no trip yet"
                    ),
                    "target": f"{frequency.guaranteed_pct}% or more",
                    "money_paise": 0,
                    "capped": False,
                    "charged": False,
                    "note": (
                        f"{frequency.title} is measured and not charged by this screen yet: "
                        f"{completed} of {scheduled} scheduled trips were seen at their last "
                        "stop, counted since this rule began to count."
                        if scheduled
                        else ""
                    ),
                }
            )
        # The best end that is still possible: every trip left starts and arrives in time.
        # What is charged for each event stays, and so does a data deduction of today.
        left = max(0, self._scheduled_trips(month) - counts.due)
        best_arrival: tuple[int, int] | None = None
        if arrival is not None:
            arrived = self._arrival_counts(depot_id, month, arrival)
            left_arrivals = max(0, self._scheduled_trips(month) - arrived.due)
            best_arrival = (arrived.due + left_arrivals, arrived.on_time + left_arrivals)
        best_total = (
            total
            - self._punctuality_paise(depot_id, month)
            + self._punctuality_paise(
                depot_id,
                month,
                start=(counts.due + left, counts.on_time + left),
                arrival=best_arrival,
            )
        )
        return MoneySummary(
            event_id=(
                f"{depot_id}:{month}:summary:{counts.due}:{events}:{arrival_due}:{expected}"
                + (f":{scheduled}:{completed}" if frequency is not None else "")
            ),
            depot_id=depot_id,
            month=month,
            as_of_ms=ts_ms,
            monthly_fees_paise=self._fees_paise,
            total_paise=total,
            items=items,
            best_total_paise=best_total,
            counters={
                "overspeed": events,
                "data_expected": expected,
                "data_received": received,
                **(
                    {
                        "freq_from_ms": self._freq_from_ms or 0,
                        "freq_until_ms": self._freq_until_ms,
                        "freq_scheduled": scheduled,
                        "freq_completed": completed,
                        "freq_early": len(self._freq_early) + self._freq_carry,
                    }
                    if frequency is not None
                    else {}
                ),
            },
            source_offsets={str(p): o for p, o in sorted(self._offsets.items())},
        )

    def _data_counts(self, depot_id: str, month: str) -> list[int]:
        """Bus-minutes [expected, received] of a month, from its opening figures on."""
        key = (depot_id, month)
        if key not in self._data:
            opening = self._scenario.month
            first = month == self._first_month
            self._data[key] = [
                opening.opening_data_expected if first else 0,
                opening.opening_data_received if first else 0,
            ]
        return self._data[key]

    def _data_money(self, rule: DataRule, expected: int, received: int) -> int:
        """The deduction if the month closed now: a fixed share of the fees, or nothing."""
        if expected <= 0 or Fraction(100 * received, expected) >= _fraction(rule.guaranteed_pct):
            return 0
        return _paise(Fraction(self._fees_paise) * _fraction(rule.deduction_pct_of_fees) / 100)

    def _data_note(self, rule: DataRule, expected: int, received: int) -> str:
        """How far the month is from the level, in hours of silent buses, and who is silent."""
        if expected <= 0:
            return ""
        level = _fraction(rule.guaranteed_pct)
        if Fraction(100 * received, expected) >= level:
            # Silent bus-minutes that still fit: received / (expected + s) >= level / 100.
            spare = int(Fraction(100 * received) / level - expected)
            note = (
                f"Data availability: {spare // 60:,} bus-hours of silence are left before "
                f"{rule.deduction_pct_of_fees}% of the Monthly Fees is deducted."
            )
        else:
            # Bus-minutes with full data that bring the month back to the level.
            needed = (level * expected - 100 * received) / (100 - level)
            note = (
                f"Data availability is below the level. {int(needed) // 60 + 1:,} bus-hours "
                "with full data bring it back."
            )
        if self._silent_now:
            note += f" Silent in the last window: {', '.join(self._silent_now)}."
        return note

    def on_data_window(
        self, window: DataWindow, source: tuple[int, int] | None = None
    ) -> list[Event]:
        """Take the data count of one window. The deduction is a step: all or nothing."""
        rule = self._contract.data_availability
        if not self._is_new(window.event_id, source) or rule is None:
            return []
        self._tick(window.end_ms)
        month = self._scenario.month_key(window.start_ms)
        counts = self._data_counts(window.depot_id, month)
        before = self._data_money(rule, counts[0], counts[1])
        counts[0] += window.expected
        counts[1] += window.received
        after = self._data_money(rule, counts[0], counts[1])
        self._silent_now = list(window.silent_buses)
        out: list[Event] = []
        if after != before:
            now_pct = _pct_text(Fraction(100 * counts[1], counts[0]))
            side = "below" if after else "back at or above"
            out.append(
                LedgerEntry(
                    event_id=f"{window.event_id}:ledger",
                    depot_id=window.depot_id,
                    month=month,
                    kpi_id=rule.rule_id,
                    clause=rule.clause,
                    ts_ms=window.end_ms,
                    delta_paise=after - before,
                    damages_paise=after,
                    cause_event_id=window.event_id,
                    trip_id="",
                    bus_id="",
                    explain=(
                        f"{rule.title} of the month is now {now_pct}%, {side} the level of "
                        f"{rule.guaranteed_pct}% ({rule.clause})."
                    ),
                )
            )
        out.append(self._summary(window.depot_id, month, window.end_ms))
        return out

    def _arrival_counts(self, depot_id: str, month: str, rule: PunctualityRule) -> _Counts:
        key = (depot_id, month)
        if key not in self._arrivals:
            opening = self._scenario.month
            due, on_time = (
                (opening.opening_trips_due, opening.opening_arrivals_on_time)
                if month == self._first_month and opening.opening_arrivals_on_time
                else (0, 0)
            )
            money = punctuality_money(rule, self._contract, self._fees_paise, due, on_time)
            self._arrivals[key] = _Counts(due, on_time, money.damages_paise)
        return self._arrivals[key]

    def _on_arrival(self, event: TripEvent, on_time: bool, rule: PunctualityRule) -> list[Event]:
        """Arrival punctuality: the same money rule as for starts, on its own counts."""
        month = self._scenario.month_key(event.scheduled_start_ms)
        counts = self._arrival_counts(event.depot_id, month, rule)
        before = self._punctuality_paise(event.depot_id, month)
        counts.due += 1
        if on_time:
            counts.on_time += 1
        money = punctuality_money(
            rule, self._contract, self._fees_paise, counts.due, counts.on_time
        )
        delta = self._punctuality_paise(event.depot_id, month) - before
        counts.damages_paise = money.damages_paise
        trips_left = max(0, self._scheduled_trips(month) - counts.due)
        best = punctuality_money(
            rule,
            self._contract,
            self._fees_paise,
            counts.due + trips_left,
            counts.on_time + trips_left,
        )
        late = punctuality_money(
            rule, self._contract, self._fees_paise, counts.due + 1, counts.on_time
        )
        fine = punctuality_money(
            rule, self._contract, self._fees_paise, counts.due + 1, counts.on_time + 1
        )
        out: list[Event] = [
            KpiState(
                event_id=f"{event.depot_id}:{month}:{rule.kpi_id}:{counts.due}",
                depot_id=event.depot_id,
                month=month,
                kpi_id=rule.kpi_id,
                clause=rule.clause,
                as_of_ms=event.ts_ms,
                trips_due=counts.due,
                trips_on_time=counts.on_time,
                value_pct=_pct_text(money.value_pct),
                guaranteed_pct=_pct_text(_fraction(rule.guaranteed_pct)),
                shortfall_pct=_pct_text(money.shortfall_pct),
                monthly_fees_paise=self._fees_paise,
                damages_paise=money.damages_paise,
                incentive_paise=money.incentive_paise,
                capped=money.capped,
                late_trip_cost_paise=(late.damages_paise - late.incentive_paise)
                - (fine.damages_paise - fine.incentive_paise),
                trips_to_recover=trips_to_recover(rule, counts.due, counts.on_time),
                late_trips_to_next_percent=late_trips_to_next_percent(
                    rule, counts.due, counts.on_time
                ),
                trips_left=trips_left,
                best_possible_pct=_pct_text(best.value_pct),
                best_possible_damages_paise=best.damages_paise,
                source_offsets={str(p): o for p, o in sorted(self._offsets.items())},
            )
        ]
        if delta != 0:
            reason = "arrived on time" if on_time else "arrived late or did not arrive in time"
            out.append(
                LedgerEntry(
                    event_id=f"{event.event_id}:ledger",
                    depot_id=event.depot_id,
                    month=month,
                    kpi_id=rule.kpi_id,
                    clause=rule.clause,
                    ts_ms=event.ts_ms,
                    delta_paise=delta,
                    damages_paise=money.damages_paise,
                    cause_event_id=event.event_id,
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    explain=(
                        f"Trip {event.trip_id} {reason}. {rule.title} is now "
                        f"{_pct_text(money.value_pct)}% against {rule.guaranteed_pct}% "
                        f"(clause {rule.clause})."
                    ),
                )
            )
        out.append(self._summary(event.depot_id, month, event.ts_ms))
        return out

    def _on_overspeed(self, event: TripEvent, rule: InfractionRule) -> list[Event]:
        month = self._scenario.month_key(event.ts_ms)
        key = (event.depot_id, month)
        before, _ = self._infraction_money(rule, self._infractions.get(key, 0))
        self._infractions[key] = self._infractions.get(key, 0) + 1
        after, capped = self._infraction_money(rule, self._infractions[key])
        delta = after - before
        note = " The cap of the contract is reached." if capped else ""
        return [
            LedgerEntry(
                event_id=f"{event.event_id}:ledger",
                depot_id=event.depot_id,
                month=month,
                kpi_id=rule.infraction_id,
                clause=rule.clause,
                ts_ms=event.ts_ms,
                delta_paise=delta,
                damages_paise=after,
                cause_event_id=event.event_id,
                trip_id=event.trip_id,
                bus_id=event.bus_id,
                explain=(
                    f"Bus {event.bus_id} was above the speed limit: {event.evidence}. "
                    f"{rule.title} ({rule.clause}): {rupees(rule.amount_paise)} for each event. "
                    f"{self._infractions[key]} this month, {rupees(after)} in all.{note}"
                ),
            ),
            Alert(
                event_id=f"{event.event_id}:alert",
                severity="loss" if delta > 0 else "notice",
                depot_id=event.depot_id,
                ts_ms=event.ts_ms,
                title=f"{rule.title}: bus {event.bus_id}, route {event.route_id}",
                money_at_risk_paise=delta,
                deadline_ms=None,
                action=(
                    f"{event.evidence}. Speak to the driver and check the speed governor.{note}"
                ),
                trip_id=event.trip_id,
                bus_id=event.bus_id,
                route_id=event.route_id,
                clause=rule.clause,
                cause_event_id=event.event_id,
                rule_id=rule.infraction_id,
            ),
            self._summary(event.depot_id, month, event.ts_ms),
        ]

    def _punctuality_paise(
        self,
        depot_id: str,
        month: str,
        *,
        start: tuple[int, int] | None = None,
        arrival: tuple[int, int] | None = None,
    ) -> int:
        """Damages of start and arrival punctuality together, under the one cap.

        `start` and `arrival` are (trips due, trips on time). Without them the
        counts of the month as they are now are used. Every money change that
        the engine reports is a difference of two values of this function, so
        the ledger and the alerts can never move when the total does not.
        """
        counts = self._counts_for(depot_id, month)
        due, on_time = start if start is not None else (counts.due, counts.on_time)
        total = punctuality_money(
            self._rule, self._contract, self._fees_paise, due, on_time
        ).damages_paise
        rule = self._contract.arrival_punctuality
        if rule is not None:
            arrived = self._arrival_counts(depot_id, month, rule)
            due, on_time = arrival if arrival is not None else (arrived.due, arrived.on_time)
            total += punctuality_money(
                rule, self._contract, self._fees_paise, due, on_time
            ).damages_paise
        cap = _paise(
            Fraction(self._fees_paise) * _fraction(self._contract.kpi_damages_cap_pct) / 100
        )
        return min(total, cap)

    def _late_cost_paise(self, depot_id: str, month: str) -> int:
        """What the next trip costs if it starts late and not on time."""
        counts = self._counts_for(depot_id, month)
        late = (counts.due + 1, counts.on_time)
        in_time = (counts.due + 1, counts.on_time + 1)
        incentive = {
            pair: punctuality_money(
                self._rule, self._contract, self._fees_paise, *pair
            ).incentive_paise
            for pair in (late, in_time)
        }
        return (self._punctuality_paise(depot_id, month, start=late) - incentive[late]) - (
            self._punctuality_paise(depot_id, month, start=in_time) - incentive[in_time]
        )

    def _at_risk_alert(self, event: TripEvent) -> Alert:
        month = self._scenario.month_key(event.scheduled_start_ms)
        left_s = max(0, (event.deadline_ms - event.ts_ms) // 1000)
        at_risk = self._late_cost_paise(event.depot_id, month)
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
            rule_id=self._rule.kpi_id,
            cause_event_id=event.event_id,
        )

    def _no_data_alert(self, event: TripEvent) -> Alert:
        """A warned bus went silent: the warning ends with no result and no money."""
        self._warned.pop(event.trip_id, None)
        return Alert(
            event_id=f"{event.event_id}:alert",
            severity="unknown",
            depot_id=event.depot_id,
            ts_ms=event.ts_ms,
            title=f"Bus {event.bus_id} sent no data at the start deadline. The trip gets no result",
            money_at_risk_paise=0,
            deadline_ms=None,
            action="Check the device of the bus. Its silence counts in data availability.",
            trip_id=event.trip_id,
            bus_id=event.bus_id,
            route_id=event.route_id,
            clause=self._rule.clause,
            rule_id=self._rule.kpi_id,
            cause_event_id=event.event_id,
        )

    def _on_result(self, event: TripEvent, on_time: bool) -> list[Event]:
        month = self._scenario.month_key(event.scheduled_start_ms)
        counts = self._counts_for(event.depot_id, month)
        # The price of this start: late against in time, at the counts before it.
        price = self._late_cost_paise(event.depot_id, month)
        before = self._punctuality_paise(event.depot_id, month)
        counts.due += 1
        if on_time:
            counts.on_time += 1
        money = punctuality_money(
            self._rule, self._contract, self._fees_paise, counts.due, counts.on_time
        )
        delta = self._punctuality_paise(event.depot_id, month) - before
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
                late_trip_cost_paise=self._late_cost_paise(event.depot_id, month),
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
                    title=(
                        f"Left in time after a warning: bus {event.bus_id}, route {event.route_id}"
                    ),
                    money_at_risk_paise=warned_at_risk,
                    deadline_ms=None,
                    action=(
                        "The bus left before the deadline. No late start is counted for this trip."
                    ),
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    route_id=event.route_id,
                    clause=self._rule.clause,
                    rule_id=self._rule.kpi_id,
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
                    severity="loss" if price > 0 else "notice",
                    depot_id=event.depot_id,
                    ts_ms=event.ts_ms,
                    title=f"Late start: bus {event.bus_id}, route {event.route_id}",
                    money_at_risk_paise=max(0, price),
                    deadline_ms=None,
                    action=(
                        f"{need} on-time starts bring the month back to the guaranteed level."
                        if need <= trips_left
                        else (
                            f"The month cannot reach the guaranteed level any more "
                            f"({trips_left:,} trips are left, {need:,} would be needed). "
                            f"Every late start avoided now saves "
                            f"{rupees(self._late_cost_paise(event.depot_id, month))}."
                        )
                    ),
                    trip_id=event.trip_id,
                    bus_id=event.bus_id,
                    route_id=event.route_id,
                    clause=self._rule.clause,
                    rule_id=self._rule.kpi_id,
                    cause_event_id=event.event_id,
                )
            )
        out.append(self._summary(event.depot_id, month, event.ts_ms))
        return out
