# Every recipe that runs the project's Python runs it in a Linux container
# built from `Dockerfile`, over the tree it is called from: CI runs on Linux,
# and a failure only Linux shows used to surface first under a release tag.
# Pick another Python with `just python=3.14 test`.
python := trim(read(justfile_directory() / ".python-version"))
in_docker := quote(just_executable()) + " --justfile " + quote(justfile()) + " python=" + python + " run"

# `format` and `lint` run their commands in one container rather than one each:
# every start builds the image and boots a container anew.
format:
    {{ in_docker }} sh -c 'ruff format . && ruff check . --fix --exit-zero'

lint:
    {{ in_docker }} sh -c 'ruff format --check . && ruff check . && basedpyright'

# `--cov` runs here rather than only in the `coverage` recipe: `fail_under` in
# pyproject is the project's dead-branch gate, and a gate no automatic run
# executes is decoration. CI calls this recipe.
test:
    {{ in_docker }} pytest -vv --color=yes --showlocals --cov=iron_gql

[positional-arguments]
pytest *args:
    {{ in_docker }} pytest -vv --color=yes --showlocals "$@"

coverage:
    rm -rf .coverage/*
    {{ in_docker }} pytest --cov --cov-report=html
    open .coverage/htmlcov/index.html

generate-example:
    {{ in_docker }} python example/generate.py

# `just run <command>` runs any command in that container, and every recipe
# that runs the project's Python goes through it.
#
# The image is built before every run and the container started by the ID of
# the build: the layers are cached, so a build that changes nothing costs
# half a second, a changed `uv.lock` rebuilds without a command of its own,
# and trees that run with different locks or Pythons at once never swap each
# other's image. The container runs as the host user, so what it writes into
# the tree is the host user's, as a run on the host would leave it. Ctrl-C
# reaches `docker run`, which passes it on to the container's init alone, and
# `TINI_KILL_PROCESS_GROUP` has the init hand it to the whole process group of
# the command, the way a terminal delivers it to a foreground job. Standard
# input is attached when it is a terminal, for `just pytest --pdb`; a script
# that runs a recipe keeps its own input to itself.
#
# ruff skips what git ignores, and that includes the host user's global
# excludes file, which lives outside the tree: it is mounted where ruff looks
# for one, so ruff in the container skips the same files as on the host.
[positional-arguments]
run +command:
    #!/usr/bin/env bash
    set -euo pipefail
    image=$(docker build --quiet --build-arg python={{ python }} .)
    excludes=$(git config --path core.excludesFile || echo "${XDG_CONFIG_HOME:-$HOME/.config}/git/ignore")
    global_ignore=()
    if [ -f "$excludes" ]; then
        # A relative path would read to docker as the name of a volume.
        global_ignore=(--volume "$(realpath "$excludes"):/etc/host-git/git/ignore:ro" --env XDG_CONFIG_HOME=/etc/host-git)
    fi
    interactive=()
    if [ -t 0 ]; then
        interactive=(--interactive)
    fi
    exec docker run --rm "${interactive[@]}" --init --env TINI_KILL_PROCESS_GROUP=1 \
        --user "$(id -u):$(id -g)" --volume "$PWD:/work" "${global_ignore[@]}" "$image" "$@"

# CI tests a commit only once it is pushed, and `publish` runs only on a green
# `test`: a tag on a commit CI has not seen yet leaves the version without a
# package when CI turns out red. So the tag waits for the `Main` run of the
# pushed commit, and goes on that commit even if another one lands locally
# meanwhile. After a red run and a fix, release the same version again: the
# version and its commit are already there, and the tag goes on the fix.
release version:
    #!/usr/bin/env bash
    set -euo pipefail
    branch=$(git branch --show-current)
    if [ "$branch" != main ]; then
        echo "release runs from main, not from ${branch:-a detached HEAD}" >&2
        exit 1
    fi
    uv version --no-sync {{ version }}
    git add --all
    if ! git diff --cached --quiet; then
        git commit --message "Release v{{ version }}"
    fi
    git push
    commit=$(git rev-parse HEAD)
    echo "waiting for the Main run of $commit"
    # The run appears a few seconds after the push, so only its absence is
    # waited out; a failing `gh` ends the recipe. Should one commit have
    # several runs, the newest is the one that counts.
    while :; do
        run=$(gh run list --workflow Main --branch main --commit "$commit" \
            --json createdAt,databaseId,url --jq '.[] | "\(.createdAt) \(.databaseId) \(.url)"' \
            | sort | tail -n 1)
        [ -n "$run" ] && break
        sleep 5
    done
    read -r _ id url <<< "$run"
    gh run watch "$id" --compact
    conclusion=$(gh run view "$id" --json conclusion --jq .conclusion)
    if [ "$conclusion" != success ]; then
        echo "Main run ended $conclusion, not tagging v{{ version }}: $url" >&2
        exit 1
    fi
    git tag --annotate v{{ version }} --message v{{ version }} "$commit"
    git push --tags

# Mutation testing: the measure of whether the oracles are strong, which
# coverage cannot answer. Nightly or pre-release, not per-commit -- and only
# meaningful now that `tests/corpus/scoping_outcomes.txt` pins outcomes:
# without it a mutant that refuses everything survives, because refusal is a
# legal answer under the refinement relation.
#
# Reports the mutants left unkilled -- survived, segfaulted, timed out or
# reached by no test -- and fails only when the run itself does: a survivor is
# evidence to look into, not a defect (ADR 0007).
mutants:
    {{ in_docker }} just _mutate

# The same, scoped to the files a branch changed: minutes rather than hours.
# The report covers those whole files, so it lists the survivors they already
# held next to any the branch added.
#
# An empty scope means "every mutant" to mutmut (`_mutate`), so a diff that
# touches no source file has to stop here rather than start a full run under a
# recipe that promises a scoped one.
#
# The scope is the tracked source files the tree changes against `main`,
# committed or not; a new file joins it once `git add` tracks it. It is found
# here on the host: a worktree's `.git` points at the shared repository by a
# host path the container cannot see.
#
# Scoped by mutant name rather than by path: mutmut 3 takes the files to
# mutate from its config alone, and the only scope its CLI accepts is a list
# of mutant names matched as globs (`mutmut/utils/format_utils.py` spells one
# as the dotted module, `src.` stripped, then the mangled function).
mutants-diff:
    #!/usr/bin/env bash
    set -euo pipefail
    names=$(git diff main --name-only -- 'src/**/*.py' | sed -e 's#^src/##' -e 's#\.py$##' -e 's#/#.#g' -e 's#$#.*#')
    if [ -z "$names" ]; then
        echo "no changed files under src/: nothing to mutate"
        exit 0
    fi
    echo "mutating: $names"
    {{ in_docker }} just _mutate $names

# The mutation run and its report, inside the container. mutmut stops on
# Ctrl-C and exits 0 over what it ran so far, which would leave a partial run
# to be reported as a whole one; the trap ends the recipe there.
#
# The report is read from `mutmut results` by `tests/mutation_report.py`. An
# empty listing reads as every mutant killed, so the listing must come from a
# run: `mutmut results` with no `mutants/` lists nothing and exits 0, and
# `pipefail` catches a `mutmut results` that failed.
_mutate *scope:
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'echo "mutation run interrupted: incomplete, not reported" >&2; exit 130' INT
    mutmut run {{ scope }}
    if [ ! -d mutants ]; then
        echo "no mutation results: mutants/ is missing" >&2
        exit 1
    fi
    mutmut results | python -m tests.mutation_report {{ scope }}

# The scoping fuzzer: scope trees composed at random and judged by the same
# oracle the committed corpus uses. Minutes rather than seconds, and its
# verdict is a survey rather than pass/fail, so it sits here beside the
# mutation recipes. What it finds is minimised into `tests/corpus/scoping.py`,
# where the snapshot holds it in six seconds on every run.
fuzz-scoping examples="3000":
    {{ in_docker }} python -m tests.fuzz_scoping {{ examples }}

# A full survey of installed Python code. The main suite checks four
# representative packages, and this recipe keeps the wide external corpus.
scan-real-code:
    {{ in_docker }} python -m tests.scan_real_code
