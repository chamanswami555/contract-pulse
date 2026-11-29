"""The messages that move between the pipeline stages.

Each stage reads one kind of message and writes another. Every message is a
flat JSON object with a schema version `v` and a `type`. Each one carries an
`event_id` that is the same on every replay, so a consumer can drop a
duplicate by its id. Times are epoch milliseconds, UTC. Money is integer
paise (1 rupee = 100 paise), never a float.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar

SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class Event:
    TYPE: ClassVar[str] = "event"

    def to_dict(self) -> dict[str, Any]:
        return {"v": SCHEMA_VERSION, "type": self.TYPE, **asdict(self)}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)


@dataclass(frozen=True, slots=True)
class Position(Event):
    """One trusted location report of one bus (output of the gate)."""

    TYPE: ClassVar[str] = "position"
    event_id: str
    bus_id: str
    imei: str
    ts_ms: int
    lat: float
    lon: float
    speed_kmh: float
    heading_deg: float
    ignition: bool
    fix: bool
    live: bool
    seq: int


@dataclass(frozen=True, slots=True)
class Rejected(Event):
    """A raw line that the gate refused, with the reason."""

    TYPE: ClassVar[str] = "rejected"
    event_id: str
    reason: str
    detail: str
    raw: str


@dataclass(frozen=True, slots=True)
class TripEvent(Event):
    """A fact about one planned trip.

    kind:
    - `start_at_risk`: the bus has not left and the relaxation is running out
    - `start_result`: final answer for the start punctuality of this trip
    - `departed_late`: the bus left after the relaxation had ended
    - `arrival_result`: final answer for the arrival punctuality of this trip
    - `trip_completed`: the bus was seen at the last stop of this trip
    - `overspeed`: the bus stayed above the speed limit
    """

    TYPE: ClassVar[str] = "trip_event"
    event_id: str
    kind: str
    trip_id: str
    bus_id: str
    route_id: str
    depot_id: str
    scheduled_start_ms: int
    deadline_ms: int
    ts_ms: int
    on_time: bool | None
    delay_s: int | None
    evidence: str


@dataclass(frozen=True, slots=True)
class KpiState(Event):
    """Where one contract indicator of one depot stands for the month."""

    TYPE: ClassVar[str] = "kpi_state"
    event_id: str
    depot_id: str
    month: str
    kpi_id: str
    clause: str
    as_of_ms: int
    trips_due: int
    trips_on_time: int
    value_pct: str
    guaranteed_pct: str
    shortfall_pct: str
    monthly_fees_paise: int
    damages_paise: int
    incentive_paise: int
    capped: bool
    late_trip_cost_paise: int
    trips_to_recover: int
    late_trips_to_next_percent: int
    trips_left: int
    best_possible_pct: str
    best_possible_damages_paise: int
    # How far the engine had read its input when it wrote this state:
    # partition number (as text) -> offset of the last trip fact counted.
    source_offsets: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LedgerEntry(Event):
    """One change of the money figure, with the event that caused it."""

    TYPE: ClassVar[str] = "ledger_entry"
    event_id: str
    depot_id: str
    month: str
    kpi_id: str
    clause: str
    ts_ms: int
    delta_paise: int
    damages_paise: int
    cause_event_id: str
    trip_id: str
    bus_id: str
    explain: str


@dataclass(frozen=True, slots=True)
class Alert(Event):
    """Something a person should act on, with the money and the deadline."""

    TYPE: ClassVar[str] = "alert"
    event_id: str
    severity: str
    depot_id: str
    ts_ms: int
    title: str
    money_at_risk_paise: int
    deadline_ms: int | None
    action: str
    trip_id: str
    bus_id: str
    route_id: str
    clause: str
    cause_event_id: str
    rule_id: str = "start_punctuality"


@dataclass(frozen=True, slots=True)
class MoneySummary(Event):
    """All contract money of one depot and month in one message.

    `items` has one entry for each rule: id, title, clause, value, target,
    money_paise, capped. `counters` and `source_offsets` are what the
    engine needs to continue after a restart.
    """

    TYPE: ClassVar[str] = "money_summary"
    event_id: str
    depot_id: str
    month: str
    as_of_ms: int
    monthly_fees_paise: int
    total_paise: int
    items: list[dict[str, Any]] = field(default_factory=list)
    # The best end of the month that is still possible, over all rules. None: not given.
    best_total_paise: int | None = None
    counters: dict[str, int] = field(default_factory=dict)
    source_offsets: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DataWindow(Event):
    """How much of the fleet's data arrived in one window of time.

    `expected` and `received` are bus-minutes (see availability.py).
    `silent_buses` sent nothing in the whole window; the list is cut short.
    """

    TYPE: ClassVar[str] = "data_window"
    event_id: str
    depot_id: str
    start_ms: int
    end_ms: int
    expected: int
    received: int
    silent_buses: list[str] = field(default_factory=list)


_TYPES: dict[str, type[Event]] = {
    cls.TYPE: cls
    for cls in (
        Position,
        Rejected,
        TripEvent,
        DataWindow,
        KpiState,
        LedgerEntry,
        Alert,
        MoneySummary,
    )
}


def from_json(text: str | bytes) -> Event:
    """Read a message. Raises ValueError for an unknown type, version or field set."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("message is not an object")
    if data.pop("v", None) != SCHEMA_VERSION:
        raise ValueError("unknown schema version")
    cls = _TYPES.get(data.pop("type", ""))
    if cls is None:
        raise ValueError("unknown message type")
    try:
        return cls(**data)
    except TypeError as error:
        raise ValueError(f"wrong fields for {cls.TYPE}: {error}") from None
