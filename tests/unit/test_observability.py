"""The Grafana dashboard only asks for metrics that the service exports."""

import json
import re
from pathlib import Path

from payflow.core.metrics import REGISTRY

DASHBOARD = Path(__file__).parents[2] / "docker" / "grafana" / "dashboards" / "payflow.json"
METRIC = re.compile(r"\b[a-z_]+(?:_total|_bucket|_minor|_events)\b")


def test_dashboard_metrics_exist() -> None:
    panels = json.loads(DASHBOARD.read_text())["panels"]
    used = {
        name
        for panel in panels
        for target in panel["targets"]
        for name in METRIC.findall(target["expr"])
    }
    exported = {family.name for family in REGISTRY.collect()}

    assert len(used) == 6
    for name in used:
        assert name.removesuffix("_total").removesuffix("_bucket") in exported, name
