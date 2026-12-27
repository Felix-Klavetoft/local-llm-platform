import os
import sys
lazy from pathlib import Path

import pytest

from integration.parts import Finished, run

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs on Linux")

SCRIPT = "scripts/deploy.sh"
IMAGE = "ghcr.io/made-up/gateway"
GIT_WITH_ANOTHER_RUN_JUST_BEFORE_THE_FIRST_PUSH = """#!/bin/sh
PATH=${PATH#*:}
if [ "$1" = push ] && mkdir "$GIT_DIR/raced" 2>/dev/null; then
    git --git-dir="$OTHER" push --quiet origin origin/deploy:refs/heads/deploy
fi
exec git "$@"
"""


def git(folder: Path, *arguments: str) -> str:
    done = run(
        "git",
        "-C",
        str(folder),
        "-c",
        "user.name=Made Up",
        "-c",
        "user.email=made-up@example.com",
        *arguments,
        GIT_CONFIG_GLOBAL="/dev/null",
    )
    assert done.code == 0, done.err
    return done.out.strip()


def image(commit: str, digit: str = "a") -> str:
    return f"{IMAGE}:{commit}@sha256:{digit * 64}"


class Repository:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.work = folder / "work"
        git(folder, "init", "--quiet", "--bare", "--initial-branch=main", "origin")
        git(folder, "clone", "--quiet", "origin", "work")

    def merge(self, replicas: int) -> str:
        chart = self.work / "chart"
        chart.mkdir(exist_ok=True)
        (chart / "values.yaml").write_text(f"replicas: {replicas}\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "--quiet", "--message", f"use {replicas}")
        git(self.work, "push", "--quiet", "origin", "HEAD:main")
        return git(self.work, "rev-parse", "HEAD")

    def clone(self, name: str) -> Path:
        git(self.folder, "clone", "--quiet", "origin", name)
        return self.folder / name

    def deploy(
        self,
        *arguments: str,
        clone: Path | None = None,
        **variables: str,
    ) -> Finished:
        folder = clone or self.work
        return run(
            SCRIPT,
            *arguments,
            GIT_DIR=str(folder / ".git"),
            GIT_CONFIG_GLOBAL="/dev/null",
            **variables,
        )

    def is_due(self, commit: str) -> str:
        return self.deploy("is-due", commit).out.strip()

    def deployed(self, path: str) -> str:
        return git(self.folder / "origin", "show", f"deploy:{path}")

    def history(self) -> list[str]:
        origin = self.folder / "origin"
        return git(origin, "log", "--format=%s by %an", "deploy").splitlines()


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path)


def test_deploy_holds_the_chart_and_the_image_of_the_newest_commit(
    repository: Repository,
) -> None:
    first = repository.merge(1)
    assert repository.is_due(first) == "true"
    assert repository.deploy("write", first, image(first)).code == 0
    second = repository.merge(2)

    assert repository.deploy("write", second, image(second)).code == 0

    assert repository.deployed("chart/values.yaml") == "replicas: 2"
    assert repository.deployed("image.yaml") == f"gateway:\n  image: {image(second)}"
    assert repository.history() == [
        f"deploy {second} by Made Up",
        f"deploy {first} by Made Up",
    ]


def test_an_older_run_and_a_run_started_again_leave_deploy_as_it_is(
    repository: Repository,
) -> None:
    older = repository.merge(1)
    newer = repository.merge(2)
    assert repository.deploy("write", newer, image(newer)).code == 0

    for commit in (older, newer):
        assert repository.is_due(commit) == "false"
        assert repository.deploy("write", commit, image(commit, "b")).code == 0

    assert repository.deployed("image.yaml") == f"gateway:\n  image: {image(newer)}"
    assert len(repository.history()) == 1


@pytest.mark.parametrize("other_is_newer", [True, False])
def test_the_newest_commit_wins_when_two_runs_write_at_the_same_time(
    repository: Repository,
    *,
    other_is_newer: bool,
) -> None:
    older = repository.merge(1)
    ours = repository.clone("ours")
    newer = repository.merge(2)
    mine, others = (older, newer) if other_is_newer else (newer, older)
    other = repository.clone("other")
    assert repository.deploy("write", others, image(others), clone=other).code == 0
    git(other, "fetch", "--quiet")
    git(repository.folder / "origin", "branch", "--delete", "--force", "deploy")
    programs = repository.folder / "programs"
    programs.mkdir()
    (programs / "git").write_text(GIT_WITH_ANOTHER_RUN_JUST_BEFORE_THE_FIRST_PUSH)
    (programs / "git").chmod(0o755)

    written = repository.deploy(
        "write",
        mine,
        image(mine),
        clone=ours,
        OTHER=str(other / ".git"),
        PATH=f"{programs}{os.pathsep}{os.environ['PATH']}",
    )

    assert written.code == 0, written.err
    assert (ours / ".git" / "raced").exists()
    assert repository.deployed("image.yaml") == f"gateway:\n  image: {image(newer)}"
    assert len(repository.history()) == (1 if other_is_newer else 2)


def test_a_commit_that_does_not_follow_the_deployed_one_is_refused(
    repository: Repository,
) -> None:
    repository.merge(1)
    side = repository.clone("side")
    deployed = repository.merge(2)
    assert repository.deploy("write", deployed, image(deployed)).code == 0
    git(side, "commit", "--quiet", "--allow-empty", "--message", "not on main")
    stray = git(side, "rev-parse", "HEAD")

    refused = repository.deploy("write", stray, image(stray), clone=side)

    assert refused.code == 1
    assert repository.deployed("image.yaml") == f"gateway:\n  image: {image(deployed)}"


def test_only_a_commit_from_before_the_deployed_one_is_replaced(
    repository: Repository,
) -> None:
    older = repository.merge(1)
    side = repository.clone("side")
    deployed = repository.merge(2)
    newer = repository.merge(3)
    git(side, "commit", "--quiet", "--allow-empty", "--message", "not on main")
    stray = git(side, "rev-parse", "HEAD")
    git(side, "push", "--quiet", "origin", "HEAD:side")
    assert repository.deploy("write", deployed, image(deployed)).code == 0

    replaced = repository.deploy("replaced", newer, deployed, stray, older)

    assert replaced.code == 0, replaced.err
    assert replaced.out.split() == [older]


def test_an_image_of_another_commit_is_refused(repository: Repository) -> None:
    older = repository.merge(1)
    newer = repository.merge(2)

    refused = repository.deploy("write", newer, image(older))

    assert refused.code == 64
    assert repository.is_due(newer) == "true"


def test_a_push_that_is_refused_every_time_is_explained_once(
    repository: Repository,
) -> None:
    commit = repository.merge(1)
    hook = repository.folder / "origin" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho made-up rule >&2\nexit 1\n")
    hook.chmod(0o755)

    refused = repository.deploy("write", commit, image(commit))

    assert refused.code == 1
    assert refused.err.startswith("The push to deploy failed five times")
    assert refused.err.count("made-up rule") == 1
