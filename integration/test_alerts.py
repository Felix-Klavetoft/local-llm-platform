from pathlib import Path

from integration.cluster import CHART
from integration.monitoring import PROMETHEUS_IMAGE
from integration.parts import podman

ALERTS = Path(CHART) / "monitoring" / "alerts.yaml"
CASES = Path(__file__).parent / "alert_cases.yaml"


def test_each_alert_goes_off_and_clears() -> None:
    answer = podman(
        "run",
        "--rm",
        "--network=none",
        f"--volume={ALERTS}:/rules/alerts.yaml:ro",
        f"--volume={CASES}:/rules/cases.yaml:ro",
        "--entrypoint=promtool",
        PROMETHEUS_IMAGE,
        "test",
        "rules",
        "/rules/cases.yaml",
    )

    assert "SUCCESS" in answer
