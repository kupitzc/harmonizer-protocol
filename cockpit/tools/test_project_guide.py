"""Project-specific guide mirroring from explicit documents and detached Git reads."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import project_guide as guide


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], capture_output=True, check=True)


class ProjectGuideTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.workspace = self.base / "workspace"
        self.project = self.workspace / "sample"
        self.mirror = self.base / "mirror"
        self.mirror.mkdir()
        git(self.mirror, "init")
        (self.project / "docs").mkdir(parents=True)
        self.description = self.project / "README.md"
        self.description.write_bytes(b"First line\r\nSecond line\r\n")
        self.usage = self.project / "docs" / "guide.txt"
        self.usage.write_bytes("Use café.\n".encode("utf-8-sig"))
        self.rows = [{"id": "sample", "path": "sample", "visibility": "private"}]
        self.registry()
        self.folder = self.mirror / "projects" / "sample"

    def registry(self):
        (self.workspace / "projects.json").write_text(json.dumps({"projects": self.rows}))

    def sync(self, description="README.md", usage="docs/guide.txt", mirror=None):
        return guide.sync(self.workspace, "sample", description, usage, mirror or self.mirror)

    def read(self):
        return guide.load_project_guide(self.workspace, "sample")

    def test_publication_builds_only_the_selected_blobs_from_remote_base(self):
        git(self.mirror, "config", "user.name", "Guide Test")
        git(self.mirror, "config", "user.email", "guide@example.invalid")
        git(self.mirror, "commit", "--allow-empty", "-m", "Start mirror")
        base = guide._git(self.mirror, "rev-parse", "HEAD")
        (self.mirror / "unrelated.txt").write_text("Private working note", encoding="utf-8")
        git(self.mirror, "add", "unrelated.txt")
        docs = {"description": b"Read me\r\n", "usage": b"Use me\n"}
        commit = guide._snapshot_commit(self.mirror, "sample", base, docs)
        self.assertEqual(guide._git(self.mirror, "rev-parse", f"{commit}^"), base)
        paths = guide._git(self.mirror, "ls-tree", "-r", "--name-only", commit).splitlines()
        self.assertEqual(paths, [f"projects/sample/{n}" for n in
                                 ("description.md", "manifest.json", "usage.md")])
        self.assertEqual(guide._snapshot_commit(self.mirror, "sample", commit, docs), commit)
        self.assertEqual(guide._git(self.mirror, "diff", "--cached", "--name-only"), "unrelated.txt")
        self.assertEqual(guide._git(self.mirror, "rev-parse", "HEAD"), base)

    def test_publish_refuses_wrong_origin_and_public_destination(self):
        self.sync()
        git(self.mirror, "remote", "add", "origin", "https://github.com/example/guides.git")
        with self.assertRaisesRegex(ValueError, "origin differs"):
            guide.publish(self.workspace, "sample", "example/other")
        run = subprocess.run

        def public_repo(argv, **kwargs):
            if argv[0] == "gh":
                return subprocess.CompletedProcess(argv, 0, b'{"private":false,"full_name":"example/guides"}')
            if "push" in argv or "fetch" in argv:
                self.fail("Contacted Git remote after visibility was denied")
            return run(argv, **kwargs)

        with patch.object(subprocess, "run", side_effect=public_repo), self.assertRaisesRegex(ValueError, "private"):
            guide.publish(self.workspace, "sample", "example/guides")

    def test_git_only_read_and_machine_local_association(self):
        self.assertIsNone(self.read())
        result = self.sync()
        self.assertEqual(self.read()["sha256"], result["sha256"])
        self.assertEqual((self.folder / "usage.md").read_bytes(), self.usage.read_bytes())
        self.assertEqual((self.folder / "description.md").read_bytes(), self.description.read_bytes())
        files = sorted(path.name for path in self.folder.iterdir())
        self.assertEqual(files, ["description.md", "manifest.json", "usage.md"])
        self.assertNotIn(str(self.workspace), (self.folder / "manifest.json").read_text())
        self.assertIn("Use café.", self.read()["text"])
        # Preserve source bytes across Git objects and worktrees, including CRLF and BOM.
        (self.mirror / ".gitattributes").write_text("projects/** -text\n", encoding="ascii")
        git(self.mirror, "add", ".gitattributes", "projects")
        git(self.mirror, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Test guide")
        clone = self.base / "clone"
        git(self.base, "clone", "--no-hardlinks", str(self.mirror), str(clone))
        git(clone, "checkout", "--detach", "HEAD")
        original = self.read()
        self.workspace.rename(self.base / "unavailable")
        self.assertEqual(guide.read_mirror(clone, "sample"), original)

    def test_stale_source_and_manual_mirror_edits(self):
        self.sync()
        self.description.write_text("New guide.")
        with self.assertRaisesRegex(ValueError, "Refresh"):
            self.read()
        first = guide.refresh(self.workspace, "sample")
        self.assertIn("New guide.", self.read()["text"])
        self.assertEqual(first, guide.refresh(self.workspace, "sample"))
        (self.folder / "usage.md").write_text("Other contents")
        with self.assertRaisesRegex(ValueError, "manifest"):
            self.read()
        guide.refresh(self.workspace, "sample")
        self.assertEqual(self.read()["sha256"], first["sha256"])

    def test_failure_during_update_fails_closed_and_refresh_recovers(self):
        self.sync()
        self.description.write_text("New description")
        self.usage.write_text("New usage")
        original_write = guide._write_bytes

        def fail_second(path, data):
            if path.name == "usage.md":
                raise OSError("Interrupted publication")
            original_write(path, data)

        with patch.object(guide, "_write_bytes", fail_second), self.assertRaises(OSError):
            guide.refresh(self.workspace, "sample")
        with self.assertRaises(ValueError):
            guide.read_mirror(self.mirror, "sample")
        guide.refresh(self.workspace, "sample")
        self.assertIn("New usage", self.read()["text"])

    def test_interrupted_registration_can_be_retried(self):
        with patch.object(guide, "_write_bytes", side_effect=OSError), self.assertRaises(OSError):
            self.sync()
        self.assertIsNone(self.read())
        with self.assertRaises(FileNotFoundError):
            guide.read_mirror(self.mirror, "sample")
        self.sync()
        self.assertIn("First line", self.read()["text"])

    def test_concurrent_publishers_produce_one_complete_snapshot(self):
        other = self.base / "other-workspace"
        shutil.copytree(self.workspace, other)
        (other / "sample" / "README.md").write_text("Other description")
        (other / "sample" / "docs" / "guide.txt").write_text("Other usage")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(guide.sync, root, "sample", "README.md", "docs/guide.txt",
                                   self.mirror) for root in (self.workspace, other)]
            published = [future.result()["sha256"] for future in futures]
        self.assertIn(guide.read_mirror(self.mirror, "sample")["sha256"], published)

    @unittest.skipUnless(os.name == "nt", "Win32 realpath spelling")
    def test_missing_marker_with_system_added_drive_prefix(self):
        marker = self.mirror / "sample.lock"
        system_prefix = "\\\\?\\"
        equivalent = Path(system_prefix + str(marker).swapcase())
        with patch.object(Path, "resolve", return_value=equivalent):
            self.assertEqual(guide._guard(marker), marker)
        # Only an OS-returned equivalent drive spelling is acceptable. A different
        # location, an expanded short alias, or an explicit device path still fails.
        other = Path(system_prefix + str(self.base / "elsewhere" / marker.name))
        with patch.object(Path, "resolve", return_value=other), self.assertRaises(ValueError):
            guide._guard(marker)
        alias = self.base / "MIRROR~1" / marker.name
        with patch.object(Path, "resolve", return_value=equivalent), self.assertRaises(ValueError):
            guide._guard(alias)
        with self.assertRaisesRegex(ValueError, "device"):
            guide._guard(equivalent)

    def test_unrelated_files_and_target_collisions(self):
        self.folder.mkdir(parents=True)
        sentinel = self.folder / "other.txt"
        sentinel.write_text("keep")
        existing = self.folder / "description.md"
        existing.write_text("existing")
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.sync()
        self.assertEqual(existing.read_text(), "existing")
        existing.rename(self.folder / "notes.md")
        (self.folder / "manifest.json").write_text('{"unrelated": true}')
        with self.assertRaises(ValueError):
            self.sync()
        (self.folder / "manifest.json").rename(self.folder / "old.json")
        self.sync()
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertEqual((self.folder / "notes.md").read_text(), "existing")
        self.assertEqual(self.description.read_bytes(), b"First line\r\nSecond line\r\n")

    def test_source_discovery_and_language_independent_ids_are_excluded(self):
        for name in ("../README.md", "/outside.md", "C:x.md", "README.md:secret.md",
                     "logs/../README.md", ".hzm/operator.md", ".GIT/config.md", "docs/aux.md",
                     "docs./file.md", "folder//book.md", "foo/Ａ.md", "other.pdf",
                     "local_private/report.md", "data/private/data.md"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.sync(usage=name)
        with self.assertRaises(ValueError):
            self.sync(usage="README.md")
        for identifier in ("_global", "A", "sample.", "../sample", "nul", "sаmple"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                guide.read_mirror(self.mirror, identifier)
        with self.assertRaises(ValueError):
            self.sync(mirror=self.project)
        with self.assertRaises(ValueError):
            self.sync(mirror=self.base)
        with self.assertRaisesRegex(ValueError, "network"):
            self.sync(mirror=Path(r"\\unavailable.invalid\mirror"))
        self.assertFalse(self.folder.exists())

    def test_registered_privacy_and_project_boundaries(self):
        self.rows.append({"id": "nested", "path": "sample/docs", "visibility": "local_only"})
        self.registry()
        with self.assertRaisesRegex(ValueError, "local-only"):
            self.sync()
        self.rows[-1]["visibility"] = "private"
        self.registry()
        with self.assertRaisesRegex(ValueError, "another registered"):
            self.sync()
        self.rows.pop()
        self.rows[0]["visibility"] = "local_only"
        self.registry()
        with self.assertRaisesRegex(ValueError, "eligible"):
            self.sync()
        self.rows[0]["visibility"] = "public"
        self.rows.append({"id": "external", "path": str(self.mirror), "visibility": "public"})
        self.registry()
        with self.assertRaisesRegex(ValueError, "public"):
            self.sync()

    def test_source_reassignment_requires_explicit_registration(self):
        self.sync()
        new_project = self.workspace / "another"
        shutil.copytree(self.project, new_project)
        self.rows[0]["path"] = "another"
        self.registry()
        with self.assertRaisesRegex(ValueError, "location changed"):
            self.read()
        with self.assertRaisesRegex(ValueError, "location changed"):
            guide.refresh(self.workspace, "sample")
        self.sync()
        self.assertIsNotNone(self.read())

    def test_bound_and_check_text_before_any_output(self):
        for value in (b"a" * (guide.MAX_DOC_BYTES + 1), b"\x00abcd", b"\xff", b"  "):
            self.usage.write_bytes(value)
            with self.subTest(size=len(value)), self.assertRaises(ValueError):
                self.sync()
            self.assertFalse(self.folder.exists())
        self.usage.write_text("valid")
        self.sync()
        (self.folder / "manifest.json").write_text('{"schema":1, "schema":2}')
        with self.assertRaises(ValueError):
            self.read()

    def test_hardlinks_rejected_at_source_and_output(self):
        external = self.base / "other.md"
        external.write_text("other")
        link = self.project / "linked.md"
        os.link(external, link)
        with self.assertRaises(ValueError):
            self.sync(usage="linked.md")
        self.sync()
        (self.folder / "usage.md").unlink()
        os.link(external, self.folder / "usage.md")
        with self.assertRaises(ValueError):
            guide.refresh(self.workspace, "sample")
        self.assertEqual(external.read_text(), "other")

    def test_redirected_source_and_mirror(self):
        def directory_link(link, target):
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)

        link = self.project / "redirect"
        directory_link(link, self.project / "docs")
        with self.assertRaises(ValueError):
            self.sync(usage="redirect/guide.txt")
        directory_link(self.mirror / "projects", self.project)
        with self.assertRaises(ValueError):
            self.sync()
        self.assertFalse((self.project / "sample").exists())

    def test_cli_register_refresh_and_read(self):
        args = ["--project", "sample"]
        root = ["--root", str(self.workspace)]
        mirror = ["--mirror", str(self.mirror)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(guide.main(["sync", *args, *root, *mirror, "--description", "README.md",
                                         "--usage", "docs/guide.txt"]), 0)
            self.assertEqual(guide.main(["refresh", *args, *root]), 0)
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(guide.main(["read", *args, *mirror, "--json"]), 0)
        self.assertEqual(json.loads(stdout.getvalue()), self.read())


if __name__ == "__main__":
    unittest.main()
