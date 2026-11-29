"""The contract as data.

A contract file (TOML) holds the rules: which indicator, which guaranteed
level, how much relaxation, how much money for each percent. The code holds
no contract value. A different contract is a different file, not a code change.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

STEP_MODES = frozenset({"pro_rata", "full_percent"})


class ContractError(ValueError):
    """The contract file is missing a value or holds one that makes no sense."""


@dataclass(frozen=True, slots=True)
class Fees:
    rate_paise_per_km: int
    assured_km_per_bus_month: int

    def monthly_fees_paise(self, buses: int) -> int:
        return buses * self.rate_paise_per_km * self.assured_km_per_bus_month


@dataclass(frozen=True, slots=True)
class PunctualityRule:
    """Start punctuality: share of trips that start within the relaxation."""

    kpi_id: str
    clause: str
    title: str
    guaranteed_pct: Decimal
    relaxation_s: int
    warn_after_s: int
    damages_pct_of_fees_per_pct: Decimal
    incentive_pct_of_fees_per_pct: Decimal
    step_mode: str
    # Arrival only: the relaxation is a share of the scheduled trip time, with a ceiling.
    relaxation_pct_of_trip: Decimal = Decimal(0)
    relaxation_max_s: int = 0


@dataclass(frozen=True, slots=True)
class InfractionRule:
    """A fixed amount for each event, for example for overspeeding."""

    infraction_id: str
    clause: str
    title: str
    amount_paise: int
    limit_kmh: float
    min_seconds: int
    capped: bool  # does the cap on infraction charges cover this category?


@dataclass(frozen=True, slots=True)
class DataRule:
    """A fixed share of the fees, deducted when too little of the fleet's data arrived."""

    rule_id: str
    clause: str
    title: str
    guaranteed_pct: Decimal
    deduction_pct_of_fees: Decimal
    window_s: int


@dataclass(frozen=True, slots=True)
class MeasuredRule:
    """An indicator that is measured and shown. The engine takes no money for it yet."""

    rule_id: str
    clause: str
    title: str
    guaranteed_pct: Decimal
    due_after_s: int  # a trip is counted this long after its planned arrival


@dataclass(frozen=True, slots=True)
class Contract:
    contract_id: str
    title: str
    source: str
    fees: Fees
    kpi_damages_cap_pct: Decimal
    incentives_cap_pct: Decimal
    start_punctuality: PunctualityRule
    infractions_cap_pct: Decimal = Decimal(5)
    arrival_punctuality: PunctualityRule | None = None
    overspeed: InfractionRule | None = None
    data_availability: DataRule | None = None
    trip_frequency: MeasuredRule | None = None


def _need(table: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ContractError(f"{where}: '{key}' is missing")
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ContractError(f"{where}: '{key}' has the wrong type")
    return value


def _pct(table: dict[str, Any], key: str, where: str, *, top: int = 100) -> Decimal:
    value = Decimal(str(_need(table, key, (int, float), where)))
    if not Decimal(0) <= value <= Decimal(top):
        raise ContractError(f"{where}: '{key}' must be between 0 and {top}")
    return value


def _positive_int(table: dict[str, Any], key: str, where: str) -> int:
    value: int = _need(table, key, int, where)
    if value <= 0:
        raise ContractError(f"{where}: '{key}' must be more than 0")
    return value


def _arrival(table: object) -> PunctualityRule | None:
    if table is None:
        return None
    if not isinstance(table, dict):
        raise ContractError("kpi arrival_punctuality: must be a table")
    where = "kpi arrival_punctuality"
    step_mode = _need(table, "step_mode", str, where)
    if step_mode not in STEP_MODES:
        raise ContractError(f"{where}: 'step_mode' must be one of {sorted(STEP_MODES)}")
    guaranteed = _pct(table, "guaranteed_pct", where)
    if not Decimal(0) < guaranteed < Decimal(100):
        raise ContractError(f"{where}: 'guaranteed_pct' must be above 0 and below 100")
    return PunctualityRule(
        kpi_id="arrival_punctuality",
        clause=_need(table, "clause", str, where),
        title=_need(table, "title", str, where),
        guaranteed_pct=guaranteed,
        relaxation_s=0,
        warn_after_s=0,
        damages_pct_of_fees_per_pct=_pct(table, "damages_pct_of_fees_per_pct", where),
        incentive_pct_of_fees_per_pct=_pct(table, "incentive_pct_of_fees_per_pct", where),
        step_mode=step_mode,
        relaxation_pct_of_trip=_pct(table, "relaxation_pct_of_trip", where),
        relaxation_max_s=_positive_int(table, "relaxation_max_s", where),
    )


def _overspeed(infractions: object) -> InfractionRule | None:
    if not isinstance(infractions, list):
        raise ContractError("contract: 'infractions' must be a list")
    for table in infractions:
        if not isinstance(table, dict) or table.get("id") != "overspeed":
            continue
        where = "infraction overspeed"
        limit = float(_need(table, "limit_kmh", (int, float), where))
        if not 5.0 <= limit <= 150.0:
            raise ContractError(f"{where}: 'limit_kmh' must be between 5 and 150")
        capped = table.get("capped")
        if not isinstance(capped, bool):
            raise ContractError(f"{where}: 'capped' must be true or false")
        return InfractionRule(
            infraction_id="overspeed",
            clause=_need(table, "clause", str, where),
            title=_need(table, "title", str, where),
            amount_paise=_positive_int(table, "amount_paise", where),
            limit_kmh=limit,
            min_seconds=_positive_int(table, "min_seconds", where),
            capped=capped,
        )
    return None


def _data_availability(deductibles: object) -> DataRule | None:
    if not isinstance(deductibles, list):
        raise ContractError("contract: 'deductibles' must be a list")
    for table in deductibles:
        if not isinstance(table, dict) or table.get("id") != "data_availability":
            continue
        where = "deductible data_availability"
        window_s = _positive_int(table, "window_s", where)
        if window_s % 60:
            raise ContractError(f"{where}: 'window_s' must be a whole number of minutes")
        guaranteed = _pct(table, "guaranteed_pct", where)
        if not Decimal(0) < guaranteed < Decimal(100):
            raise ContractError(f"{where}: 'guaranteed_pct' must be above 0 and below 100")
        return DataRule(
            rule_id="data_availability",
            clause=_need(table, "clause", str, where),
            title=_need(table, "title", str, where),
            guaranteed_pct=guaranteed,
            deduction_pct_of_fees=_pct(table, "deduction_pct_of_fees", where),
            window_s=window_s,
        )
    return None


def _trip_frequency(measured: object) -> MeasuredRule | None:
    if not isinstance(measured, list):
        raise ContractError("contract: 'measured' must be a list")
    for table in measured:
        if not isinstance(table, dict) or table.get("id") != "trip_frequency":
            continue
        where = "measured trip_frequency"
        guaranteed = _pct(table, "guaranteed_pct", where)
        if not Decimal(0) < guaranteed < Decimal(100):
            raise ContractError(f"{where}: 'guaranteed_pct' must be above 0 and below 100")
        return MeasuredRule(
            rule_id="trip_frequency",
            clause=_need(table, "clause", str, where),
            title=_need(table, "title", str, where),
            guaranteed_pct=guaranteed,
            due_after_s=_positive_int(table, "due_after_s", where),
        )
    return None


def parse_contract(data: dict[str, Any]) -> Contract:
    fees_table = _need(data, "fees", dict, "contract")
    caps_table = _need(data, "caps", dict, "contract")
    kpis = _need(data, "kpis", list, "contract")
    by_id = {k.get("id"): k for k in kpis if isinstance(k, dict)}
    if "start_punctuality" not in by_id:
        raise ContractError("contract: no kpi with id 'start_punctuality'")
    sp = by_id["start_punctuality"]
    where = "kpi start_punctuality"

    relaxation_s = _positive_int(sp, "relaxation_s", where)
    warn_after_s = _positive_int(sp, "warn_after_s", where)
    if warn_after_s >= relaxation_s:
        raise ContractError(f"{where}: 'warn_after_s' must be less than 'relaxation_s'")
    step_mode = _need(sp, "step_mode", str, where)
    if step_mode not in STEP_MODES:
        raise ContractError(f"{where}: 'step_mode' must be one of {sorted(STEP_MODES)}")
    guaranteed = _pct(sp, "guaranteed_pct", where)
    if not Decimal(0) < guaranteed < Decimal(100):
        raise ContractError(f"{where}: 'guaranteed_pct' must be above 0 and below 100")

    return Contract(
        contract_id=_need(data, "id", str, "contract"),
        title=_need(data, "title", str, "contract"),
        source=_need(data, "source", str, "contract"),
        fees=Fees(
            rate_paise_per_km=_positive_int(fees_table, "rate_paise_per_km", "fees"),
            assured_km_per_bus_month=_positive_int(fees_table, "assured_km_per_bus_month", "fees"),
        ),
        kpi_damages_cap_pct=_pct(caps_table, "kpi_damages_pct", "caps"),
        incentives_cap_pct=_pct(caps_table, "incentives_pct", "caps"),
        start_punctuality=PunctualityRule(
            kpi_id="start_punctuality",
            clause=_need(sp, "clause", str, where),
            title=_need(sp, "title", str, where),
            guaranteed_pct=guaranteed,
            relaxation_s=relaxation_s,
            warn_after_s=warn_after_s,
            damages_pct_of_fees_per_pct=_pct(sp, "damages_pct_of_fees_per_pct", where),
            incentive_pct_of_fees_per_pct=_pct(sp, "incentive_pct_of_fees_per_pct", where),
            step_mode=step_mode,
        ),
        infractions_cap_pct=_pct(caps_table, "infractions_pct", "caps"),
        overspeed=_overspeed(data.get("infractions", [])),
        arrival_punctuality=_arrival(by_id.get("arrival_punctuality")),
        data_availability=_data_availability(data.get("deductibles", [])),
        trip_frequency=_trip_frequency(data.get("measured", [])),
    )


def load_contract(path: str | Path) -> Contract:
    with Path(path).open("rb") as handle:
        return parse_contract(tomllib.load(handle))
