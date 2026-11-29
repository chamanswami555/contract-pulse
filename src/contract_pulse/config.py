"""Settings of a running stage, read from environment variables.

Nothing here has a secret default, and no address or password lives in the
code. A stage refuses to start with a setting that is missing or wrong.

Every topic and every consumer group must start with the workspace prefix
and an underscore (for the prefix `team`: `team_...`). That is the access
rule of the shared cluster, so it is checked here, before the first message
is read or written.

`CP_RUN` names one run of the demo. A new value gives a fresh set of topics,
so an old run can never mix into a new one.
"""

from __future__ import annotations

import calendar
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("simulator", "gate", "trips", "engine", "dashboard")
STAGE_ROLES = ("gate", "trips", "engine")
SECURITY_PROTOCOLS = ("PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL")
SASL_MECHANISMS = ("PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512")
PLACEHOLDERS = frozenset({"", "changeme", "change-me", "password", "secret", "todo", "xxx"})

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,200}$")
_RUN = re.compile(r"^[a-z0-9]{1,12}$")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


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
    control: str

    def all(self) -> tuple[str, ...]:
        return (
            self.raw,
            self.clean,
            self.rejected,
            self.trip_events,
            self.money_state,
            self.money_ledger,
            self.alerts,
            self.control,
        )


@dataclass(frozen=True, slots=True)
class Settings:
    role: str
    prefix: str
    run: str
    topics: Topics
    group: str
    contract_path: str
    scenario_path: str
    sim_start: str
    sim_speed: float
    sim_epoch_s: float | None  # real start of the run
    http_port: int
    control_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class KafkaSettings:
    bootstrap_servers: str
    security_protocol: str
    sasl_mechanism: str
    username: str
    password: str = field(repr=False)

    def client_config(self) -> dict[str, str | int | float | bool]:
        """Settings in the names the Kafka client library expects."""
        config: dict[str, str | int | float | bool] = {
            "bootstrap.servers": self.bootstrap_servers,
            "security.protocol": self.security_protocol,
        }
        if self.security_protocol.startswith("SASL"):
            config["sasl.mechanism"] = self.sasl_mechanism
            config["sasl.username"] = self.username
            config["sasl.password"] = self.password
        return config


def _name(value: str, what: str) -> str:
    if not _NAME.match(value):
        raise ConfigError(f"{what} '{value}' may hold only a-z, 0-9, '.', '_' and '-'")
    return value


def load_settings(env: Mapping[str, str]) -> Settings:
    role = env.get("CP_ROLE", "")
    if role not in ROLES:
        raise ConfigError(f"CP_ROLE must be one of {', '.join(ROLES)}")
    if not env.get("CP_PREFIX"):
        raise ConfigError("CP_PREFIX is missing: set it to the workspace prefix")
    prefix = _name(env["CP_PREFIX"], "CP_PREFIX")
    run = env.get("CP_RUN", "r1")
    if not _RUN.match(run):
        raise ConfigError("CP_RUN may hold only a-z and 0-9, 12 characters at most")
    base = f"{prefix}_cp_{run}"

    def name(variable: str, default_tail: str) -> str:
        value = _name(env.get(variable, f"{base}_{default_tail}"), variable)
        if not value.startswith(f"{prefix}_"):
            raise ConfigError(f"{variable} '{value}' does not start with '{prefix}_'")
        return value

    topics = Topics(
        raw=name("CP_TOPIC_RAW", "telemetry_raw"),
        clean=name("CP_TOPIC_CLEAN", "telemetry_clean"),
        rejected=name("CP_TOPIC_REJECTED", "telemetry_rejected"),
        trip_events=name("CP_TOPIC_TRIP_EVENTS", "trip_events"),
        money_state=name("CP_TOPIC_MONEY_STATE", "money_state"),
        money_ledger=name("CP_TOPIC_MONEY_LEDGER", "money_ledger"),
        alerts=name("CP_TOPIC_ALERTS", "alerts"),
        control=name("CP_TOPIC_CONTROL", "control"),
    )
    if len(set(topics.all())) != len(topics.all()):
        raise ConfigError("two topic settings name the same topic")

    try:
        speed = float(env.get("CP_SIM_SPEED", "1"))
    except ValueError:
        raise ConfigError("CP_SIM_SPEED is not a number") from None
    if not 0.1 <= speed <= 600:
        raise ConfigError("CP_SIM_SPEED must be between 0.1 and 600")
    sim_start = env.get("CP_SIM_START", "05:55")
    if not _CLOCK.match(sim_start):
        raise ConfigError("CP_SIM_START is not HH:MM")
    sim_epoch_s: float | None = None
    epoch_text = env.get("CP_SIM_EPOCH", "").strip()
    if epoch_text:
        try:
            sim_epoch_s = float(calendar.timegm(time.strptime(epoch_text, "%Y-%m-%dT%H:%M:%SZ")))
        except ValueError:
            raise ConfigError("CP_SIM_EPOCH is not a UTC time like 2026-11-28T03:30:00Z") from None
    try:
        port = int(env.get("CP_HTTP_PORT", "8080"))
    except ValueError:
        raise ConfigError("CP_HTTP_PORT is not a number") from None
    if not 1024 <= port <= 65535:
        raise ConfigError("CP_HTTP_PORT must be between 1024 and 65535")
    # The token that allows a fault to be put into the demo. Empty means: not allowed.
    token = env.get("CP_CONTROL_TOKEN", "")
    if token and (len(token) < 16 or token.strip().lower() in PLACEHOLDERS):
        raise ConfigError("CP_CONTROL_TOKEN must have 16 characters or more")

    return Settings(
        role=role,
        prefix=prefix,
        run=run,
        topics=topics,
        group=name("CP_GROUP", role),
        contract_path=env.get("CP_CONTRACT", "contracts/ebus-gcc.toml"),
        scenario_path=env.get("CP_SCENARIO", "scenarios/demo-depot.toml"),
        sim_start=sim_start,
        sim_speed=speed,
        sim_epoch_s=sim_epoch_s,
        http_port=port,
        control_token=token,
    )


def required_topics(role: str, topics: Topics) -> tuple[str, ...]:
    """The topics a role cannot work without. The control topic is never one:
    without it the pipeline runs, and only the demo faults are switched off."""
    by_role = {
        "simulator": (topics.raw,),
        "gate": (topics.raw, topics.clean, topics.rejected),
        "trips": (topics.clean, topics.trip_events),
        "engine": (topics.trip_events, topics.money_state, topics.money_ledger, topics.alerts),
        "dashboard": (
            topics.clean,
            topics.rejected,
            topics.trip_events,
            topics.money_state,
            topics.money_ledger,
            topics.alerts,
        ),
    }
    return by_role[role]


def load_env_file(path: str | Path) -> dict[str, str]:
    """Read `KEY=VALUE` lines from a file.

    The value is everything after the first `=`, taken as it is: no quotes,
    no variables, nothing is run. Blank lines and lines that start with `#`
    are skipped.
    """
    values: dict[str, str] = {}
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        key, separator, value = text.partition("=")
        if not separator or not re.match(r"^[A-Z][A-Z0-9_]*$", key):
            raise ConfigError(f"{path}: line {number} is not KEY=VALUE")
        values[key] = value
    return values


def load_kafka_settings(env: Mapping[str, str]) -> KafkaSettings:
    """Broker address and sign-in. Refuses a missing or placeholder secret."""
    bootstrap = env.get("KAFKA_BOOTSTRAP_SERVERS", "").strip()
    if not bootstrap:
        raise ConfigError("KAFKA_BOOTSTRAP_SERVERS is missing")
    protocol = env.get("KAFKA_SECURITY_PROTOCOL", "SASL_PLAINTEXT")
    if protocol not in SECURITY_PROTOCOLS:
        raise ConfigError(f"KAFKA_SECURITY_PROTOCOL must be one of {', '.join(SECURITY_PROTOCOLS)}")
    mechanism = env.get("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512")
    username = env.get("KAFKA_SASL_USERNAME", "")
    password = env.get("KAFKA_SASL_PASSWORD", "")
    if protocol.startswith("SASL"):
        if mechanism not in SASL_MECHANISMS:
            raise ConfigError(f"KAFKA_SASL_MECHANISM must be one of {', '.join(SASL_MECHANISMS)}")
        if not username:
            raise ConfigError("KAFKA_SASL_USERNAME is missing")
        if password.strip().lower() in PLACEHOLDERS or password.startswith("<"):
            raise ConfigError("KAFKA_SASL_PASSWORD is missing or is a placeholder")
    return KafkaSettings(
        bootstrap_servers=bootstrap,
        security_protocol=protocol,
        sasl_mechanism=mechanism,
        username=username,
        password=password,
    )
