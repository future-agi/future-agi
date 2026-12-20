"""The scale run's budgets, read from budgets.json (the ceilings live in that file, not here)."""

import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
SCHEMA = "scale-budgets/1"
REQUIRED = (
    "min_samples",
    "latency_p95_ms",
    "fairness_max_ratio",
    "errors",
    "work",
    "drain",
    "resources",
    "regression",
    "baseline",
    "probes",
)


def load(path=None):
    path = pathlib.Path(path) if path else HERE / "budgets.json"
    budgets = json.loads(path.read_text())
    if budgets.get("schema") != SCHEMA:
        raise ValueError(f"{path.name}: schema must be {SCHEMA}")
    missing = [key for key in REQUIRED if key not in budgets]
    if missing:
        raise ValueError(f"{path.name}: missing {', '.join(missing)}")
    return budgets
