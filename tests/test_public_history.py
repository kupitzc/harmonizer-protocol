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


def test_catches_duplicate_oid_evil_merge_and_case_variants(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "hzm_paths.py").write_text("benign = True\n", encoding="utf-8")
    git("add", "hzm_paths.py")
    git("commit", "-m", "initial public file")
    assert check(tmp_path) == (1, 0)

    # Older tag commits sandbox/.hzm/same.txt with content identical to a later public file.
    # Naive `git rev-list --objects` deduplicates identical tree/blob OIDs and misses this!
    git("checkout", "-b", "exp")
    hidden_dir = tmp_path / "sandbox" / ".HZM"
    hidden_dir.mkdir(parents=True)
    (hidden_dir / "same.txt").write_text("identical-payload\n", encoding="utf-8")
    git("add", "-f", "sandbox")
    git("commit", "-m", "tagged private file")
    git("tag", "old-tag")

    git("checkout", "main")
    git("branch", "-D", "exp")
    pub_dir = tmp_path / "public"
    pub_dir.mkdir()
    (pub_dir / "same.txt").write_text("identical-payload\n", encoding="utf-8")
    git("add", "public")
    git("commit", "-m", "later identical public file")
    trees, hits = check(tmp_path)
    assert trees == 3 and hits == 1

    # Evil merge introduces .human-ai-cockpit/sneaky.txt not present in either parent.
    git("checkout", "-b", "side")
    (tmp_path / "side.txt").write_text("side\n", encoding="utf-8")
    git("add", "side.txt")
    git("commit", "-m", "side branch")
    git("checkout", "main")
    git("merge", "--no-commit", "--no-ff", "side")
    evil = tmp_path / ".human-ai-cockpit"
    evil.mkdir()
    (evil / "sneaky.txt").write_text("evil\n", encoding="utf-8")
    git("add", "-f", ".human-ai-cockpit")
    git("commit", "-m", "evil merge")

    trees2, hits2 = check(tmp_path)
    assert trees2 == 5 and hits2 == 2

