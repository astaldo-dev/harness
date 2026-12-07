import io
import json
import re
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import agents, cli  # noqa: E402
from harness.store import DAY_MS, HarnessError, Store, shown_tasks  # noqa: E402


def repository() -> str:
    folder = tempfile.mkdtemp()
    subprocess.run(["git", "-C", folder, "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", folder, "-c", "user.email=t@x.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    return folder


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(tempfile.mkdtemp()))

    def test_a_task_goes_from_spec_to_done_and_never_skips_a_step_it_may_not(self):
        lead = self.store.new_lead("Billing")
        task = self.store.new_task("Retry failed charges", lead["id"])
        self.assertEqual((task["id"], task["phase"]), ("retry-failed-charges", "spec"))
        self.assertTrue((self.store.task_dir(task["id"]) / "spec.md").read_text().startswith("# Retry failed charges"))
        with self.assertRaises(HarnessError):
            self.store.set_phase(task["id"], "review")
        self.store.set_phase(task["id"], "working")
        self.store.set_phase(task["id"], "review")
        sent_back = self.store.set_phase(task["id"], "working", note="the test of CHF fails")
        self.assertEqual(sent_back["note"], "the test of CHF fails")
        self.store.set_phase(task["id"], "review")
        self.assertEqual(self.store.set_phase(task["id"], "done")["phase"], "done")
        with self.assertRaises(HarnessError):
            self.store.set_phase(task["id"], "working")

    def test_ids_are_unique_and_names_are_checked(self):
        first = self.store.new_task("Fix it")
        second = self.store.new_task("Fix it")
        self.assertEqual((first["id"], second["id"]), ("fix-it", "fix-it-2"))
        for bad in ["", " ", "x" * 201]:
            with self.assertRaises(HarnessError):
                self.store.new_task(bad)
        with self.assertRaises(HarnessError):
            self.store.task("../etc")
        with self.assertRaises(HarnessError):
            self.store.new_task("T", lead="lead-none")

    def test_a_question_for_the_owner_waits_until_the_task_moves_on(self):
        task = self.store.new_task("Choose")
        asked = self.store.ask_owner(task["id"], "Which currency?")
        self.assertEqual((asked["needs_owner"], asked["note"]), (True, "Which currency?"))
        self.assertFalse(self.store.set_phase(task["id"], "working")["needs_owner"])

    def test_only_the_current_session_of_each_role_is_kept(self):
        task = self.store.new_task("Work")
        self.store.set_session("task", task["id"], "worker", {"role": "worker", "agent": "claude", "pid": 1})
        self.store.set_session("task", task["id"], "worker", {"role": "worker", "agent": "claude", "pid": 2})
        self.assertEqual(self.store.task(task["id"])["sessions"], {"worker": {"role": "worker", "agent": "claude", "pid": 2}})
        record = json.dumps(self.store.task(task["id"]))
        for kept in ["tokens", "duration", "cost"]:
            self.assertNotIn(kept, record)

    def test_a_removed_lead_keeps_its_tasks_without_a_lead(self):
        lead = self.store.new_lead("Billing")
        other = self.store.new_lead("Search")
        mine = self.store.new_task("Retry", lead["id"])
        self.store.set_phase(mine["id"], "working")
        theirs = self.store.new_task("Index", other["id"])
        removed = self.store.remove_lead(lead["id"])
        self.assertEqual(removed, {"lead": lead["id"], "tasks": "keep", "kept": [mine["id"]], "deleted": []})
        self.assertEqual([item["id"] for item in self.store.leads()], [other["id"]])
        self.assertIsNone(self.store.task(mine["id"])["lead"])
        self.assertEqual(self.store.task(mine["id"])["phase"], "working")
        self.assertEqual(self.store.task(theirs["id"])["lead"], other["id"])

    def test_a_removed_lead_can_take_its_tasks_but_only_the_folders_in_the_state(self):
        lead = self.store.new_lead("Billing")
        spec = self.store.new_task("Retry", lead["id"])
        done = self.store.new_task("Refund", lead["id"])
        self.store.set_phase(done["id"], "done")
        other = self.store.new_task("Index")
        worktree = self.store.root / "worktrees" / spec["id"]
        worktree.mkdir(parents=True)
        removed = self.store.remove_lead(lead["id"], tasks="delete")
        self.assertEqual(sorted(removed["deleted"]), sorted([spec["id"], done["id"]]))
        self.assertEqual([task["id"] for task in self.store.tasks()], [other["id"]])
        self.assertFalse(self.store.task_dir(spec["id"]).exists())
        self.assertTrue(worktree.is_dir())
        self.assertEqual(self.store.leads(), [])

    def test_a_lead_is_not_removed_with_tasks_a_worker_or_reviewer_may_work_on(self):
        lead = self.store.new_lead("Billing")
        working = self.store.new_task("Retry", lead["id"])
        self.store.set_phase(working["id"], "working")
        review = self.store.new_task("Refund", lead["id"])
        self.store.set_phase(review["id"], "working")
        self.store.set_phase(review["id"], "review")
        idle = self.store.new_task("Later", lead["id"])
        before = self.store.status()
        with self.assertRaises(HarnessError) as refused:
            self.store.remove_lead(lead["id"], tasks="delete")
        self.assertIn(working["id"], str(refused.exception))
        self.assertIn(review["id"], str(refused.exception))
        self.assertNotIn(idle["id"], str(refused.exception))
        self.assertEqual(self.store.status(), before)

    def test_removing_an_unknown_lead_or_with_another_choice_is_refused(self):
        with self.assertRaises(HarnessError):
            self.store.remove_lead("lead-none")
        lead = self.store.new_lead("Billing")
        with self.assertRaises(HarnessError):
            self.store.remove_lead(lead["id"], tasks="move")
        self.assertEqual(len(self.store.leads()), 1)

    def test_a_task_records_when_it_is_done(self):
        task = self.store.new_task("Retry")
        self.assertNotIn("done_at", self.store.set_phase(task["id"], "working"))
        with mock.patch("harness.store.now", return_value=1_000):
            done = self.store.set_phase(task["id"], "done")
        self.assertEqual((done["done_at"], done["updated"]), (1_000, 1_000))
        # Done again (the same phase) keeps when it was done first.
        with mock.patch("harness.store.now", return_value=2_000):
            self.assertEqual(self.store.set_phase(task["id"], "done")["done_at"], 1_000)

    def test_the_window_of_done_tasks_is_30_days_unless_set(self):
        self.assertEqual(self.store.settings(), {"done_days": 30})
        self.assertEqual(self.store.set_done_days(7), {"done_days": 7})
        self.assertEqual(Store(self.store.root).settings(), {"done_days": 7})
        self.assertEqual(self.store.set_done_days(None), {"done_days": None})
        self.assertIsNone(json.loads((self.store.root / "settings.json").read_text())["done_days"])
        for bad in [0, 3651, -1, 1.5, "7", True]:
            with self.assertRaises(HarnessError):
                self.store.set_done_days(bad)
        self.assertEqual(self.store.settings(), {"done_days": None})
        # A file the harness did not write: the default, the windows go on.
        (self.store.root / "settings.json").write_text("not json")
        self.assertEqual(self.store.settings(), {"done_days": 30})
        (self.store.root / "settings.json").write_text('{"done_days": "many"}')
        self.assertEqual(self.store.settings(), {"done_days": 30})

    def test_the_windows_show_the_open_tasks_and_the_done_ones_in_the_window(self):
        at = 100 * DAY_MS
        tasks = [
            {"id": "open", "phase": "working", "updated": 0},
            {"id": "recent", "phase": "done", "done_at": at - 2 * DAY_MS, "updated": 0},
            {"id": "old", "phase": "done", "done_at": at - 40 * DAY_MS, "updated": at},
            # Done before `done_at` was recorded: its `updated`.
            {"id": "legacy-recent", "phase": "done", "updated": at - DAY_MS},
            {"id": "legacy-old", "phase": "done", "updated": at - 31 * DAY_MS},
        ]
        ids = lambda days: [task["id"] for task in shown_tasks(tasks, days, at)]
        self.assertEqual(ids(30), ["open", "recent", "legacy-recent"])
        self.assertEqual(ids(1), ["open", "legacy-recent"])
        self.assertEqual(ids(None), [task["id"] for task in tasks])
        # Through the store, with its settings.
        old = self.store.new_task("Old")
        with mock.patch("harness.store.now", return_value=1_000):
            self.store.set_phase(old["id"], "done")
        fresh = self.store.new_task("Fresh")
        self.store.set_phase(fresh["id"], "done")
        waiting = self.store.new_task("Waiting")
        self.assertEqual([task["id"] for task in self.store.shown_tasks()], [fresh["id"], waiting["id"]])
        self.store.set_done_days(None)
        self.assertEqual(len(self.store.shown_tasks()), 3)
        self.assertEqual(len(self.store.tasks()), 3, "the window hides, it deletes nothing")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"HARNESS_STATE": self.state, "HARNESS_NO_AUTOSTART": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def harness(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_a_task_gets_a_worktree_on_a_branch_of_its_own(self):
        repo = repository()
        _, lead, _ = self.harness("lead", "new", "Billing", "--dir", repo)
        _, task, _ = self.harness("task", "new", "Retry failed charges", "--lead", lead, "--repo", repo)
        code, folder, _ = self.harness("task", "worktree", task)
        self.assertEqual(code, 0)
        self.assertEqual(subprocess.run(["git", "-C", folder, "branch", "--show-current"], capture_output=True, text=True).stdout.strip(), f"harness/{task}")
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["base"], shown["branch"], shown["worktree"]), ("main", f"harness/{task}", folder))
        # Again: the same worktree.
        self.assertEqual(self.harness("task", "worktree", task)[1], folder)

    def test_says_what_is_wrong_with_exit_code_1(self):
        code, _, err = self.harness("task", "phase", "nothing", "done")
        self.assertEqual(code, 1)
        self.assertIn("no task nothing", err)
        _, task, _ = self.harness("task", "new", "No repository")
        code, _, err = self.harness("task", "worktree", task)
        self.assertEqual(code, 1)
        self.assertIn("no repository", err)

    def test_a_lead_is_removed_with_its_tasks_kept_or_deleted(self):
        _, lead, _ = self.harness("lead", "new", "Billing")
        _, task, _ = self.harness("task", "new", "Retry", "--lead", lead)
        code, out, _ = self.harness("lead", "remove", lead)
        self.assertEqual(code, 0)
        self.assertIn(f"lead {lead} is removed", out)
        self.assertIn(f"{task}\tkept without a lead", out)
        self.assertIsNone(json.loads(self.harness("task", "show", task)[1])["lead"])
        _, lead, _ = self.harness("lead", "new", "Search")
        _, task, _ = self.harness("task", "new", "Index", "--lead", lead)
        self.harness("task", "phase", task, "working")
        code, _, err = self.harness("lead", "remove", lead, "--tasks", "delete")
        self.assertEqual(code, 1)
        self.assertIn(task, err)
        self.harness("task", "phase", task, "done")
        code, out, _ = self.harness("lead", "remove", lead, "--tasks", "delete")
        self.assertEqual(code, 0)
        self.assertIn(f"{task}\tdeleted", out)
        self.assertEqual(self.harness("task", "show", task)[0], 1)
        code, _, err = self.harness("lead", "remove", lead)
        self.assertEqual(code, 1)
        self.assertIn(f"no lead {lead}", err)

    def test_settings_shows_and_sets_how_long_done_tasks_show(self):
        self.assertEqual(self.harness("settings"), (0, "done-days\t30", ""))
        self.assertEqual(self.harness("settings", "done-days", "7"), (0, "done-days\t7", ""))
        self.assertEqual(self.harness("settings"), (0, "done-days\t7", ""))
        self.assertEqual(self.harness("settings", "done-days", "all"), (0, "done-days\tall", ""))
        for bad in ["0", "3651", "x", "-3", "1.5"]:
            code, _, err = self.harness("settings", "done-days", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("days", err)
        self.assertEqual(self.harness("settings")[1], "done-days\tall")
        # status and task list show every task, done or not.
        _, task, _ = self.harness("task", "new", "Old")
        self.harness("task", "phase", task, "done")
        self.harness("settings", "done-days", "1")
        with mock.patch("harness.store.now", return_value=10**15):
            self.assertIn(task, self.harness("task", "list")[1])
            self.assertIn(task, self.harness("status")[1])

    def test_notes_are_made_sent_delivered_and_resolved_from_the_command_line(self):
        _, lead, _ = self.harness("lead", "new", "Billing")
        code, note, _ = self.harness("note", "new", "Retry charges", "--body", "Twice\nthen stop", "--color", "green")
        self.assertEqual(code, 0)
        self.assertEqual(self.harness("note", "list")[1], f"{note}\tdraft\t-\tRetry charges")
        self.assertIn("No note waits", self.harness("note", "inbox", lead)[1])
        code, out, _ = self.harness("note", "send", note, "--lead", lead, "--extra", "Ask about CHF")
        self.assertEqual((code, out), (0, f"{note}\twaiting\t{lead}\tRetry charges"))
        self.assertEqual(json.loads(self.harness("note", "list", "--lead", lead, "--json")[1])[0]["id"], note)
        self.assertEqual(self.harness("note", "list", "--lead", "lead-other")[1], "")
        code, out, _ = self.harness("note", "inbox", lead)
        self.assertEqual(code, 0)
        for part in ("Retry charges", note, "Twice\nthen stop", "Ask about CHF", "harness note done"):
            self.assertIn(part, out)
        self.assertEqual(json.loads(self.harness("note", "show", note)[1])["state"], "delivered")
        self.assertIn("No note waits", self.harness("note", "inbox", lead)[1])
        code, out, _ = self.harness("note", "done", note, "--result", "Two tasks")
        self.assertEqual((code, out), (0, f"{note}\tresolved\t{lead}\tRetry charges"))
        self.assertEqual(json.loads(self.harness("note", "show", note)[1])["result"], "Two tasks")
        self.assertEqual(self.harness("note", "remove", note)[0], 0)
        code, _, err = self.harness("note", "show", note)
        self.assertEqual(code, 1)
        self.assertIn(f"no note {note}", err)
        self.assertEqual(self.harness("note", "new", " ")[0], 1)
        self.assertEqual(self.harness("note", "send", "note-00000000", "--lead", lead)[0], 1)
        self.assertEqual(self.harness("note", "inbox", "lead-none")[0], 1)

    def test_waiting_for_a_note_ends_when_one_comes(self):
        _, lead, _ = self.harness("lead", "new", "Billing")
        _, note, _ = self.harness("note", "new", "Look at this")
        looks = []

        def sleep(_):
            looks.append(1)
            if len(looks) == 2:
                Store().send_note(note, lead)

        with mock.patch("time.sleep", side_effect=sleep) as slept:
            code, out, _ = self.harness("note", "wait", lead)
        self.assertEqual(code, 0)
        self.assertEqual(len(looks), 2)
        self.assertEqual(slept.call_args.args[0], cli.WAIT_S)
        self.assertIn("Look at this", out)
        self.assertEqual(json.loads(self.harness("note", "show", note)[1])["state"], "delivered")
        # One that waits already: at once.
        self.harness("note", "send", note, "--lead", lead)
        with mock.patch("time.sleep") as slept:
            self.assertEqual(self.harness("note", "wait", lead)[0], 0)
        slept.assert_not_called()
        self.assertEqual(self.harness("note", "wait", "lead-none")[0], 1)

    def test_the_first_message_of_a_lead_says_how_many_notes_wait_for_it(self):
        store = Store()
        lead = store.new_lead("Billing")["id"]
        text, _, env = cli.prompt_for(store, "lead", lead)
        self.assertNotIn("note", text)
        for title in ("A", "B"):
            store.send_note(store.new_note(title)["id"], lead)
        text, _, env = cli.prompt_for(store, "lead", lead)
        self.assertIn("2 notes from the owner wait for you", text)
        self.assertIn('harness note inbox "$HARNESS_LEAD"', text)
        self.assertEqual(env["HARNESS_LEAD"], lead)

    def test_a_worker_on_a_task_in_spec_makes_its_worktree_and_starts_the_work(self):
        repo = repository()
        _, task, _ = self.harness("task", "new", "Retry", "--repo", repo)
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        with mock.patch("os.execvp"):
            self.assertEqual(self.harness("run", "worker", task)[0], 0)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["phase"], shown["branch"]), ("working", f"harness/{task}"))
        self.assertTrue(Path(shown["worktree"]).is_dir())

    def test_a_role_starts_its_agent_in_the_folder_of_its_task_with_its_first_message(self):
        repo = repository()
        _, task, _ = self.harness("task", "new", "Retry", "--repo", repo)
        folder = self.harness("task", "worktree", task)[1]
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        with mock.patch("os.execvp") as start:
            self.assertEqual(self.harness("run", "worker", task)[0], 0)
        program, line = start.call_args.args
        self.assertEqual((program, line[:3]), ("claude", ["claude", "--agent", "harness:worker"]))
        self.assertIn(f"harness task phase {task} review", line[3])
        self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(folder))
        self.assertEqual(os.environ["HARNESS_TASK"], task)
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["sessions"]["worker"]["pid"], os.getpid())
        with mock.patch("os.execvp") as start:
            self.harness("run", "reviewer", task)
        self.assertIn(f"diff main...harness/{task}", start.call_args.args[1][3])


class NoteStoreTest(unittest.TestCase):
    """The owner's notes: a draft, sent to a lead, delivered, resolved."""

    def setUp(self):
        self.store = Store(Path(tempfile.mkdtemp()))
        self.lead = self.store.new_lead("Billing")["id"]

    def test_a_note_goes_from_draft_to_resolved_and_can_go_to_another_lead(self):
        note = self.store.new_note("  Retry  the charges ", "Line one\nLine two", "pink")
        self.assertRegex(note["id"], r"^note-[0-9a-f]{8}$")
        self.assertEqual((note["title"], note["body"], note["color"], note["state"], note["lead"]),
                         ("Retry the charges", "Line one\nLine two", "pink", "draft", None))
        self.assertEqual(self.store.new_note("Plain")["color"], "yellow")
        changed = self.store.update_note(note["id"], body="Only one line", color="blue")
        self.assertEqual((changed["title"], changed["body"], changed["color"]), ("Retry the charges", "Only one line", "blue"))
        with self.assertRaises(HarnessError):
            self.store.resolve_note(note["id"])
        sent = self.store.send_note(note["id"], self.lead, "  by Friday ")
        self.assertEqual((sent["state"], sent["lead"], sent["extra"]), ("waiting", self.lead, "by Friday"))
        self.assertIsInstance(sent["sent"], int)
        self.assertEqual([n["id"] for n in self.store.deliver_notes(self.lead)], [note["id"]])
        self.assertEqual(self.store.note(note["id"])["state"], "delivered")
        self.assertEqual(self.store.deliver_notes(self.lead), [])
        resolved = self.store.resolve_note(note["id"], "two tasks")
        self.assertEqual((resolved["state"], resolved["result"]), ("resolved", "two tasks"))
        other = self.store.new_lead("Search")["id"]
        again = self.store.send_note(note["id"], other)
        self.assertEqual((again["state"], again["lead"], again["extra"], again["result"]), ("waiting", other, None, None))
        self.assertEqual([n["id"] for n in self.store.notes(other)], [note["id"]])
        self.assertEqual(self.store.notes(self.lead), [])
        self.store.remove_note(note["id"])
        self.assertEqual(len(self.store.notes()), 1)
        with self.assertRaises(HarnessError):
            self.store.note(note["id"])

    def test_wrong_notes_are_refused(self):
        note = self.store.new_note("Fine")["id"]
        for bad in [lambda: self.store.new_note(""), lambda: self.store.new_note("x" * 201),
                    lambda: self.store.new_note("T", "x" * 20001), lambda: self.store.new_note("T", color="red"),
                    lambda: self.store.update_note(note, title=" "), lambda: self.store.update_note(note, body=5),
                    lambda: self.store.send_note(note, "lead-none"), lambda: self.store.send_note("note-zz", self.lead),
                    lambda: self.store.note("../leads/x"), lambda: self.store.remove_note("note-00000000"),
                    lambda: self.store.deliver_notes("lead-none"),
                    lambda: self.store.send_note(note, self.lead, "x" * 20001)]:
            with self.assertRaises(HarnessError):
                bad()
        self.assertEqual(self.store.note(note)["state"], "draft")

    def test_a_removed_lead_gives_its_notes_back_as_drafts(self):
        waiting, delivered, resolved = (self.store.new_note(title)["id"] for title in ("A", "B", "C"))
        for note in (waiting, delivered, resolved):
            self.store.send_note(note, self.lead, "extra")
            if note != waiting:
                self.store.deliver_notes(self.lead)
        self.store.resolve_note(resolved, "done")
        self.store.remove_lead(self.lead)
        for note in (waiting, delivered):
            record = self.store.note(note)
            self.assertEqual((record["state"], record["lead"], record["extra"], record["sent"]), ("draft", None, None, None))
        self.assertEqual(self.store.note(resolved)["state"], "resolved")


class BackgroundTest(unittest.TestCase):
    """A task moved on starts its role in the background; what fails waits for the lead."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"HARNESS_STATE": self.state, "CLAUDE_CODE_SESSION_ID": "lead-session"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("HARNESS_NO_AUTOSTART", None)
        self.store = Store()
        self.repo = repository()
        self.task = self.store.new_task("Retry failed charges", repo=self.repo)["id"]

    def test_working_starts_the_worker_and_review_the_reviewer(self):
        calls = []

        real = subprocess.run

        def run(line, **kwargs):
            if line[0] == "git":
                return real(line, **kwargs)
            calls.append((line, kwargs))
            return subprocess.CompletedProcess(line, 0, "backgrounded · 1a2b3c4d · worker\n", "")

        with mock.patch("subprocess.run", side_effect=run):
            cli.move(self.store, self.task, "working", None)
            line, kwargs = calls[-1]
            self.assertEqual(line[:6], ["claude", "--bg", "--name", f"worker-{self.task}", "--agent", "harness:worker"])
            self.assertIn("--permission-mode", line)
            task = self.store.task(self.task)
            self.assertEqual(kwargs["cwd"], task["worktree"])
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", kwargs["env"], "a session started from the lead's is its own")
            self.assertEqual(kwargs["env"]["HARNESS_TASK"], self.task)
            self.assertEqual(task["sessions"]["worker"], {"role": "worker", "agent": "claude", "session": "1a2b3c4d", "background": True})
            cli.move(self.store, self.task, "review", None)
        self.assertEqual(calls[-1][0][5], "harness:reviewer")
        self.assertEqual(self.store.task(self.task)["phase"], "review")

    def test_a_role_that_does_not_start_waits_for_the_lead(self):
        real = subprocess.run

        def run(line, **kwargs):
            if line[0] == "git":
                return real(line, **kwargs)
            return subprocess.CompletedProcess(line, 1, "", "not logged in")

        with mock.patch("subprocess.run", side_effect=run):
            with self.assertRaises(HarnessError):
                cli.move(self.store, self.task, "working", None)
        task = self.store.task(self.task)
        self.assertEqual((task["phase"], task["needs_owner"]), ("working", True))
        self.assertIn("not logged in", task["note"])


class ClaudeTest(unittest.TestCase):
    def test_the_roles_become_a_plugin_and_the_reviewer_cannot_write(self):
        target = Path(tempfile.mkdtemp())
        agents.Claude().install_files(target, "1.2.3")
        market = json.loads((target / ".claude-plugin" / "marketplace.json").read_text())
        self.assertEqual(market["plugins"], [{"name": "harness", "source": "./plugins/harness"}])
        plugin = target / "plugins" / "harness"
        self.assertEqual(json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["version"], "1.2.3")
        reviewer = (plugin / "agents" / "reviewer.md").read_text()
        self.assertIn("disallowedTools: Edit, Write, NotebookEdit", reviewer)
        self.assertNotIn("disallowedTools", (plugin / "agents" / "worker.md").read_text())
        self.assertIn("You are a **reviewer**", reviewer)

    def test_installing_runs_claude_and_takes_a_marketplace_that_is_there(self):
        calls = []

        def run(line, **_):
            calls.append(line)
            failed = line[2] == "marketplace"
            return subprocess.CompletedProcess(line, 1 if failed else 0, "", "already added" if failed else "")

        with mock.patch("shutil.which", return_value="/usr/bin/claude"), mock.patch("subprocess.run", side_effect=run):
            agents.run_commands(agents.Claude().install_commands(Path("/m")))
        self.assertEqual(calls[1], ["claude", "plugin", "install", "harness@panesmith-harness", "--scope", "user"])


class PrivacyTest(unittest.TestCase):
    """Nothing in the repository names a person, an employer or their projects."""

    def test_the_repository_is_in_english_and_names_no_one(self):
        root = Path(__file__).resolve().parent.parent
        for path in root.rglob("*"):
            # This test names what it looks for; the license names the company.
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts or path.name == "LICENSE" or path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for word in ["ž", "ť", "ľ", "č"]:
                self.assertNotIn(word, text.lower(), f"{path.relative_to(root)} has {word!r}")
            # No e-mail address but those of examples.
            for address in re.findall(r"[\w.+-]+@[A-Za-z][\w-]*(?:\.[A-Za-z][\w-]*)+", text):
                self.assertRegex(address, r"@(example\.com|[\w.-]+\.test)$", f"{path.relative_to(root)} has {address!r}")


if __name__ == "__main__":
    unittest.main()
