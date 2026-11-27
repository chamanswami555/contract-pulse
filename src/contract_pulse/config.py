"""Settings of a running stage, read from environment variables.

Nothing here has a secret default, and no address or password lives in the
code. A stage refuses to start with a setting that is missing or wrong.

Every topic and every consumer group must start with the workspace prefix
(`CP_PREFIX`). That is a rule of the shared cluster, so it is checked here,
before the first message is read or written.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

ROLES = ("simulator", "gate", "trips", "engine")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,200}$")


class ConfigError(ValueError):
    """A setting is missing or not allowed."""


@dataclass(frozen=True, slots=True)
class Topics:
    raw: str
    clean: str
    rejected: str
    trip_events: str
    money_state: str
    money_ledger: str
    alerts: str

    def all(self) -> tuple[str, ...]:
        return (
            self.raw,
            self.clean,
            self.rejected,
            self.trip_events,
            self.money_state,
            self.money_ledger,
            self.alerts,
        )


@dataclass(frozen=True, slots=True)
class Settings:
    role: str
    prefix: str
    topics: Topics
    group: str
    contract_path: str
    scenario_path: str
    sim_start: str
    sim_speed: float


def _name(value: str, what: str) -> str:
    if not _NAME.match(value):
        raise ConfigError(f"{what} '{value}' may hold only a-z, 0-9, '.', '_' and '-'")
    return value


def load_settings(env: Mapping[str, str]) -> Settings:
    role = env.get("CP_ROLE", "")
    if role not in ROLES:
        raise ConfigError(f"CP_ROLE must be one of {', '.join(ROLES)}")
    prefix = _name(env.get("CP_PREFIX", ""), "CP_PREFIX") if env.get("CP_PREFIX") else ""
    if not prefix:
        raise ConfigError("CP_PREFIX is missing: set it to the workspace prefix")

    def topic(variable: str, default_tail: str) -> str:
        value = _name(env.get(variable, f"{prefix}.{default_tail}"), variable)
        if not value.startswith((f"{prefix}.", f"{prefix}-", f"{prefix}_")):
            raise ConfigError(f"{variable} '{value}' does not start with the prefix '{prefix}'")
        return value

    topics = Topics(
        raw=topic("CP_TOPIC_RAW", "telemetry.raw"),
        clean=topic("CP_TOPIC_CLEAN", "telemetry.clean"),
        rejected=topic("CP_TOPIC_REJECTED", "telemetry.rejected"),
        trip_events=topic("CP_TOPIC_TRIP_EVENTS", "trip.events"),
        money_state=topic("CP_TOPIC_MONEY_STATE", "money.state"),
        money_ledger=topic("CP_TOPIC_MONEY_LEDGER", "money.ledger"),
        alerts=topic("CP_TOPIC_ALERTS", "alerts"),
    )
    if len(set(topics.all())) != len(topics.all()):
        raise ConfigError("two topic settings name the same topic")

    group = topic("CP_GROUP", f"{role}")
    try:
        speed = float(env.get("CP_SIM_SPEED", "1"))
    except ValueError:
        raise ConfigError("CP_SIM_SPEED is not a number") from None
    if not 0.1 <= speed <= 600:
        raise ConfigError("CP_SIM_SPEED must be between 0.1 and 600")
    sim_start = env.get("CP_SIM_START", "05:55")
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", sim_start):
        raise ConfigError("CP_SIM_START is not HH:MM")

    return Settings(
        role=role,
        prefix=prefix,
        topics=topics,
        group=group,
        contract_path=env.get("CP_CONTRACT", "contracts/ebus-gcc.toml"),
        scenario_path=env.get("CP_SCENARIO", "scenarios/demo-depot.toml"),
        sim_start=sim_start,
        sim_speed=speed,
    )
