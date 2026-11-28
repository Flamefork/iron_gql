import os
import pty
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import PROJECT_ROOT
from tests.conftest import write_text

PINNED = (PROJECT_ROOT / ".python-version").read_text(encoding="utf-8").strip()

# A stand-in for `docker` that logs each call it gets, one argument per line,
# and answers `docker build --quiet` with an image ID, the way docker does.
FAKE_DOCKER = """\
#!/usr/bin/env bash
echo "$1" >> "$LOGS/docker.log"
printf '%s\\n' "$@" > "$LOGS/docker-$1.args"
if [ "$1" = build ]; then
    echo sha256:image
fi
"""


# A copy of the project's recipes in a tree of its own, run against
# `FAKE_DOCKER` with a git configuration of the test's making.
class Tree:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "tree"
        self.logs = tmp_path / "logs"
        self.home = tmp_path / "home"
        self.git_config = tmp_path / "gitconfig"
        self.root.mkdir()
        for name in ("justfile", ".python-version"):
            shutil.copyfile(PROJECT_ROOT / name, self.root / name)
        write_text(tmp_path / "bin" / "docker", FAKE_DOCKER)
        (tmp_path / "bin" / "docker").chmod(0o755)
        self.logs.mkdir()
        self.home.mkdir()
        self.git_config.touch()
        self.env = {
            **{k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"},
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "LOGS": str(self.logs),
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(self.git_config),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def just(
        self, *args: str, stdin: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["just", "--justfile", str(self.root / "justfile"), *args],
            cwd=self.root,
            env=self.env,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
            cwd=self.root,
            env=self.env,
            check=True,
            capture_output=True,
        )

    def docker_calls(self) -> list[str]:
        log = self.logs / "docker.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def docker_args(self, command: str) -> list[str]:
        return (
            (self.logs / f"docker-{command}.args")
            .read_text(encoding="utf-8")
            .splitlines()
        )

    def container(
        self, *, interactive: bool = False, volumes: tuple[str, ...] = ()
    ) -> list[str]:
        # What every `docker run` of a recipe starts with: standard input
        # attached when it is a terminal, Ctrl-C handed to the command's
        # process group, files written as the host user, the tree mounted, the
        # image just built.
        return [
            "run",
            "--rm",
            *(["--interactive"] if interactive else []),
            "--init",
            "--env",
            "TINI_KILL_PROCESS_GROUP=1",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--volume",
            f"{self.root}:/work",
            *volumes,
            "sha256:image",
        ]


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


@pytest.mark.parametrize(
    ("override", "python"), [((), PINNED), (("python=3.14",), "3.14")]
)
@pytest.mark.parametrize(
    ("recipe", "prefix"),
    [("pytest", ("pytest", "-vv", "--color=yes", "--showlocals")), ("run", ())],
)
def test_a_recipe_runs_in_a_container_built_for_its_python(
    tree: Tree,
    override: tuple[str, ...],
    python: str,
    recipe: str,
    prefix: tuple[str, ...],
) -> None:
    args = ("tests/test_x.py", "-k", "a or b")
    completed = tree.just(*override, recipe, *args)

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_calls() == ["build", "run"]
    assert tree.docker_args("build") == [
        "build",
        "--quiet",
        "--build-arg",
        f"python={python}",
        ".",
    ]
    assert tree.docker_args("run") == [*tree.container(), *prefix, *args]


def test_a_recipe_run_from_a_terminal_attaches_its_input(tree: Tree) -> None:
    # For `just pytest --pdb`, which reads its commands from the terminal.
    primary, secondary = pty.openpty()
    try:
        completed = tree.just("pytest", "--pdb", stdin=secondary)
    finally:
        os.close(primary)
        os.close(secondary)

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_args("run") == [
        *tree.container(interactive=True),
        *("pytest", "-vv", "--color=yes", "--showlocals", "--pdb"),
    ]


@pytest.mark.parametrize(
    ("recipe", "commands"),
    [
        ("lint", "ruff format --check . && ruff check . && basedpyright"),
        ("format", "ruff format . && ruff check . --fix --exit-zero"),
    ],
)
def test_a_recipe_runs_all_its_commands_in_one_container(
    tree: Tree, recipe: str, commands: str
) -> None:
    completed = tree.just(recipe)

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_calls() == ["build", "run"]
    assert tree.docker_args("run") == [*tree.container(), "sh", "-c", commands]


@pytest.mark.parametrize("configured", ["absolute", "relative", "default"])
def test_a_recipe_mounts_the_host_users_global_git_excludes(
    tree: Tree, tmp_path: Path, configured: str
) -> None:
    excludes = tmp_path / "ignore"
    match configured:
        case "absolute":
            tree.git("config", "--global", "core.excludesFile", str(excludes))
        case "relative":
            # Relative to the tree the recipe runs in, as git reads it there.
            tree.git(
                "config",
                "--global",
                "core.excludesFile",
                os.path.relpath(excludes, tree.root),
            )
        case "default":
            excludes = tree.home / ".config" / "git" / "ignore"
        case _:
            msg = f"unknown configuration {configured!r}"
            raise AssertionError(msg)
    write_text(excludes, "*.local\n")

    completed = tree.just("generate-example")

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_args("run") == [
        *tree.container(
            volumes=(
                "--volume",
                f"{excludes.resolve()}:/etc/host-git/git/ignore:ro",
                "--env",
                "XDG_CONFIG_HOME=/etc/host-git",
            )
        ),
        "python",
        "example/generate.py",
    ]


def test_a_recipe_without_global_git_excludes_mounts_none(tree: Tree) -> None:
    completed = tree.just("generate-example")

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_args("run") == [
        *tree.container(),
        "python",
        "example/generate.py",
    ]


def test_a_full_mutation_run_goes_to_the_container_unscoped(tree: Tree) -> None:
    completed = tree.just("mutants")

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_args("run") == [*tree.container(), "just", "_mutate"]


def test_a_scoped_mutation_run_mutates_the_source_files_the_branch_changed(
    tree: Tree,
) -> None:
    # Committed on the branch or not, against `main`; files outside `src/`,
    # files that are not Python and files git does not track are no mutation
    # targets.
    for name in ("runtime.py", "subscription.py", "codegen/ir.py", "py.typed"):
        write_text(tree.root / "src" / "iron_gql" / name, "")
    write_text(tree.root / "tests" / "test_runtime.py", "")
    tree.git("init", "--initial-branch=main")
    tree.git("add", "--all")
    tree.git("commit", "--message=main")
    tree.git("switch", "--create", "branch")
    write_text(
        tree.root / "src" / "iron_gql" / "codegen" / "ir.py", "committed = True\n"
    )
    tree.git("commit", "--all", "--message=branch")
    for path in (
        "src/iron_gql/runtime.py",
        "src/iron_gql/py.typed",
        "src/iron_gql/untracked.py",
        "tests/test_runtime.py",
    ):
        write_text(tree.root / path, "uncommitted = True\n")

    completed = tree.just("mutants-diff")

    assert completed.returncode == 0, completed.stderr
    assert tree.docker_args("run") == [
        *tree.container(),
        *("just", "_mutate", "iron_gql.codegen.ir.*", "iron_gql.runtime.*"),
    ]


def test_a_scoped_mutation_run_without_source_changes_mutates_nothing(
    tree: Tree,
) -> None:
    write_text(tree.root / "src" / "iron_gql" / "runtime.py", "")
    tree.git("init", "--initial-branch=main")
    tree.git("add", "--all")
    tree.git("commit", "--message=main")
    write_text(tree.root / "README.md", "changed\n")

    completed = tree.just("mutants-diff")

    assert (completed.returncode, completed.stdout) == (
        0,
        "no changed files under src/: nothing to mutate\n",
    )
    assert tree.docker_calls() == []


def test_run_without_a_command_fails_before_docker(tree: Tree) -> None:
    completed = tree.just("run")

    assert completed.returncode != 0
    assert tree.docker_calls() == []


def test_a_scoped_mutation_run_fails_when_git_cannot_diff_against_main(
    tree: Tree,
) -> None:
    write_text(tree.root / "src" / "iron_gql" / "runtime.py", "")
    tree.git("init", "--initial-branch=trunk")
    tree.git("add", "--all")
    tree.git("commit", "--message=trunk")

    completed = tree.just("mutants-diff")

    assert completed.returncode != 0
    assert "main" in completed.stderr
    assert tree.docker_calls() == []
