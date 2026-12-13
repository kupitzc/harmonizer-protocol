"""Exercise the owner notebook using synthetic records and disposable homes only.

Run from flagship with python -B -m unittest discover -s tests -p test_personal.py.
The two homes simulate account selection. No real account or provider is used.
"""

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "cockpit/tools/personal.py"
SPEC = importlib.util.spec_from_file_location("cockpit_personal", SOURCE)
personal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(personal)

PROJECT, SEAT, RUN = "atlas", "builder-3", "run-5"
BASIS = "private-synthetic-source-77"
GUIDANCE = "State the denominator first."
LIMIT = "Only for survey summaries."


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


@unittest.skipUnless(os.name == "posix", "The owner notebook requires POSIX.")
class PersonalTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.first, self.second = root / "first", root / "second"
        for home in (self.first, self.second):
            home.mkdir(mode=0o700)
        self.home = self.enterContext(patch.object(personal, "local_home"))
        self.home.return_value = (self.first, os.getuid())
        self.folder = self.first / ".human-ai-cockpit"
        self.file = self.folder / "notes.json"

    def notebook(self, create=False):
        return closing(personal.Notes(create=create))

    def cli(self, *args, answer=""):
        out = FakeTerminal()
        with patch.multiple(
            sys,
            argv=["personal.py", *args],
            stdin=FakeTerminal(answer),
            stdout=out,
            stderr=FakeTerminal(),
        ):
            personal.main()
        return out.getvalue()

    def confirmed(self, text=GUIDANCE):
        with self.notebook(create=True) as notes:
            key = notes.propose(PROJECT, "reasoning", text, BASIS, LIMIT)
            notes.change(key, "confirm")
            return key

    def test_same_project_and_seat_do_not_select_another_home(self):
        first_key = self.confirmed()
        self.home.return_value = (self.second, os.getuid())
        with self.notebook(create=True) as second:
            self.assertEqual(second.cards, {})
            with self.assertRaises(KeyError):
                second.excerpt(first_key, PROJECT, SEAT, RUN)
            second_key = second.propose(PROJECT, "writing", "Use a table.", "example", LIMIT)
            second.change(second_key, "confirm")
            self.assertEqual(
                second.excerpt(second_key, PROJECT, SEAT, RUN)["guidance"], "Use a table."
            )
        self.home.return_value = (self.first, os.getuid())
        with self.notebook() as first:
            self.assertEqual(first.excerpt(first_key, PROJECT, SEAT, RUN)["guidance"], GUIDANCE)
            with self.assertRaises(KeyError):
                first.excerpt(second_key, PROJECT, SEAT, RUN)

    def test_returning_owner_must_deliberately_preview_for_new_run(self):
        key_a = self.confirmed()
        saved_a = self.file.read_bytes()
        first = self.cli("show", PROJECT, key_a, SEAT, RUN)
        self.assertIn(GUIDANCE, first)
        self.assertIn(RUN, first)
        self.assertEqual(self.file.read_bytes(), saved_a)

        self.home.return_value = (self.second, os.getuid())
        key_b = self.confirmed("Use a table.")
        saved_b = (self.second / self.folder.name / self.file.name).read_bytes()
        with self.assertRaises(KeyError):
            self.cli("show", PROJECT, key_a, SEAT, RUN)
        second = self.cli("show", PROJECT, key_b, SEAT, RUN)
        self.assertIn("Use a table.", second)
        self.assertNotIn(GUIDANCE, second)
        self.assertEqual((self.second / self.folder.name / self.file.name).read_bytes(), saved_b)

        self.home.return_value = (self.first, os.getuid())
        self.assertEqual(self.cli("list", PROJECT).strip(), f"{key_a} reasoning confirmed")
        returned = self.cli("show", PROJECT, key_a, SEAT, "next-run")
        self.assertIn(GUIDANCE, returned)
        self.assertIn("next-run", returned)
        for excluded in (RUN, BASIS, "Use a table."):
            self.assertNotIn(excluded, returned)
        self.assertEqual(self.file.read_bytes(), saved_a)

    def test_suspend_requires_exact_confirmation_and_blocks_until_reconfirmed(self):
        key = self.confirmed()
        saved = self.file.read_bytes()
        self.cli("suspend", key, answer="yes\n")
        self.assertEqual(self.file.read_bytes(), saved)
        reply = self.cli("suspend", key, answer="suspend\n")
        self.assertIn(GUIDANCE, reply)
        self.assertIn("Saved locally.", reply)
        self.assertEqual(self.cli("list", PROJECT).strip(), f"{key} reasoning pending")
        with self.notebook() as notes:
            self.assertNotIn("date", notes.cards[key])
            with self.assertRaises(ValueError):
                notes.change(key, "suspend")
        for run in (RUN, "next-run"):
            with self.assertRaises(PermissionError):
                self.cli("show", PROJECT, key, SEAT, run)
        self.cli("confirm", key, answer="confirm\n")
        self.assertIn(GUIDANCE, self.cli("show", PROJECT, key, SEAT, "next-run"))

    def test_project_and_seat_use_workspace_bounds_while_run_and_key_stay_short(self):
        project, seat, run = "atlas." + "b" * 58, "s" * 64, "x" * 50
        with self.notebook(create=True) as notes:
            key = notes.propose(project, "reasoning", GUIDANCE, BASIS, LIMIT)
            notes.change(key, "confirm")
        self.assertIn(key, self.cli("list", project))
        preview = self.cli("show", project, key, seat, run)
        for value in (project, seat, run):
            self.assertIn(value, preview)
        for args in [
            ("list", project + "b"),
            ("show", project, key, seat + "s", run),
            ("show", project, key, seat, run + "x"),
            ("forget", "a" * 51),
            ("show", project, key, seat, "run.v2"),
            ("confirm", "key.v2"),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.cli(*args)

    def test_bad_labels_rejected_before_notebook_access(self):
        for args in [
            ("list", " atlas"),
            ("propose", "atlas ", "data"),
            ("list", "con.doc"),
            ("list", "com1"),
            ("list", ".atlas"),
            ("show", PROJECT, "key", "nul", RUN),
            ("show", PROJECT, "key", "a.b", RUN),
            ("show", PROJECT, "key", SEAT + " ", RUN),
            ("show", PROJECT, "key", SEAT, " run"),
            ("suspend", " key"),
            ("forget", "key\n"),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.cli(*args)
        self.home.assert_not_called()

    def test_only_confirmed_wording_and_scope_reach_the_preview(self):
        with self.notebook(create=True) as notes:
            key = notes.propose(PROJECT, "reasoning", GUIDANCE, BASIS, LIMIT)
            with self.assertRaises(PermissionError):
                notes.excerpt(key, PROJECT, SEAT, RUN)
            notes.change(key, "confirm")
            preview = notes.excerpt(key, PROJECT, SEAT, RUN)
            self.assertEqual(
                preview,
                {
                    "project": PROJECT,
                    "seat": SEAT,
                    "run": RUN,
                    "use": "Guidance for this task only. No delegated authority.",
                    "lane": "reasoning",
                    "guidance": GUIDANCE,
                    "limit": LIMIT,
                },
            )
            self.assertNotIn(BASIS, json.dumps(preview))
            with self.assertRaises(PermissionError):
                notes.excerpt(key, "elsewhere", SEAT, RUN)

    def test_forget_prevents_future_previews_after_reopen(self):
        key = self.confirmed()
        with self.notebook() as notes:
            notes.change(key, "forget")
        with self.notebook() as notes, self.assertRaises(KeyError):
            notes.excerpt(key, PROJECT, SEAT, RUN)
        self.assertNotIn(BASIS, self.file.read_text(encoding="utf-8"))

    def test_bad_scope_or_content_is_refused(self):
        key = self.confirmed()
        saved = self.file.read_bytes()
        with self.notebook() as notes:
            for args in [
                ("../atlas", SEAT, RUN),
                (PROJECT, "other seat", RUN),
                (PROJECT, SEAT, ""),
                (PROJECT, SEAT, "a" * 51),
            ]:
                with self.subTest(scope=args), self.assertRaises(ValueError):
                    notes.excerpt(key, *args)
            for lane, text in [
                ("unlisted", "x"),
                ("data", "line\nbreak"),
                ("data", " "),
                ("knowledge", "x" * 401),
            ]:
                with self.subTest(lane=lane, text=text), self.assertRaises(ValueError):
                    notes.propose(PROJECT, lane, text, BASIS, LIMIT)
        self.assertEqual(saved, self.file.read_bytes())

    def test_group_and_world_cannot_read_notebook(self):
        self.confirmed()
        for path, mode in [(self.folder, 0o700), (self.file, 0o600)]:
            with self.subTest(path=path.name):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                path.chmod(mode | 0o044)
                with self.assertRaises(PermissionError):
                    self.notebook()
                path.chmod(mode)
        self.first.chmod(0o770)
        with self.assertRaises(PermissionError):
            self.notebook()

    def test_foreign_ownership_is_rejected(self):
        self.confirmed()
        self.home.return_value = (self.first, os.getuid() + 1)
        with self.assertRaises(PermissionError):
            self.notebook()
        self.home.return_value = (self.first, os.getuid())
        records = json.loads(self.file.read_text(encoding="utf-8"))
        records["owner"] += 1
        self.file.write_text(json.dumps(records), encoding="utf-8")
        with self.assertRaises(PermissionError):
            self.notebook()

    def test_symlink_to_another_home_or_its_notebook_fails(self):
        self.confirmed()
        alias = self.second / "alias"
        alias.symlink_to(self.first, target_is_directory=True)
        self.home.return_value = (alias, os.getuid())
        with self.assertRaises(PermissionError):
            self.notebook()
        self.home.return_value = (self.second, os.getuid())
        (self.second / self.folder.name).symlink_to(self.folder, target_is_directory=True)
        with self.assertRaises(PermissionError):
            self.notebook()

    def test_linked_note_files_are_rejected(self):
        self.confirmed()
        original = self.file.rename(self.second / "original")
        self.file.symlink_to(original)
        with self.assertRaises(PermissionError):
            self.notebook()
        self.file.unlink()
        self.file.hardlink_to(original)
        with self.assertRaises(PermissionError):
            self.notebook()

    def test_git_parent_stops_creation(self):
        (self.first / ".git").write_text("gitdir: example", encoding="utf-8")
        with self.assertRaises(PermissionError):
            self.notebook(create=True)
        self.assertFalse(self.folder.exists())

    def test_exclusive_lock_is_released_on_close(self):
        with self.notebook(create=True), self.assertRaises(BlockingIOError):
            self.notebook()
        with self.notebook() as reopened:
            self.assertEqual(reopened.cards, {})

    def test_redirected_preview_stops_before_access(self):
        args = ["personal.py", "show", PROJECT, "sample", SEAT, RUN]
        with (
            patch.object(sys, "argv", args),
            patch.object(sys, "stdout", io.StringIO()),
            self.assertRaises(PermissionError),
        ):
            personal.main()
        self.home.assert_not_called()


if __name__ == "__main__":
    unittest.main()
