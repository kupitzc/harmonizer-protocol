"""Unit tests for tools/where.py."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import where


class TestWhereScaler(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        # Public project with target HTML page and heavy noisy dirs that must be skipped.
        site = self.root / "projects" / "web" / "public-site"
        (site / "blog").mkdir(parents=True)
        (site / ".git" / "objects").mkdir(parents=True)
        (site / "node_modules" / "pkg").mkdir(parents=True)
        (site / "release-notes.html").write_text("<html></html>", encoding="utf-8")
        (site / "blog" / "post.html").write_text("<html></html>", encoding="utf-8")
        (site / ".git" / "objects" / "secret_obj").write_text("x", encoding="utf-8")
        (site / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")

        # Private engine project with Content/StarterContent + Intermediate/Binaries skips.
        engine = self.root / "projects" / "apps" / "sample_engine"
        (engine / "Source" / "SampleCore").mkdir(parents=True)
        (engine / "Content" / "StarterContent" / "Props").mkdir(parents=True)
        (engine / "Intermediate" / "Build").mkdir(parents=True)
        (engine / "Source" / "SampleCore" / "Core.cpp").write_text("// cpp", encoding="utf-8")
        (engine / "Content" / "StarterContent" / "Props" / "Chair.uasset").write_text("x", encoding="utf-8")
        (engine / "Intermediate" / "Build" / "temp.obj").write_text("x", encoding="utf-8")

        # Strictly local-only and unclassified dirs that MUST NEVER be walked, indexed, or emitted.
        local_priv = self.root / "local_private"
        local_priv.mkdir(parents=True)
        (local_priv / "sensitive_handoff.txt").write_text("secret", encoding="utf-8")

        vault = self.root / "external" / "vault_dir"
        vault.mkdir(parents=True)
        (vault / "Private_Record.pdf").write_text("secret", encoding="utf-8")

        unassigned = self.root / "external" / "unclassified_dir"
        unassigned.mkdir(parents=True)
        (unassigned / "Unclassified_Note.txt").write_text("secret", encoding="utf-8")

        manifest = {
            "version": 2,
            "projects": [
                {
                    "id": "public-site",
                    "path": "projects/web/public-site",
                    "visibility": "public",
                },
                {
                    "id": "sample-engine",
                    "path": "projects/apps/sample_engine",
                    "visibility": "private",
                },
                {
                    "id": "local-private",
                    "path": "local_private",
                    "visibility": "local-only",
                },
                {
                    "id": "restricted-vault",
                    "path": str(vault),
                    "visibility": "local-only",
                },
                {
                    "id": "unassigned-dir",
                    "path": str(unassigned),
                },
            ],
        }
        (self.root / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = where.main(list(argv))
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_build_and_find(self) -> None:
        rc, out, err = self._run_cli("build", "--root", str(self.root))
        self.assertEqual(rc, 0, err)
        self.assertIn("3 local-only skipped", out)

        rc, out, err = self._run_cli("find", "release-notes", "--root", str(self.root))
        self.assertEqual(rc, 0, err)
        lines = [line for line in out.strip().splitlines() if line]
        self.assertEqual(lines, ["public  public-site  projects/web/public-site/release-notes.html"])

        # Multi-token case-insensitive query + project filter.
        rc, out, _ = self._run_cli("find", "Sample CORE", "--project", "sample-engine", "--root", str(self.root))
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "private  sample-engine  projects/apps/sample_engine/Source/SampleCore/Core.cpp")

        # Heavy/noisy directories are excluded.
        for noisy in ("secret_obj", "node_modules", "Chair.uasset", "temp.obj"):
            rc, out, _ = self._run_cli("find", noisy, "--root", str(self.root))
            self.assertEqual(rc, 0)
            self.assertEqual(out.strip(), "", f"Unexpected noisy match for {noisy}: {out}")

    def test_strict_local_only_and_unclassified_exclusion(self) -> None:
        scanned_paths: list[str] = []
        real_scandir = os.scandir

        def spy_scandir(path: str | os.PathLike[str] = "."):  # type: ignore[no-untyped-def]
            scanned_paths.append(str(path))
            return real_scandir(path)

        with mock.patch("where.os.scandir", side_effect=spy_scandir):
            rc, _, err = self._run_cli("build", "--root", str(self.root))
        self.assertEqual(rc, 0, err)

        for p in scanned_paths:
            low = p.lower()
            self.assertNotIn("local_private", low)
            self.assertNotIn("vault_dir", low)
            self.assertNotIn("unclassified_dir", low)

        raw_index = (self.root / ".cache" / "dir_index.json").read_text(encoding="utf-8")
        for forbidden in ("local_private", "vault_dir", "sensitive_handoff", "restricted-vault", "unclassified_dir"):
            self.assertNotIn(forbidden, raw_index)

        for term in ("vault_dir", "local_private", "sensitive_handoff", "Private_Record", "Unclassified_Note"):
            rc, out, _ = self._run_cli("find", term, "--root", str(self.root))
            self.assertEqual(rc, 0)
            self.assertEqual(out.strip(), "")

        rc, _, err = self._run_cli("tree", "restricted-vault", "--root", str(self.root))
        self.assertEqual(rc, 1)
        self.assertIn("local-only", err)

        rc, _, err = self._run_cli("find", "anything", "--project", "local-private", "--root", str(self.root))
        self.assertEqual(rc, 1)
        self.assertIn("local-only", err)

    def test_tree_output_and_depth(self) -> None:
        rc, out, err = self._run_cli("tree", "public-site", "--depth", "2", "--root", str(self.root))
        self.assertEqual(rc, 0, err)
        self.assertIn("public-site (public) - projects/web/public-site (2 files)", out)
        self.assertIn("|-- blog/ (1 files)", out)
        self.assertIn("`-- post.html", out)
        self.assertIn("`-- release-notes.html", out)

        rc_d1, out_d1, _ = self._run_cli("tree", "public-site", "--depth", "1", "--root", str(self.root))
        self.assertEqual(rc_d1, 0)
        self.assertIn("|-- blog/ (1 files)", out_d1)
        self.assertNotIn("post.html", out_d1)

        rc_bad, _, err_bad = self._run_cli("tree", "nonexistent", "--root", str(self.root))
        self.assertEqual(rc_bad, 1)
        self.assertIn("not found", err_bad)

    def test_auto_build_on_missing_and_stale_cache(self) -> None:
        cache_path = self.root / ".cache" / "dir_index.json"
        self.assertFalse(cache_path.exists())

        # Missing cache triggers auto-build.
        rc, out, err = self._run_cli("find", "release-notes", "--root", str(self.root))
        self.assertEqual(rc, 0, err)
        self.assertTrue(cache_path.is_file())
        self.assertIn("release-notes.html", out)

        # Add a new file; stale cache (>24h) triggers auto-rebuild on next find.
        site = self.root / "projects" / "web" / "public-site"
        (site / "new-page.html").write_text("<html></html>", encoding="utf-8")

        # Fresh cache does not see new-page.html yet without --refresh.
        rc, out, _ = self._run_cli("find", "new-page", "--root", str(self.root))
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

        # Age cache > 24h (both mtime and built_at).
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        old_ts = time.time() - (25 * 3600)
        data["built_at"] = old_ts
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        os.utime(cache_path, (old_ts, old_ts))

        rc, out, _ = self._run_cli("find", "new-page", "--root", str(self.root))
        self.assertEqual(rc, 0)
        self.assertIn("projects/web/public-site/new-page.html", out)

    def test_projects_boot_without_scan_and_registry_change(self) -> None:
        with (
            mock.patch.object(where.os, "environ", {**os.environ, "HZM_ROOT": str(self.root)}),
            mock.patch("where.os.scandir", side_effect=AssertionError("unexpected index scan")),
        ):
            code, out, _ = self._run_cli("projects")
        self.assertEqual(code, 0)
        self.assertIn("public-site", out)
        self.assertNotIn("restricted-vault", out)
        self.assertNotIn("unassigned-dir", out)
        self.assertFalse(where.index_file_path(self.root).exists())
        where.build_index(self.root)
        path = self.root / "projects.json"
        manifest = json.loads(path.read_text())
        manifest["projects"][0]["visibility"] = "local-only"
        path.write_text(json.dumps(manifest))
        code, out, _ = self._run_cli("find", "release-notes", "--root", str(self.root))
        self.assertEqual((code, out), (0, ""))
        self.assertNotIn("release-notes", where.index_file_path(self.root).read_text())

    def test_nested_local_project_cannot_leak_through_parent(self) -> None:
        path = self.root / "projects.json"
        manifest = json.loads(path.read_text())
        manifest["projects"].extend([
            {"id": "container", "path": "external", "visibility": "private"},
            {"id": "other-alias", "path": "external/vault_dir", "visibility": "public"},
        ])
        path.write_text(json.dumps(manifest))
        snapshot = json.dumps(where.build_index(self.root))
        self.assertNotIn("Private_Record", snapshot)
        self.assertNotIn("Unclassified_Note", snapshot)
        self.assertNotIn("other-alias", snapshot)

    def test_project_scoped_find_and_refresh_only_scans_target_shard(self) -> None:
        scanned_paths: list[str] = []
        real_scandir = os.scandir

        def spy_scandir(path: str | os.PathLike[str] = "."):  # type: ignore[no-untyped-def]
            scanned_paths.append(str(path))
            return real_scandir(path)

        with mock.patch("where.os.scandir", side_effect=spy_scandir):
            rc, out, err = self._run_cli(
                "find", "release-notes", "--project", "public-site", "--refresh", "--root", str(self.root)
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("release-notes.html", out)
        self.assertTrue(any("public-site" in p for p in scanned_paths))
        self.assertFalse(any("sample_engine" in p for p in scanned_paths))
        self.assertTrue(where.shard_file_path(self.root.resolve(), "public-site").is_file())
        self.assertFalse(where.shard_file_path(self.root.resolve(), "sample-engine").exists())

        # Full build keeps dir_index.json manifest compact (no inline file lists).
        rc_b, _, err_b = self._run_cli("build", "--root", str(self.root))
        self.assertEqual(rc_b, 0, err_b)
        manifest_obj = json.loads((self.root / ".cache" / "dir_index.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest_obj["version"], where.INDEX_VERSION)
        for pmeta in manifest_obj["projects"]:
            self.assertNotIn("files", pmeta)
            self.assertIn("shard", pmeta)


if __name__ == "__main__":
    unittest.main()
