import json
import os
import subprocess
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from integration.cluster import (
    CHART,
    CONTAINER_LIMITS,
    POD_LIMITS,
    ROOT,
    network_policy,
)
from integration.monitoring import wait_until

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from integration.cluster import Cluster

ARGOCD = "--namespace=argocd"
REPO_SERVER = {"app.kubernetes.io/name": "argocd-repo-server"}
GIT = {"app": "git"}
GIT_PORT = 9418
LONGEST_FOLLOW_SECONDS = 1200
GIT_URL = f"git://git:{GIT_PORT}/deploy"
SERVE = "mkdir /srv/deploy && exec git daemon --export-all --base-path=/srv"
COMMIT = """
cd /srv/deploy
printf %s "$0" >image.yaml
git init --quiet --initial-branch=deploy
git add --all
git -c user.name=made-up -c user.email=made-up commit --quiet --message=deploy
git rev-parse HEAD
"""
FAKE_GH = """#!/bin/sh
echo "$*" >>"$GH_CALLS"
case "$*" in
*--paginate*) echo 17 ;;
*read_only=true*) echo true ;;
esac
"""

SAYS_THAT_THE_REPOSITORY_IS_PRIVATE = "#!/bin/sh\nprintf 401\n"


def git_server(image: str) -> str:
    container = {
        "name": "git",
        "image": image,
        "command": ["sh", "-c", SERVE],
        "env": [{"name": "HOME", "value": "/srv"}],
        "securityContext": CONTAINER_LIMITS,
        "volumeMounts": [{"name": "files", "mountPath": "/srv"}],
    }
    files: dict[str, Any] = {"name": "files", "emptyDir": {}}
    pod = {
        "terminationGracePeriodSeconds": 0,
        "securityContext": POD_LIMITS,
        "containers": [container],
        "volumes": [files],
    }
    ports = [{"port": GIT_PORT}]
    metadata = {"name": "git", "labels": GIT}
    server = {"podSelector": {"matchLabels": GIT}}
    reader = {"podSelector": {"matchLabels": REPO_SERVER}}
    items: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": pod},
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": metadata,
            "spec": {"selector": GIT, "ports": ports},
        },
        network_policy("git", GIT, ingress=[{"from": [reader], "ports": ports}]),
        network_policy(
            "repo-server-to-git",
            REPO_SERVER,
            egress=[{"to": [server], "ports": ports}],
        ),
    ]
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})


class Deploy:
    def __init__(self, cluster: Cluster) -> None:
        self.cluster = cluster

    def serve(self) -> None:
        [container] = self.cluster.read(
            ARGOCD,
            "deployment/argocd-repo-server",
        )["spec"]["template"]["spec"]["containers"]
        self.cluster.apply(git_server(container["image"]), ARGOCD)
        ready = ("wait", ARGOCD, "--for=condition=Ready", "pod/git", "--timeout=60s")
        self.cluster.kubectl(*ready)
        self.cluster.kubectl("cp", CHART, "argocd/git:/srv/deploy/chart")

    def follow_it(self) -> None:
        project = {"spec": {"sourceRepos": [GIT_URL]}}
        application = {"spec": {"source": {"repoURL": GIT_URL}}}
        for name, change in (("appproject", project), ("application", application)):
            patch = ("--type=merge", f"--patch={json.dumps(change)}")
            self.cluster.kubectl("patch", ARGOCD, name, "platform", *patch)

    def merge(self, **changes: dict[str, Any]) -> str:
        gateway = {"image": self.cluster.image()} | changes.pop("gateway", {})
        values = json.dumps({"gateway": gateway} | changes)
        shell = ("exec", ARGOCD, "git", "--", "sh", "-ec", COMMIT, values)
        return self.cluster.kubectl(*shell).strip()

    def status(self) -> dict[str, Any]:
        return self.cluster.read(ARGOCD, "application", "platform").get("status", {})

    def is_rolled_out(self, revision: str) -> bool:
        status = self.status()
        sync = status.get("sync", {})
        return (
            sync.get("revision") == revision
            and sync.get("status") == "Synced"
            and status.get("health", {}).get("status") == "Healthy"
        )

    def wait_for(self, revision: str) -> None:
        wait_until(lambda: self.is_rolled_out(revision))


@contextmanager
def following(cluster: Cluster, folder: Path) -> Generator[subprocess.Popen[bytes]]:
    programs = folder / "programs"
    programs.mkdir()
    fakes = {"gh": FAKE_GH, "curl": SAYS_THAT_THE_REPOSITORY_IS_PRIVATE}
    for name, script in fakes.items():
        (programs / name).write_text(script)
        (programs / name).chmod(0o755)
    cluster.variables |= {
        "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
        "GH_CALLS": str(folder / "calls"),
    }
    log = folder / "follow.log"
    with (
        log.open("w") as output,
        subprocess.Popen(
            ["/usr/bin/env", "bash", "scripts/cluster.sh", "follow"],
            cwd=ROOT,
            env=os.environ | cluster.variables,
            stdout=output,
            stderr=output,
        ) as process,
    ):
        try:
            deadline = time.monotonic() + LONGEST_FOLLOW_SECONDS
            while "Argo CD follows" not in log.read_text():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(log.read_text())
                time.sleep(2)
            yield process
        finally:
            process.terminate()
