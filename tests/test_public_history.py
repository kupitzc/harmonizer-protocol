import runpy
import subprocess
from pathlib import Path

import pytest

check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools/check_public_history.py"))["check"]


def test_removed_runtime_on_separate_tag(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "public start")
    assert check(tmp_path) == (1, 0)
    git("checkout", "-b", "experiment")
    runtime = tmp_path / "sandbox" / ".hzm"
    runtime.mkdir(parents=True)
    (runtime / "fixture.txt").write_text("synthetic", encoding="utf-8")
    git("add", "-f", "sandbox")
    git("commit", "-m", "fixture")
    git("tag", "former-state")
    git("checkout", "main")
    git("branch", "-D", "experiment")
    assert check(tmp_path) == (2, 1)
    shallow = tmp_path / "shallow"
    git("clone", "--depth=1", tmp_path.as_uri(), str(shallow))
    with pytest.raises(ValueError, match="complete clone"):
        check(shallow)
