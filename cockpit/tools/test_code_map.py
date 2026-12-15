"""Unit tests for tools/code_map.py."""

from __future__ import annotations

import io
import json
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import code_map

HELPERS = textwrap.dedent('''\
    import json


    def load(path):
        return json.loads(read(path))


    def read(path):
        return open(path).read()


    class Store:
        def save(self, item):
            self.validate(item)
            return dump(item)

        def validate(self, item):
            if not item:
                raise ValueError("empty")


    def dump(item):
        return json.dumps(item)
    ''')

APP = textwrap.dedent('''\
    from helpers import load, Store
    import helpers


    def run(path):
        data = load(path)
        store = Store()
        store.save(data)
        return helpers.dump(data)


    run("x.json")
    ''')

PKG_INIT = "from .core import go\n"
PKG_CORE = "def go():\n    return 1\n"
PKG_USER = "from ..pkg import core\n\n\ndef use():\n    return core.go()\n"


class CodeMapTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name).resolve()
        (self.repo / "helpers.py").write_text(HELPERS, encoding="utf-8")
        (self.repo / "app.py").write_text(APP, encoding="utf-8")
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "__init__.py").write_text(PKG_INIT, encoding="utf-8")
        (self.repo / "pkg" / "core.py").write_text(PKG_CORE, encoding="utf-8")
        (self.repo / "other").mkdir()
        (self.repo / "other" / "user.py").write_text(PKG_USER, encoding="utf-8")
        # Must be skipped by the walker.
        (self.repo / "__pycache__").mkdir()
        (self.repo / "__pycache__" / "junk.py").write_text("def junk(): pass\n", encoding="utf-8")
        (self.repo / ".venv" / "lib").mkdir(parents=True)
        (self.repo / ".venv" / "lib" / "dep.py").write_text("def dep(): pass\n", encoding="utf-8")
        self.map = self.repo / ".hzm" / "code_map.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = code_map.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def index(self) -> dict:
        code, out, _ = self.run_cli("index")
        self.assertEqual(code, 0, out)
        return json.loads(self.map.read_text(encoding="utf-8"))


class TestIndex(CodeMapTestCase):
    def test_index_writes_stamped_map(self) -> None:
        data = self.index()
        self.assertEqual(data["schema"], code_map.SCHEMA)
        self.assertIn("git_rev", data)  # None outside a Git checkout
        self.assertEqual(
            sorted(data["files"]),
            ["app.py", "helpers.py", "other/user.py", "pkg/__init__.py", "pkg/core.py"],
        )
        for info in data["files"].values():
            self.assertEqual(len(info["sha256"]), 64)
        self.assertEqual(data["files"]["pkg/__init__.py"]["module"], "pkg")

    def test_defs_have_kinds_qualnames_and_lines(self) -> None:
        data = self.index()
        by_qual = {d["qualname"]: d for d in data["defs"]}
        self.assertEqual(by_qual["load"]["kind"], "function")
        self.assertEqual(by_qual["load"]["line"], 4)
        self.assertEqual(by_qual["Store"]["kind"], "class")
        self.assertEqual(by_qual["Store.save"]["kind"], "method")
        self.assertEqual(by_qual["Store.save"]["file"], "helpers.py")
        self.assertGreaterEqual(by_qual["Store"]["end_line"], by_qual["Store.validate"]["end_line"])

    def test_calls_record_caller_scope(self) -> None:
        data = self.index()
        calls = {(c["file"], c["caller"], c["callee"]) for c in data["calls"]}
        self.assertIn(("helpers.py", "Store.save", "self.validate"), calls)
        self.assertIn(("app.py", "run", "helpers.dump"), calls)
        self.assertIn(("app.py", code_map.MODULE_SCOPE, "run"), calls)

    def test_syntax_error_is_recorded_not_fatal(self) -> None:
        (self.repo / "broken.py").write_text("def oops(:\n", encoding="utf-8")
        code, out, _ = self.run_cli("index")
        self.assertEqual(code, 0)
        self.assertIn("skipped broken.py", out)
        data = json.loads(self.map.read_text(encoding="utf-8"))
        self.assertEqual(data["errors"][0]["file"], "broken.py")
        self.assertIn("broken.py", data["files"])

    def test_index_subset_and_reject_outside_paths(self) -> None:
        code, _, _ = self.run_cli("index", "pkg")
        self.assertEqual(code, 0)
        data = json.loads(self.map.read_text(encoding="utf-8"))
        self.assertEqual(sorted(data["files"]), ["pkg/__init__.py", "pkg/core.py"])
        with tempfile.TemporaryDirectory() as outside:
            code, _, err = self.run_cli("index", outside)
        self.assertEqual(code, code_map.EXIT_ERROR)
        self.assertIn("outside", err)


class TestQueries(CodeMapTestCase):
    def test_callers_prints_file_line_and_map_disclaimer(self) -> None:
        self.index()
        code, out, _ = self.run_cli("callers", "dump")
        self.assertEqual(code, 0)
        self.assertIn("Map lookup from", out)
        self.assertIn("open the listed lines to verify", out)
        self.assertIn("helpers.py:15  dump()  in Store.save", out)
        self.assertIn("app.py:9  helpers.dump()  in run", out)
        self.assertNotIn("STALE", out)

    def test_callers_dotted_query_narrows(self) -> None:
        self.index()
        code, out, _ = self.run_cli("callers", "helpers.dump")
        self.assertEqual(code, 0)
        self.assertIn("app.py:9", out)
        self.assertNotIn("helpers.py:15", out)

    def test_callers_none_found(self) -> None:
        self.index()
        code, out, _ = self.run_cli("callers", "nonexistent_fn")
        self.assertEqual(code, code_map.EXIT_NO_RESULTS)
        self.assertIn("Absence here is not proof", out)

    def test_callees(self) -> None:
        self.index()
        code, out, _ = self.run_cli("callees", "Store.save")
        self.assertEqual(code, 0)
        self.assertIn("helpers.py:13-15  method Store.save", out)
        self.assertIn("helpers.py:14  self.validate()", out)
        self.assertIn("helpers.py:15  dump()", out)

    def test_impact_finds_importers_and_calls(self) -> None:
        self.index()
        code, out, _ = self.run_cli("impact", "helpers.py")
        self.assertEqual(code, 0)
        self.assertIn("module `helpers`", out)
        self.assertIn("app.py:1  from helpers import load", out)
        self.assertIn("app.py:2  import helpers", out)
        self.assertIn("app.py:6  load()  in run", out)
        self.assertIn("app.py:7  Store()  in run", out)
        self.assertIn("app.py:9  helpers.dump()  in run", out)
        # store.save() goes through a local variable: invisible to a name map.
        self.assertNotIn("store.save", out)

    def test_impact_ignores_same_name_on_other_modules(self) -> None:
        (self.repo / "cli.py").write_text(
            "import helpers\nimport unittest\n\nunittest.load(1)\nhelpers.load(2)\n", encoding="utf-8"
        )
        self.index()
        _code, out, _ = self.run_cli("impact", "helpers.py")
        self.assertIn("cli.py:5  helpers.load()", out)
        self.assertNotIn("unittest.load", out)

    def test_impact_resolves_relative_imports(self) -> None:
        self.index()
        code, out, _ = self.run_cli("impact", "pkg/core.py")
        self.assertEqual(code, 0)
        self.assertIn("pkg/__init__.py:1  from .core import go", out)
        self.assertIn("other/user.py:1  from ..pkg import core", out)

    def test_impact_unindexed_file_is_error(self) -> None:
        self.index()
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        code, _, err = self.run_cli("impact", "new.py")
        self.assertEqual(code, code_map.EXIT_ERROR)
        self.assertIn("not in the map", err)

    def test_missing_map_is_error(self) -> None:
        code, _, err = self.run_cli("callers", "load")
        self.assertEqual(code, code_map.EXIT_ERROR)
        self.assertIn("Run `code_map.py index` first", err)

    def test_json_output(self) -> None:
        self.index()
        code, out, _ = self.run_cli("callers", "load", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "code_map")
        self.assertIn("verify", payload["note"])
        self.assertEqual(payload["call_sites"][0]["file"], "app.py")
        self.assertIsNone(payload["call_sites"][0]["stale"])


class TestStaleness(CodeMapTestCase):
    def test_changed_file_is_flagged_stale(self) -> None:
        self.index()
        app = self.repo / "app.py"
        app.write_text("# new first line\n" + APP, encoding="utf-8")
        code, out, _ = self.run_cli("callers", "load")
        self.assertEqual(code, 0)
        self.assertIn("app.py:6  load()  in run  [STALE: changed since indexing]", out)
        self.assertIn("1 file(s) changed since indexing: app.py", out)
        # The untouched definition file is not flagged.
        code, out, _ = self.run_cli("callees", "load")
        self.assertNotIn("STALE", out)

    def test_deleted_file_is_flagged_and_json_carries_reason(self) -> None:
        self.index()
        (self.repo / "app.py").unlink()
        _code, out, _ = self.run_cli("callers", "load", "--json")
        payload = json.loads(out)
        self.assertEqual(payload["call_sites"][0]["stale"], "file missing")

    def test_reindex_clears_stale(self) -> None:
        self.index()
        (self.repo / "app.py").write_text("\n" + APP, encoding="utf-8")
        self.index()
        _code, out, _ = self.run_cli("callers", "load")
        self.assertIn("app.py:7", out)
        self.assertNotIn("STALE", out)


class TestPublicRepoFirewallAndCompaction(unittest.TestCase):
    def test_public_repo_routes_map_to_zone_private_never_in_repo_hzm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / "audit_lane").mkdir()
            pub_repo = ws / "public_pkg"
            priv_repo = ws / "private_pkg"
            pub_repo.mkdir()
            priv_repo.mkdir()
            (pub_repo / "mod.py").write_text("def greet(x):\n    return len(str(x))\n", encoding="utf-8")
            (priv_repo / "mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
            (ws / "projects.json").write_text(
                json.dumps({
                    "projects": [
                        {"id": "pub-pkg", "path": "public_pkg", "visibility": "public"},
                        {"id": "priv-pkg", "path": "private_pkg", "visibility": "private"},
                    ]
                }),
                encoding="utf-8",
            )

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc_pub = code_map.main(["--root", str(ws), "--repo", str(pub_repo), "index"])
            self.assertEqual(rc_pub, 0, err.getvalue())
            expected_pub_map = ws / "audit_lane" / "seat_flags" / "pub-pkg" / "code_map.json"
            self.assertTrue(expected_pub_map.is_file())
            self.assertFalse((pub_repo / ".hzm").exists())

            # Querying by project ID finds the zone_private map cleanly
            out2, err2 = io.StringIO(), io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                rc_q = code_map.main(["--root", str(ws), "--repo", "pub-pkg", "callees", "greet"])
            self.assertEqual(rc_q, 0, err2.getvalue())
            self.assertIn("greet", out2.getvalue())

            # Private repo keeps in-repo .hzm/code_map.json via hzm_paths.hzm_state_dir
            out3, err3 = io.StringIO(), io.StringIO()
            with redirect_stdout(out3), redirect_stderr(err3):
                rc_priv = code_map.main(["--root", str(ws), "--repo", str(priv_repo), "index"])
            self.assertEqual(rc_priv, 0, err3.getvalue())
            self.assertTrue((priv_repo / ".hzm" / "code_map.json").is_file())

    def test_compact_json_and_builtin_filtering_with_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            (repo / "sample.py").write_text(
                "def compute(path, items):\n"
                "    raw = open(path).read()\n"
                "    return len(items) + path.open().tell() + int(raw)\n",
                encoding="utf-8",
            )
            map_path = repo / "compact.json"

            out = io.StringIO()
            with redirect_stdout(out):
                rc = code_map.main(["--repo", str(repo), "--map", str(map_path), "index"])
            self.assertEqual(rc, 0)
            raw_json = map_path.read_text(encoding="utf-8")
            # Compact single-line JSON (separators=(",", ":"))
            self.assertEqual(len(raw_json.splitlines()), 1)
            data = json.loads(raw_json)
            self.assertFalse(data["include_builtins"])
            callees = {c["callee"] for c in data["calls"]}
            # Bare builtins omitted by default; dotted attribute calls preserved
            self.assertNotIn("open", callees)
            self.assertNotIn("len", callees)
            self.assertNotIn("int", callees)
            self.assertIn("path.open", callees)

            # Opt-in --include-builtins restores bare builtins
            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = code_map.main(["--repo", str(repo), "--map", str(map_path), "index", "--include-builtins"])
            self.assertEqual(rc2, 0)
            data2 = json.loads(map_path.read_text(encoding="utf-8"))
            self.assertTrue(data2["include_builtins"])
            callees2 = {c["callee"] for c in data2["calls"]}
            self.assertIn("open", callees2)
            self.assertIn("len", callees2)
            self.assertIn("int", callees2)

    def test_summary_and_limit_across_queries_preserve_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            (repo / "helpers.py").write_text(HELPERS, encoding="utf-8")
            (repo / "app.py").write_text(APP, encoding="utf-8")
            (repo / "extra.py").write_text("import helpers\ndef g(x):\n    return helpers.dump(x)\n", encoding="utf-8")
            map_path = repo / "m.json"

            def _run(*argv: str) -> tuple[int, str, str]:
                o, e = io.StringIO(), io.StringIO()
                with redirect_stdout(o), redirect_stderr(e):
                    rc = code_map.main(["--repo", str(repo), "--map", str(map_path), *argv])
                return rc, o.getvalue(), e.getvalue()

            self.assertEqual(_run("index")[0], 0)

            # callers --limit 1 (text & json)
            rc, out, _ = _run("callers", "dump", "--limit", "1")
            self.assertEqual(rc, 0)
            self.assertIn("showing 1 of 3", out)
            rc, out, _ = _run("callers", "dump", "--limit", "1", "--json")
            payload = json.loads(out)
            self.assertEqual(len(payload["call_sites"]), 1)
            self.assertEqual(payload["total_call_sites"], 3)
            self.assertTrue(payload["truncated"])

            # Modify app.py so staleness shows in --summary
            (repo / "app.py").write_text("# edited\n" + APP, encoding="utf-8")
            rc, out, _ = _run("callers", "dump", "--summary", "--json")
            self.assertEqual(rc, 0)
            s_payload = json.loads(out)
            self.assertTrue(s_payload["summary"])
            self.assertEqual(s_payload["total_call_sites"], 3)
            by_file = {row["file"]: row for row in s_payload["by_file"]}
            self.assertEqual(by_file["app.py"]["stale"], "changed since indexing")
            self.assertIsNone(by_file["helpers.py"]["stale"])

            # callees --summary and --limit
            rc, out, _ = _run("callees", "run", "--summary", "--limit", "2", "--json")
            self.assertEqual(rc, 0)
            c_payload = json.loads(out)
            self.assertTrue(c_payload["summary"])
            self.assertEqual(len(c_payload["by_callee"]), 2)
            self.assertTrue(c_payload["truncated"])

            # impact --summary and --limit
            rc, out, _ = _run("impact", "helpers.py", "--summary", "--limit", "1", "--json")
            self.assertEqual(rc, 0)
            i_payload = json.loads(out)
            self.assertTrue(i_payload["summary"])
            self.assertEqual(i_payload["total_importing_files"], 2)
            self.assertEqual(len(i_payload["by_file"]), 1)
            self.assertTrue(i_payload["truncated"])

            # Invalid --limit 0 rejected cleanly
            rc, _, err = _run("callers", "dump", "--limit", "0")
            self.assertEqual(rc, code_map.EXIT_ERROR)
            self.assertIn("positive integer", err)


class TestRealTools(unittest.TestCase):
    """Smoke test: index this repo's own tools directory into a temp map."""

    def test_indexes_checked_in_tools(self) -> None:
        tools_dir = Path(__file__).resolve().parent
        data = code_map.index_repo(tools_dir.parent, [tools_dir])
        self.assertIn("tools/code_map.py", data["files"])
        self.assertEqual(data["errors"], [])
        callers = code_map.find_callers(data, "find_callers")
        self.assertTrue(any(c["file"] == "tools/test_code_map.py" for c in callers))


if __name__ == "__main__":
    unittest.main()
