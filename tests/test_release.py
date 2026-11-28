import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

# Stand-ins for the services `just release` talks to. `uv version` writes the
# version where a release commit picks it up. `gh run list` answers its Nth
# call in a release with `answers/N` -- the runs GitHub lists, in the form the recipe's
# `--jq` prints them; nothing while the run has not appeared; or `denied` for a
# lookup GitHub refuses -- and logs what `origin` has on `main` at that
# moment. `gh run watch` makes a local commit when `late` exists, and
# `gh run view` answers with `conclusion.txt`. `sleep` returns at once, so
# waiting for a run costs the test nothing.
FAKES = {
    "uv": """\
#!/usr/bin/env bash
echo "$*" >> "$LOGS/uv.log"
echo "$3" > VERSION
""",
    "gh": """\
#!/usr/bin/env bash
echo "$*" >> "$LOGS/gh.log"
case "$1 $2" in
    "run list")
        git --git-dir "$ORIGIN" rev-parse main >> "$LOGS/pushed.log"
        echo >> "$LOGS/answers/calls"
        answer="$LOGS/answers/$(wc -l < "$LOGS/answers/calls" | tr -d ' ')"
        if [ "$(cat "$answer")" = denied ]; then
            echo "HTTP 401: Bad credentials" >&2
            exit 1
        fi
        cat "$answer"
        ;;
    "run watch")
        if [ -f "$LOGS/late" ]; then
            git commit --allow-empty --quiet --message late
        fi
        ;;
    "run view") cat "$LOGS/conclusion.txt" ;;
esac
""",
    "sleep": "#!/usr/bin/env bash\n",
}

# Three runs of one commit, the newest neither listed first nor the one with
# the highest ID.
RUNS = """\
2026-11-28T10:00:00Z 42 https://github.example/runs/42
2026-11-28T10:02:00Z 41 https://github.example/runs/41
2026-11-28T10:01:00Z 43 https://github.example/runs/43
"""
NEWEST = "https://github.example/runs/41"


class Release:
    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.repo = tmp_path / "repo"
        self.logs = tmp_path / "logs"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, script in FAKES.items():
            (bin_dir / name).write_text(script, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        self.logs.mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "LOGS": str(self.logs),
            "ORIGIN": str(self.origin),
        }
        self.git(tmp_path, "init", "--bare", "--initial-branch=main", str(self.origin))
        self.git(tmp_path, "clone", str(self.origin), str(self.repo))
        self.git(self.repo, "config", "user.name", "test")
        self.git(self.repo, "config", "user.email", "test@example.com")
        self.commit("start")
        self.git(self.repo, "push", "--set-upstream", "origin", "main")

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, message: str) -> None:
        (self.repo / f"{message}.txt").write_text(message, encoding="utf-8")
        self.git(self.repo, "add", "--all")
        self.git(self.repo, "commit", "--message", message)

    def run(
        self, version: str, *, runs: list[str], conclusion: str
    ) -> subprocess.CompletedProcess[str]:
        answers = self.logs / "answers"
        shutil.rmtree(answers, ignore_errors=True)
        answers.mkdir()
        for number, answer in enumerate(runs, start=1):
            (answers / str(number)).write_text(answer, encoding="utf-8")
        (self.logs / "conclusion.txt").write_text(f"{conclusion}\n", encoding="utf-8")
        return subprocess.run(
            [
                "just",
                "--justfile",
                str(ROOT / "justfile"),
                "--working-directory",
                str(self.repo),
                "release",
                version,
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def origin_tags(self) -> dict[str, str]:
        refs = self.git(
            self.origin,
            "for-each-ref",
            "--format=%(refname:short) %(*objectname)",
            "refs/tags",
        )
        return dict(line.split() for line in refs.splitlines())

    def origin_main(self) -> str:
        return self.git(self.origin, "rev-parse", "main")

    def log(self, name: str) -> list[str]:
        path = self.logs / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.fixture
def release(tmp_path: Path) -> Release:
    return Release(tmp_path)


def test_a_green_run_of_the_pushed_commit_tags_it(release: Release) -> None:
    completed = release.run("1.2.3", runs=["", "", RUNS], conclusion="success")

    assert completed.returncode == 0, completed.stderr
    head = release.git(release.repo, "rev-parse", "HEAD")
    assert release.git(release.repo, "log", "-1", "--format=%s") == "Release v1.2.3"
    assert (release.repo / "VERSION").read_text(encoding="utf-8") == "1.2.3\n"
    assert release.origin_main() == head
    assert release.origin_tags() == {"v1.2.3": head}
    # The run is looked up until it appears, for the pushed commit on `main`,
    # and only once the commit is pushed.
    calls = release.log("gh.log")
    assert len(calls) == 5
    assert all(
        call.startswith(f"run list --workflow Main --branch main --commit {head} ")
        for call in calls[:3]
    )
    assert release.log("pushed.log") == [head] * 3
    assert calls[3:] == [
        "run watch 41 --compact",
        "run view 41 --json conclusion --jq .conclusion",
    ]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_a_run_that_is_not_green_leaves_the_pushed_commit_untagged(
    release: Release, conclusion: str
) -> None:
    completed = release.run("1.2.3", runs=[RUNS], conclusion=conclusion)

    assert completed.returncode != 0
    assert (
        f"Main run ended {conclusion}, not tagging v1.2.3: {NEWEST}"
        in completed.stderr.splitlines()
    )
    assert release.origin_main() == release.git(release.repo, "rev-parse", "HEAD")
    assert release.origin_tags() == {}


def test_the_same_version_after_a_red_run_and_a_fix_tags_the_fix(
    release: Release,
) -> None:
    release.run("1.2.3", runs=[RUNS], conclusion="failure")
    release_commit = release.git(release.repo, "rev-parse", "HEAD")
    release.commit("fix")
    fix = release.git(release.repo, "rev-parse", "HEAD")

    completed = release.run("1.2.3", runs=[RUNS], conclusion="success")

    assert completed.returncode == 0, completed.stderr
    assert release.git(release.repo, "rev-parse", "HEAD~1") == release_commit
    assert release.origin_main() == fix
    assert release.origin_tags() == {"v1.2.3": fix}
    assert f"--commit {fix} " in release.log("gh.log")[-3]


def test_a_commit_made_while_waiting_does_not_take_the_tag(release: Release) -> None:
    (release.logs / "late").touch()

    completed = release.run("1.2.3", runs=[RUNS], conclusion="success")

    assert completed.returncode == 0, completed.stderr
    pushed = release.origin_main()
    assert release.git(release.repo, "rev-parse", "HEAD~1") == pushed
    assert release.origin_tags() == {"v1.2.3": pushed}


def test_a_lookup_github_refuses_ends_the_release_untagged(release: Release) -> None:
    completed = release.run("1.2.3", runs=["denied", RUNS], conclusion="success")

    assert completed.returncode != 0
    assert "HTTP 401: Bad credentials" in completed.stderr.splitlines()
    assert len(release.log("gh.log")) == 1
    assert release.origin_tags() == {}


def test_a_release_off_main_is_refused_before_any_change(release: Release) -> None:
    release.git(release.repo, "switch", "--create", "feature")
    head = release.git(release.repo, "rev-parse", "HEAD")

    completed = release.run("1.2.3", runs=[RUNS], conclusion="success")

    assert completed.returncode != 0
    assert "release runs from main, not from feature" in completed.stderr.splitlines()
    assert release.git(release.repo, "rev-parse", "HEAD") == head
    assert release.git(release.repo, "status", "--porcelain") == ""
    assert (release.log("uv.log"), release.log("gh.log")) == ([], [])
    assert release.origin_tags() == {}
