import json
import time
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlencode
lazy from collections.abc import Callable

if TYPE_CHECKING:
    from integration.cluster import Cluster

PROMETHEUS_IMAGE = (
    "docker.io/prom/prometheus:v3.17.0"
    "@sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c"
)
LONGEST_WAIT_SECONDS = 150


class Alert(NamedTuple):
    name: str
    measurement: str = ""


def wait_until(is_done: Callable[[], object]) -> None:
    deadline = time.monotonic() + LONGEST_WAIT_SECONDS
    while not is_done():
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(2)


def ask(cluster: Cluster, name: str, address: str, *options: str) -> dict[str, Any]:
    get = ("wget", "-q", "-O", "-", *options, f"http://127.0.0.1:{address}")
    return json.loads(cluster.kubectl("exec", f"deployment/{name}", "--", *get))


def values_now(cluster: Cluster, expr: str) -> list[dict[str, Any]]:
    query = urlencode({"query": expr})
    answer = ask(cluster, "prometheus", f"9090/api/v1/query?{query}")
    return answer["data"]["result"]


def panels_showing(cluster: Cluster, metric: str) -> list[str]:
    answer = ask(cluster, "grafana", "3000/api/dashboards/uid/platform")
    return [
        panel["title"]
        for panel in answer["dashboard"]["panels"]
        for target in panel["targets"]
        if metric in target["expr"] and values_now(cluster, target["expr"])
    ]


def targets_read(cluster: Cluster) -> list[tuple[str, str]]:
    found = [sample["metric"] for sample in values_now(cluster, "up == 1")]
    return sorted((target["job"], target["instance"]) for target in found)


def firing(cluster: Cluster) -> set[Alert]:
    answer = ask(cluster, "prometheus", "9090/api/v1/alerts")
    return {
        Alert(alert["labels"]["alertname"], alert["labels"].get("measurement", ""))
        for alert in answer["data"]["alerts"]
        if alert["state"] == "firing"
    }


def queries_without_data(cluster: Cluster) -> list[str]:
    answer = ask(cluster, "grafana", "3000/api/dashboards/uid/platform")
    return [
        f"{panel['title']}: {target['expr']}"
        for panel in answer["dashboard"]["panels"]
        for target in panel["targets"]
        if not has_data(cluster, target | {"datasource": panel["datasource"]})
    ]


def has_data(cluster: Cluster, query: dict[str, Any]) -> bool:
    asked = query | {"range": True, "intervalMs": 10_000, "maxDataPoints": 200}
    body = json.dumps({"from": "now-10m", "to": "now", "queries": [asked]})
    options = ("--header=Content-Type: application/json", f"--post-data={body}")
    answer = ask(cluster, "grafana", "3000/api/ds/query", *options)
    frames = answer["results"][query["refId"]]["frames"]
    values = [frame["data"]["values"][1] for frame in frames if frame["data"]["values"]]
    return any(value is not None for each in values for value in each)
