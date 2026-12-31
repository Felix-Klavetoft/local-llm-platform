import os
import sys
lazy import fcntl
lazy from pathlib import Path

import pytest

from integration import cluster
from integration.cluster import SCRIPT, Cluster
from integration.parts import Finished, run
from tests.fake_model import KEY

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs on macOS")

FAKE_KIND = """echo "$@" >>"$HOME/calls"
[ "$*" != "get clusters" ] || echo config"""
MADE_BY_SOMEBODY_ELSE = "echo /var"
MADE_BY_THE_SCRIPT = "echo '/var /made-by-local-llm-platform '"
DOES_NOT_ANSWER = "echo made-up error >&2; exit 1"
PUBLISHED = f"ghcr.io/made-up/gateway:{'a' * 40}@sha256:{'b' * 64}"
HAS_NO_IMAGE = f"""echo "$@" >>"$HOME/docker-calls"
case "$*" in *inspecti*) exit 1 ;; *) {MADE_BY_THE_SCRIPT} ;; esac"""
ENDS_THE_WATCH = f"""case "$*" in
"kustomize argocd") cat argocd/network.yaml ;;
*managed-fields*) echo '{{"items": []}}' ;;
*"get deployment gateway"*) echo {PUBLISHED} ;;
*"get application platform"*) rm "$HOME"/.local/state/*/*/config.following ;;
*" apply "* | "apply "*) cat >>"$HOME/applied" ;;
esac"""
GETS_THE_MANIFEST_ON_THE_SECOND_TRY = f"""if [ "$*" = "kustomize argocd" ] &&
[ ! -e "$HOME/tried" ]; then
touch "$HOME/tried"
{DOES_NOT_ANSWER}
fi
{ENDS_THE_WATCH}"""
HOLDS_AN_IMAGE = f"""forget() {{ sed -i.old "\\|^$1$|d" "$HOME/images"; }}
case "$*" in
"image ls "*) cat "$HOME/images" ;;
"image rm "*:held) {DOES_NOT_ANSWER} ;;
"image rm "*) forget "$3" ;;
"untag "*) $CAN_UNTAG && forget "$2" ;;
*) {MADE_BY_THE_SCRIPT} ;;
esac"""
FINDS_ONE_KEY = """echo "$@" >>"$HOME/gh-calls"
case "$*" in *--paginate*) echo 17 ;; esac"""


def write_programs(home: Path, **scripts: str) -> Path:
    programs = home / "programs"
    programs.mkdir(exist_ok=True)
    for name, script in scripts.items():
        (programs / name).write_text(f"#!/bin/sh\n{script}\n")
        (programs / name).chmod(0o755)
    return programs


def cluster_command(
    home: Path,
    *arguments: str,
    docker: str = DOES_NOT_ANSWER,
    gh: str = DOES_NOT_ANSWER,
    kubectl: str = "",
    kind: str = FAKE_KIND,
    **variables: str,
) -> Finished:
    programs = write_programs(
        home,
        kind=kind,
        kubectl=kubectl,
        docker=docker,
        gh=gh,
    )
    path = f"{programs}{os.pathsep}{os.environ['PATH']}"
    own = {
        "HOME": str(home),
        "PATH": path,
        "KIND_EXPERIMENTAL_PROVIDER": "docker",
        "SUPERVISOR_KEY": "made-up-too-and-32-characters-long",
    }
    return run(SCRIPT, *arguments, **own | variables)


@pytest.mark.parametrize(
    ("docker", "error"),
    [
        (MADE_BY_SOMEBODY_ELSE, "This script did not make the cluster config"),
        (DOES_NOT_ANSWER, "did not answer whether this script made the cluster config"),
    ],
)
def test_remove_leaves_a_cluster_and_a_login_that_it_may_not_have_made(
    tmp_path: Path,
    docker: str,
    error: str,
) -> None:
    login = tmp_path / ".kube" / "config"
    login.parent.mkdir()
    login.write_text("made-up login")

    refused = cluster_command(
        tmp_path,
        "remove",
        docker=docker,
        CLUSTER_NAME="config",
    )

    assert refused.code == 1
    assert error in refused.err
    assert login.read_text() == "made-up login"
    assert (tmp_path / "calls").read_text() == "get clusters\n"


def test_remove_needs_no_login_and_tries_the_deploy_key_again(tmp_path: Path) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    for name in ("config.kubeconfig", "config.following"):
        (state / name).write_text("made-up\n")
    key, other = state / "config.deploy-key", state / "config-2.deploy-key"
    key.write_text("argocd-config-made-up\n")
    other.write_text("argocd-config-2-made-up\n")

    def remove(gh: str) -> Finished:
        fakes = {"docker": MADE_BY_THE_SCRIPT, "gh": gh}
        return cluster_command(tmp_path, "remove", **fakes, CLUSTER_NAME="config")

    signed_out = remove(DOES_NOT_ANSWER)

    assert signed_out.code == 69
    assert "delete cluster --name config\n" in (tmp_path / "calls").read_text()
    assert "argocd-config-made-up" in signed_out.err
    assert "local-llm-platform/settings/keys" in signed_out.err
    assert set(state.iterdir()) == {key, other}

    removed = remove(FINDS_ONE_KEY)
    assert removed.code == 0
    assert "kept layers" not in removed.err

    listed, deleted = (tmp_path / "gh-calls").read_text().splitlines()
    assert '.title == "argocd-config-made-up"' in listed
    assert "--method DELETE" in deleted
    assert deleted.endswith("local-llm-platform/keys/17")
    assert set(state.iterdir()) == {other}


@pytest.mark.parametrize(
    ("can_untag", "code", "says", "left"),
    [
        (
            "true",
            0,
            "The names of the images are gone, but docker kept layers of them.",
            "",
        ),
        (
            "false",
            1,
            "docker could not remove localhost/config-gateway:held.",
            "localhost/config-gateway:held\n",
        ),
    ],
)
def test_remove_goes_on_when_a_container_still_uses_an_image(
    tmp_path: Path,
    can_untag: str,
    code: int,
    says: str,
    left: str,
) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    (state / "config.kubeconfig").write_text("made-up login")
    names = ("localhost/config-gateway:held", "localhost/config-gateway:latest")
    (tmp_path / "images").write_text("".join(f"{name}\n" for name in names))

    removed = cluster_command(
        tmp_path,
        "remove",
        docker=HOLDS_AN_IMAGE,
        CAN_UNTAG=can_untag,
        CLUSTER_NAME="config",
    )

    assert removed.code == code
    [line] = [line for line in removed.err.splitlines() if "docker" in line]
    assert line.startswith(says)
    assert (tmp_path / "images").read_text() == left
    assert not any(state.iterdir())


def test_follow_reads_a_public_repository_without_a_key_or_a_login(
    tmp_path: Path,
) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    (state / "config.kubeconfig").write_text("made-up login")
    write_programs(tmp_path, curl="printf 200", helm="echo '{}'", sleep="")

    followed = cluster_command(
        tmp_path,
        "follow",
        docker=HAS_NO_IMAGE,
        gh='echo "$@" >>"$HOME/gh-calls"',
        kubectl=ENDS_THE_WATCH,
        CLUSTER_NAME="config",
    )

    assert followed.code == 0, followed.err
    applied = (tmp_path / "applied").read_text()
    assert "repoURL: https://github.com/" in applied
    assert "git@github.com" not in applied
    assert "- port: 443\n" in applied
    assert "- port: 22\n" not in applied
    assert f"crictl pull {PUBLISHED}\n" in (tmp_path / "docker-calls").read_text()
    assert not (tmp_path / "gh-calls").exists()
    assert not (state / "config.deploy-key").exists()


def test_follow_tries_again_when_the_download_of_argo_cd_fails(tmp_path: Path) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    (state / "config.kubeconfig").write_text("made-up login")
    write_programs(tmp_path, curl="printf 200", helm="echo '{}'", sleep="")

    followed = cluster_command(
        tmp_path,
        "follow",
        docker=HAS_NO_IMAGE,
        kubectl=GETS_THE_MANIFEST_ON_THE_SECOND_TRY,
        CLUSTER_NAME="config",
    )

    assert followed.code == 0, followed.err
    assert "made-up error" in followed.err
    assert "kind: NetworkPolicy\n" in (tmp_path / "applied").read_text()


def test_start_says_how_to_keep_the_database_when_the_login_is_lost(
    tmp_path: Path,
) -> None:
    refused = cluster_command(
        tmp_path,
        "start",
        docker=MADE_BY_THE_SCRIPT,
        CLUSTER_NAME="config",
        RELAY_KEY=KEY,
    )

    assert refused.code == 1
    login = tmp_path / ".local/state/local-llm-platform/clusters/config.kubeconfig"
    assert f"kind export kubeconfig --name config --kubeconfig '{login}'" in refused.err


@pytest.mark.parametrize(
    "key",
    ["made up", "made-\N{LATIN SMALL LETTER U WITH DIAERESIS}p", "made-up\n"],
)
def test_start_refuses_a_key_that_the_gateway_cannot_accept(
    tmp_path: Path,
    key: str,
) -> None:
    refused = cluster_command(tmp_path, "start", RELAY_KEY=key)

    assert refused.code == 1
    assert "RELAY_KEY" in refused.err
    assert key.strip() not in refused.err
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    ("given", "taken", "orders_port", "start"),
    [
        (
            {},
            "port 8080 or 8081",
            18081,
            "CLUSTER_PORT=18080 scripts/cluster.sh start",
        ),
        (
            {"CLUSTER_PORT": "18080", "CLUSTER_NAME": "config"},
            "port 18080 or 18081",
            28081,
            "CLUSTER_PORT=28080 CLUSTER_NAME=config scripts/cluster.sh start",
        ),
        (
            {"CLUSTER_PORT": "60000"},
            "port 60000 or 60001",
            50001,
            "CLUSTER_PORT=50000 scripts/cluster.sh start",
        ),
        (
            {"CLUSTER_PORT": "65534"},
            "port 65534 or 65535",
            55535,
            "CLUSTER_PORT=55534 scripts/cluster.sh start",
        ),
        (
            {"CLUSTER_PORT": ""},
            "port 8080 or 8081",
            18081,
            "CLUSTER_PORT=18080 scripts/cluster.sh start",
        ),
    ],
)
def test_start_says_how_to_move_to_free_ports_when_kind_makes_no_cluster(
    tmp_path: Path,
    given: dict[str, str],
    taken: str,
    orders_port: int,
    start: str,
) -> None:
    refused = cluster_command(
        tmp_path,
        "start",
        kind='[ "$1" != create ] || { echo made-up error >&2; exit 1; }',
        RELAY_KEY=KEY,
        **given,
    )

    assert refused.code == 1
    assert "made-up error" in refused.err
    assert taken in refused.err
    commands = [line for line in refused.err.splitlines() if line.startswith("  ")]
    assert commands == [
        "  kill $SUPERVISOR; wait $SUPERVISOR",
        (
            "  PYTHONPATH= uv run python -m local_llm_platform.model_side"
            f" --orders http://127.0.0.1:{orders_port}"
            " > supervisor.log 2>&1 & SUPERVISOR=$!"
        ),
        f"  {start}",
    ]


@pytest.mark.parametrize(
    "port",
    [
        "true",
        "8080a",
        "-1",
        "0",
        "65535",
        "18446744073709559696",
        "08080",
        "0x1f90",
        "8080+1",
        "a[$(touch $HOME/ran)0]",
        " ",
        "8080\n",
    ],
)
def test_start_refuses_a_port_that_is_not_a_plain_number_before_it_makes_anything(
    tmp_path: Path,
    port: str,
) -> None:
    refused = cluster_command(tmp_path, "start", RELAY_KEY=KEY, CLUSTER_PORT=port)

    assert refused.code == 1
    assert refused.err == (
        "CLUSTER_PORT has to be a whole number from 1 to 65534, written with only "
        "digits and without a zero first. The supervisor's orders get the port after "
        "it.\n"
    )
    assert {each.name for each in tmp_path.iterdir()} == {"programs"}


@pytest.mark.parametrize("name", ["RELAY_KEY", "SUPERVISOR_KEY"])
def test_start_refuses_a_key_that_the_supervisor_cannot_accept(
    tmp_path: Path,
    name: str,
) -> None:
    keys = {"RELAY_KEY": KEY, name: "x" * 31}

    refused = cluster_command(tmp_path, "start", **keys)

    assert refused.code == 1
    assert f"{name} has to have at least 32 characters" in refused.err
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    ("ports", "error", "says_remove"),
    [
        (DOES_NOT_ANSWER, "docker did not say which ports the cluster config", False),
        ("true", "The cluster may have stopped", False),
        ("echo '30080/tcp -> 127.0.0.1:8080'", "from before the supervisor", True),
    ],
)
def test_start_says_to_remove_a_cluster_only_when_it_has_no_port_for_orders(
    tmp_path: Path,
    ports: str,
    error: str,
    *,
    says_remove: bool,
) -> None:
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    (state / "config.kubeconfig").write_text("made-up login")

    refused = cluster_command(
        tmp_path,
        "start",
        docker=f'if [ "$1" = port ]; then {ports}; else {MADE_BY_THE_SCRIPT}; fi',
        CLUSTER_NAME="config",
        RELAY_KEY=KEY,
    )

    assert refused.code == 1
    assert error in refused.err
    assert ("cluster.sh remove" in refused.err) is says_remove


def test_a_start_that_is_not_killed_in_time_shows_what_it_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sys.platform != "win32"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cluster, "START_SECONDS", 2)
    state = tmp_path / ".local/state/local-llm-platform/clusters"
    state.mkdir(parents=True)
    another_start = os.open(state, os.O_RDONLY)
    fcntl.flock(another_start, fcntl.LOCK_EX)
    try:
        with pytest.raises(TimeoutError) as failure:
            Cluster("made-up").kill_start(lambda: False)
    finally:
        os.close(another_start)

    assert "This one goes on when it has ended" in str(failure.value)
