import shutil
from pathlib import Path

from tests.conftest import PROJECT_ROOT
from tests.conftest import basedpyright_report
from tests.conftest import write_text


# `just lint` runs basedpyright over the project's directories alone: a
# Python file elsewhere in the tree -- mutmut's copy of the project, a file
# git ignores -- stays out of the check, as it stays out of ruff's. Named on
# the command line, such a file is checked, unless a directory on its path
# starts with a dot: basedpyright leaves those out even when named.
def test_basedpyright_checks_only_the_project_directories(tmp_path: Path) -> None:
    shutil.copyfile(PROJECT_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    checked = {
        tmp_path / directory / "module.py" for directory in ("src", "tests", "example")
    }
    elsewhere = tmp_path / "untracked" / "module.py"
    dotted = tmp_path / ".hidden" / "module.py"
    for module in (*checked, tmp_path / "mutants" / "module.py", elsewhere, dotted):
        write_text(module, 'value: int = "text"\n')

    def flagged(*check_paths: Path) -> set[Path]:
        report = basedpyright_report(*check_paths, cwd=tmp_path)
        return {diagnostic.file for diagnostic in report.general_diagnostics}

    assert flagged() == checked
    assert flagged(elsewhere) == {elsewhere}
    assert flagged(dotted) == set()
