from __future__ import annotations

from pathlib import Path

import pytest

from contract_pulse.contract import Contract, load_contract
from contract_pulse.scenario import Scenario, load_scenario

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def contract() -> Contract:
    return load_contract(ROOT / "contracts" / "ebus-gcc.toml")


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return load_scenario(ROOT / "scenarios" / "demo-depot.toml")
