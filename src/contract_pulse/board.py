"""The state behind the screen, built only from the messages of the pipeline.

The board holds no truth of its own. It folds the output topics (money state,
ledger, alerts, positions) into one picture. Start it again and it reads the
topics again and shows the same picture: the topics are the store.
"""

from __future__ import annotations

import threading
from collections import Counter, deque
from typing import Any

from contract_pulse.events import (
    Alert,
    DataWindow,
    Event,
    KpiState,
    LedgerEntry,
    MoneySummary,
    Position,
    Rejected,
    TripEvent,
)

MAX_ALERTS = 30
MAX_TAPE = 180
DAY_MS = 86_400_000
MAX_LEDGER = 40
MAX_COSTLY_BUSES = 5
TALLY_FIELDS = ("late", "late_paise", "saved", "saved_paise", "speed", "speed_paise")
# One point of the day's chart for each five minutes: about 220 points for a day of service.
MAX_HISTORY = 400
HISTORY_BUCKET_MS = 300_000
# A warning leaves the list this long after its deadline, also when no result came for it.
WARNING_GRACE_MS = 120_000


def _order(state: KpiState) -> tuple[str, int]:
    """Which of two states of a rule is the newer one: later month, then more trips."""
    return (state.month, state.trips_due)


def _cost(row: dict[str, int]) -> int:
    """What a route or a bus cost today: its late starts and its overspeeding."""
    return row["late_paise"] + row["speed_paise"]


class Board:
    """Thread-safe: one thread feeds events, the web server reads snapshots."""

    def __init__(self, utc_offset_minutes: int = 330) -> None:
        self._offset_ms = utc_offset_minutes * 60_000
        self._day = -1
        self._lock = threading.Lock()
        self._version = 0
        self._seen: set[str] = set()
        self._kpi: KpiState | None = None
        self._alerts: deque[Alert] = deque(maxlen=MAX_ALERTS)
        self._ledger: deque[LedgerEntry] = deque(maxlen=MAX_LEDGER)
        self._history: deque[tuple[int, int]] = deque(maxlen=MAX_HISTORY)  # (time, total)
        self._counts: Counter[str] = Counter()  # messages taken, by kind
        self._refused: Counter[str] = Counter()  # packets the gate refused, by reason
        # The money of the day by place: route -> counts and paise, bus -> the same.
        self._by_route: dict[str, dict[str, int]] = {}
        self._by_bus: dict[str, dict[str, int]] = {}
        self._last_window: DataWindow | None = None
        self._no_data = 0
        self._open_warnings: dict[str, Alert] = {}
        self._bus_flag: dict[str, str] = {}
        self._buses: dict[str, Position] = {}
        self._sim_time_ms = 0
        self._ledger_sum_paise = 0
        self._warnings = 0
        self._saved = 0
        self._saved_paise = 0
        self._late = 0
        self._loss_paise = 0
        self._infractions = 0
        self._infraction_paise = 0
        self._summary: MoneySummary | None = None
        # One mark for each start of the day, in order: o on time, s saved, l late.
        self._tape: deque[str] = deque(maxlen=MAX_TAPE)
        self._starts = {"o": 0, "s": 0, "l": 0}
        self._warned_trips: set[str] = set()

    @property
    def version(self) -> int:
        return self._version

    def apply(self, event: Event) -> None:
        with self._lock:
            if isinstance(event, Position):
                self._on_position(event)
            elif isinstance(event, KpiState):
                self._on_kpi(event)
            elif isinstance(event, LedgerEntry):
                self._on_ledger(event)
            elif isinstance(event, Alert):
                self._on_alert(event)
            elif isinstance(event, TripEvent):
                self._on_trip_event(event)
            elif isinstance(event, MoneySummary):
                self._on_summary(event)
            elif isinstance(event, Rejected):
                self._refused[event.reason] += 1
            elif isinstance(event, DataWindow):
                if self._last_window is None or event.end_ms >= self._last_window.end_ms:
                    self._last_window = event
            else:
                return
            self._counts[event.TYPE] += 1
            self._version += 1

    def _enter_day(self, ts_ms: int) -> bool:
        """Start a new day when a message of a later day comes.

        The counters, the squares and the chart are those of one day.
        Returns False for a message of an earlier day: it is not counted.
        """
        day = (ts_ms + self._offset_ms) // DAY_MS
        if day < self._day:
            return False
        if day > self._day:
            self._day = day
            self._history.clear()
            self._tape.clear()
            self._starts = {"o": 0, "s": 0, "l": 0}
            self._open_warnings.clear()
            self._ledger_sum_paise = 0
            self._warnings = self._saved = self._late = self._no_data = 0
            self._saved_paise = self._loss_paise = 0
            self._infractions = self._infraction_paise = 0
            self._by_route.clear()
            self._by_bus.clear()
        return True

    def _on_trip_event(self, event: TripEvent) -> None:
        if event.event_id in self._seen:
            return
        self._seen.add(event.event_id)
        if not self._enter_day(event.scheduled_start_ms):
            return
        if event.kind == "start_at_risk":
            self._warned_trips.add(event.trip_id)
        elif event.kind == "start_result" and event.on_time is not None:
            if not event.on_time:
                mark = "l"
            elif event.trip_id in self._warned_trips:
                mark = "s"
            else:
                mark = "o"
            self._tape.append(mark)
            self._starts[mark] += 1

    def _on_position(self, position: Position) -> None:
        known = self._buses.get(position.bus_id)
        if known is not None and position.ts_ms < known.ts_ms:
            return
        self._buses[position.bus_id] = position
        self._sim_time_ms = max(self._sim_time_ms, position.ts_ms)
        if position.speed_kmh > 0 and self._bus_flag.get(position.bus_id) == "late":
            del self._bus_flag[position.bus_id]  # the late bus is on its way now

    def _on_kpi(self, state: KpiState) -> None:
        if state.kpi_id != "start_punctuality":
            return  # the other rules reach the screen through the money summary
        # On a replay an older state can come after a newer one: the newer month wins,
        # and inside a month the higher count.
        if self._kpi is not None and _order(state) < _order(self._kpi):
            return
        self._kpi = state
        self._sim_time_ms = max(self._sim_time_ms, state.as_of_ms)
        self._enter_day(state.as_of_ms)

    def _on_summary(self, summary: MoneySummary) -> None:
        """Keep the newest summary, and one point of it for the chart of the day."""
        if self._summary is not None and summary.as_of_ms < self._summary.as_of_ms:
            return
        self._summary = summary
        if not self._enter_day(summary.as_of_ms):
            return
        point = (summary.as_of_ms, summary.total_paise)
        bucket = summary.as_of_ms // HISTORY_BUCKET_MS
        if self._history and self._history[-1][0] // HISTORY_BUCKET_MS == bucket:
            self._history[-1] = point
        else:
            self._history.append(point)

    def _on_ledger(self, entry: LedgerEntry) -> None:
        if entry.event_id in self._seen:
            return
        self._seen.add(entry.event_id)
        if not self._enter_day(entry.ts_ms):
            return
        self._ledger_sum_paise += entry.delta_paise
        if entry.delta_paise > 0:
            self._ledger.appendleft(entry)

    def _on_alert(self, alert: Alert) -> None:
        if alert.event_id in self._seen:
            return
        self._seen.add(alert.event_id)
        if not self._enter_day(alert.ts_ms):
            return
        self._alerts.appendleft(alert)
        self._sim_time_ms = max(self._sim_time_ms, alert.ts_ms)
        if alert.severity == "warning":
            self._warnings += 1
            self._open_warnings[alert.trip_id] = alert
            self._bus_flag[alert.bus_id] = "at_risk"
        elif alert.severity == "saved":
            self._saved += 1
            self._saved_paise += alert.money_at_risk_paise
            self._tally(alert, "saved")
            self._open_warnings.pop(alert.trip_id, None)
            self._bus_flag.pop(alert.bus_id, None)
        elif alert.severity == "unknown":  # the warned bus went silent: no result
            self._no_data += 1
            self._open_warnings.pop(alert.trip_id, None)
            self._bus_flag.pop(alert.bus_id, None)
        elif alert.severity in ("loss", "notice") and alert.rule_id == "overspeed":
            self._infractions += 1
            self._infraction_paise += alert.money_at_risk_paise
            self._tally(alert, "speed")
        elif alert.severity in ("loss", "notice"):
            self._late += 1
            self._loss_paise += alert.money_at_risk_paise
            self._tally(alert, "late")
            self._open_warnings.pop(alert.trip_id, None)
            self._bus_flag[alert.bus_id] = "late"

    def _tally(self, alert: Alert, kind: str) -> None:
        """Add one alert of the day to its route and to its bus."""
        for store, key in ((self._by_route, alert.route_id), (self._by_bus, alert.bus_id)):
            if not key:
                continue
            row = store.setdefault(key, dict.fromkeys(TALLY_FIELDS, 0))
            row[kind] += 1
            row[f"{kind}_paise"] += alert.money_at_risk_paise

    def _where(self) -> dict[str, list[dict[str, Any]]]:
        """Every route of the day, and the buses that cost the most today."""
        routes = [{"route_id": key, **row} for key, row in sorted(self._by_route.items())]
        ranked = sorted(self._by_bus.items(), key=lambda item: (-_cost(item[1]), item[0]))
        costly = [{"bus_id": key, **row} for key, row in ranked if _cost(row) > 0]
        return {"routes": routes, "buses": costly[:MAX_COSTLY_BUSES]}

    def _drop_old_warnings(self) -> None:
        """A warning is about the minutes before a deadline. Long after it, it is not news.

        Normally the result of the trip closes the warning. This is for the
        case that no result reaches the board.
        """
        for trip_id, alert in list(self._open_warnings.items()):
            deadline_ms = alert.deadline_ms if alert.deadline_ms is not None else alert.ts_ms
            if deadline_ms + WARNING_GRACE_MS < self._sim_time_ms:
                del self._open_warnings[trip_id]
                if self._bus_flag.get(alert.bus_id) == "at_risk":
                    del self._bus_flag[alert.bus_id]

    def ledger(self) -> list[dict[str, Any]]:
        """The newest money changes of the day, each with its clause and its cause."""
        with self._lock:
            return [entry.to_dict() for entry in self._ledger]

    def snapshot(self) -> dict[str, Any]:
        """Everything the screen shows, as plain JSON data."""
        with self._lock:
            self._drop_old_warnings()
            return {
                "version": self._version,
                "sim_time_ms": self._sim_time_ms,
                "kpi": self._kpi.to_dict() if self._kpi else None,
                "summary": self._summary.to_dict() if self._summary else None,
                "today": {
                    "warnings": self._warnings,
                    "saved": self._saved,
                    "saved_paise": self._saved_paise,
                    "late": self._late,
                    "no_data": self._no_data,
                    "loss_paise": self._loss_paise,
                    "infractions": self._infractions,
                    "infraction_paise": self._infraction_paise,
                    "ledger_sum_paise": self._ledger_sum_paise,
                },
                "open_warnings": [
                    alert.to_dict()
                    for alert in sorted(
                        self._open_warnings.values(), key=lambda a: a.deadline_ms or 0
                    )
                ],
                "alerts": [alert.to_dict() for alert in self._alerts],
                "where": self._where(),
                "pipeline": {
                    "positions": self._counts[Position.TYPE],
                    "refused": dict(sorted(self._refused.items())),
                    "trip_facts": self._counts[TripEvent.TYPE],
                    "data_windows": self._counts[DataWindow.TYPE],
                    "money_messages": self._counts[KpiState.TYPE] + self._counts[MoneySummary.TYPE],
                    "ledger_entries": self._counts[LedgerEntry.TYPE],
                    "alerts": self._counts[Alert.TYPE],
                    "engine_offsets": self._summary.source_offsets if self._summary else {},
                    "last_window": (
                        [self._last_window.received, self._last_window.expected]
                        if self._last_window
                        else None
                    ),
                },
                "history": [list(point) for point in self._history],
                "tape": "".join(self._tape),
                "starts": {
                    "on_time": self._starts["o"],
                    "saved": self._starts["s"],
                    "late": self._starts["l"],
                },
                "buses": [
                    [
                        p.bus_id,
                        round(p.lat, 6),
                        round(p.lon, 6),
                        round(p.speed_kmh, 1),
                        self._bus_flag.get(p.bus_id, "moving" if p.speed_kmh > 0 else "parked"),
                    ]
                    for p in sorted(self._buses.values(), key=lambda p: p.bus_id)
                ],
            }
