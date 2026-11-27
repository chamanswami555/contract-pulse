"""The variables file for the platform must match what the code reads."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from contract_pulse.config import ROLES, ConfigError, load_kafka_settings, load_settings

FILE = Path(__file__).resolve().parent.parent / "condense" / "variables.json"
TYPES = {"String": str, "Integer": int, "Float": float, "Boolean": bool, "Password": str}


def variables() -> list[dict[str, object]]:
    loaded = json.loads(FILE.read_text(encoding="utf-8"))
    assert isinstance(loaded, list)
    return loaded


def defaults() -> dict[str, str]:
    return {str(v["env_name"]): str(v["default_value"]) for v in variables()}


def test_every_variable_is_well_formed() -> None:
    names = [v["env_name"] for v in variables()]
    assert len(names) == len(set(names))
    for variable in variables():
        assert set(variable) == {
            "env_name", "variable_type", "mandatory", "default_value", "about_variable"
        }  # fmt: skip
        expected = TYPES[str(variable["variable_type"])]
        assert type(variable["default_value"]) is expected
        assert type(variable["mandatory"]) is bool
        assert 0 < len(str(variable["about_variable"])) <= 45  # the platform refuses more


@pytest.mark.parametrize("role", ROLES)
def test_the_defaults_start_every_role(role: str) -> None:
    env = {**defaults(), "CP_ROLE": role}
    settings = load_settings(env)
    assert settings.role == role
    assert settings.topics.raw == "team_cp_r1_telemetry_raw"


def test_the_code_reads_no_variable_that_the_file_lacks() -> None:
    source = (FILE.parent.parent / "src" / "contract_pulse" / "config.py").read_text()
    for name in defaults():
        assert f'"{name}"' in source, f"{name} is in the file and not read by the code"


def test_the_placeholder_password_cannot_start_a_block() -> None:
    with pytest.raises(ConfigError, match="KAFKA_SASL_PASSWORD"):
        load_kafka_settings(defaults())
    assert load_kafka_settings({**defaults(), "KAFKA_SASL_PASSWORD": "a-real-one"}).username
