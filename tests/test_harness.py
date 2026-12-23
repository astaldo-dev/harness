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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness import agents, cli  # noqa: E402
from harness.store import DAY_MS, MAX_ITERATIONS, HarnessError, Store, shown_tasks, stopped  # noqa: E402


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
            self.store.set_phase(task["id"], "delivery")
        self.store.set_phase(task["id"], "working")
        self.store.set_phase(task["id"], "delivery")
        sent_back = self.store.set_phase(task["id"], "working", note="the test of CHF fails")
        self.assertEqual(sent_back["note"], "the test of CHF fails")
        self.store.set_phase(task["id"], "delivery")
        self.assertEqual(self.store.set_phase(task["id"], "done")["phase"], "done")
        for phase in ("working", "delivery", "spec"):
            with self.assertRaises(HarnessError) as refused:
                self.store.set_phase(task["id"], phase)
        self.assertIn("reopen", str(refused.exception))

    def test_each_turn_of_the_worker_is_an_iteration_and_says_who_sent_it_back(self):
        task = self.store.new_task("Retry")["id"]
        self.assertNotIn("iteration", self.store.task(task))
        first = self.store.set_phase(task, "working")
        self.assertEqual((first["iteration"], first.get("note_from")), (1, None))
        self.store.set_phase(task, "delivery")
        fix = self.store.set_phase(task, "working", "the test of CHF fails", "reviewer")
        self.assertEqual((fix["iteration"], fix["note_from"], fix["request"], fix["note"]),
                         (2, "reviewer", "the test of CHF fails", "the test of CHF fails"))
        # An answer to the worker's question in the same iteration.
        answer = self.store.set_phase(task, "working", "use CHF", "owner")
        self.assertEqual((answer["iteration"], answer["request"], answer["note"]), (2, "the test of CHF fails", "use CHF"))
        delivered = self.store.set_phase(task, "delivery")
        self.assertEqual((delivered["iteration"], delivered["note"], delivered["request"]), (2, None, "the test of CHF fails"))
        approved = self.store.approve(task, "the tests pass")
        more = self.store.set_phase(task, "working", "also log the retries")
        self.assertEqual((more["iteration"], more["note_from"], more["approved"]), (3, "owner", False))
        # Back to the spec and on again: the same iteration.
        self.store.set_phase(task, "spec")
        self.assertEqual(self.store.set_phase(task, "working")["iteration"], 3)
        with self.assertRaises(HarnessError):
            self.store.set_phase(task, "working", "x", "lead")
        self.assertTrue(approved["approved"])

    def sent_back(self, task: str, note: str = "fix it", verdict: str = "converges", why: str = "one test is left") -> dict:
        """The worker hands the task over and its reviewer sends it back."""
        self.store.set_phase(task, "delivery")
        return self.store.set_phase(task, "working", note, "reviewer", verdict, why)

    def test_the_fifth_iteration_of_a_series_starts_and_the_sixth_does_not(self):
        task = self.store.new_task("Retry")["id"]
        self.store.set_phase(task, "working")
        for number in range(2, MAX_ITERATIONS + 1):
            back = self.sent_back(task, f"fix {number}")
            self.assertEqual((back["phase"], back["iteration"], back["needs_owner"]), ("working", number, False))
        self.assertEqual(back["iteration"], 5)
        held = self.sent_back(task, "the CHF test fails", why="only CHF is left")
        self.assertEqual((held["phase"], held["iteration"], held["approved"], held["needs_owner"]), ("delivery", 5, False, True))
        self.assertTrue(stopped(held))
        self.assertEqual(held["note"], "The worker reached the limit of 5 iterations.\nWhy: only CHF is left\n"
                                       "Still to fix: the CHF test fails")
        self.assertEqual([item["iteration"] for item in held["rounds"]], [1, 2, 3, 4, 5])
        # Its reviewer does not get past it by sending it back once more.
        with self.assertRaises(HarnessError):
            self.store.set_phase(task, "working", "fix it", "reviewer", "converges", "again")
        self.assertEqual(len(self.store.task(task)["rounds"]), 5)

    def test_the_lead_or_the_owner_starts_a_new_series_and_an_answer_does_not(self):
        task = self.store.new_task("Retry")["id"]
        self.store.set_phase(task, "working")
        for _ in range(5):
            self.sent_back(task)
        on = self.store.set_phase(task, "working", "the spec says CHF now", "owner")
        self.assertEqual((on["phase"], on["iteration"], on["series"], on["needs_owner"]), ("working", 6, 1, False))
        self.assertEqual(len(on["rounds"]), 5, "the rounds before stay")
        for _ in range(4):
            self.assertEqual(self.sent_back(task)["phase"], "working")
        self.store.ask_owner(task, "Which currency?")
        self.assertEqual(self.store.set_phase(task, "working", "CHF", "owner")["series"], 5)
        self.assertEqual(self.sent_back(task)["phase"], "delivery")
        # Reopened, and sent back to the spec and on again, it starts anew too.
        self.store.set_phase(task, "done")
        again = self.store.reopen(task, "log the retries")
        self.assertEqual((again["iteration"], again["series"]), (11, 1))
        self.assertEqual(self.sent_back(task)["series"], 2)
        self.store.set_phase(task, "spec")
        self.assertEqual(self.store.set_phase(task, "working")["series"], 1)

    def test_a_task_that_goes_in_circles_stops_in_that_round(self):
        task = self.store.new_task("Retry")["id"]
        self.store.set_phase(task, "working")
        held = self.sent_back(task, "say which currency", "circles", "the spec does not name the currency (Payments)")
        self.assertEqual((held["phase"], held["iteration"], held["approved"], held["needs_owner"]), ("delivery", 1, False, True))
        self.assertEqual(held["note"], "The work goes in circles.\nWhy: the spec does not name the currency (Payments)\n"
                                       "Still to fix: say which currency")
        self.assertEqual(held["rounds"], [{"iteration": 1, "note": "say which currency", "verdict": "circles",
                                           "why": "the spec does not name the currency (Payments)"}])
        # The lead may have it reviewed again as it is.
        self.assertFalse(stopped(self.store.set_phase(task, "delivery")))
        self.assertEqual(self.store.set_phase(task, "working", "fix it", "reviewer", "converges", "clear now")["iteration"], 2)
        with self.assertRaises(HarnessError):
            self.sent_back(task, verdict="maybe")

    def test_a_task_saved_before_the_rounds_goes_on(self):
        task = self.store.new_task("Retry")["id"]
        self.store.set_phase(task, "working")
        path = self.store.task_dir(task) / "task.json"
        record = json.loads(path.read_text())
        del record["series"]
        path.write_text(json.dumps(record | {"iteration": 7, "phase": "delivery"}))
        self.assertFalse(stopped(self.store.task(task)))
        back = self.store.set_phase(task, "working", "fix it", "reviewer", "converges", "one test is left")
        self.assertEqual((back["phase"], back["iteration"], back["series"]), ("working", 8, 2))
        self.assertEqual([item["iteration"] for item in back["rounds"]], [7])

    def test_the_reviewer_approves_a_task_in_delivery_and_it_waits_for_the_owner(self):
        task = self.store.new_task("Retry")["id"]
        with self.assertRaises(HarnessError):
            self.store.approve(task)
        self.store.set_phase(task, "working")
        with self.assertRaises(HarnessError):
            self.store.approve(task)
        self.store.set_phase(task, "delivery")
        approved = self.store.approve(task, "  the retries and their tests ")
        self.assertEqual((approved["phase"], approved["approved"], approved["needs_owner"]), ("delivery", True, True))
        self.assertEqual(approved["note"], "Reviewed: the retries and their tests Done, or another iteration?")
        self.assertEqual(self.store.approve(task)["note"], "Reviewed. Done, or another iteration?")
        with self.assertRaises(HarnessError):
            self.store.approve(task, "x" * 2000)
        done = self.store.set_phase(task, "done")
        self.assertEqual((done["approved"], done["needs_owner"]), (False, False))

    def test_a_task_saved_in_review_reads_as_delivery(self):
        task = self.store.new_task("Old one")["id"]
        self.store.set_phase(task, "working")
        path = self.store.task_dir(task) / "task.json"
        record = json.loads(path.read_text())
        record["phase"] = "review"
        path.write_text(json.dumps(record))
        self.assertEqual(self.store.task(task)["phase"], "delivery")
        self.assertEqual([t["phase"] for t in self.store.tasks()], ["delivery"])
        self.assertEqual(json.loads(path.read_text())["phase"], "review", "read only")
        self.store.approve(task)
        self.assertEqual(json.loads(path.read_text())["phase"], "delivery", "saved so at the next write")
        # `review` is the old name of `delivery` when moving a task too.
        self.store.set_phase(task, "working", "more")
        self.assertEqual(self.store.set_phase(task, "review")["phase"], "delivery")
        self.assertEqual(self.store.task(task)["iteration"], 2)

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
        self.store.set_phase(review["id"], "delivery")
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
        # Run as the owner in a terminal: not as a worker or a reviewer, nor a lead.
        os.environ.pop("HARNESS_TASK", None)
        os.environ.pop("HARNESS_LEAD", None)

    def harness(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue().strip(), err.getvalue().strip()

    def test_a_lead_has_a_name_as_long_as_its_layout_may_have(self):
        # Whichever way a lead is made: Panesmith names its layout after it, in at most 24 characters.
        code, _, error = self.harness("lead", "new", "x" * 25)
        self.assertNotEqual(code, 0)
        self.assertIn("1 to 24 characters", error)
        code, lead, _ = self.harness("lead", "new", "x" * 24)
        self.assertEqual(code, 0)
        self.assertEqual(Store(self.state).lead(lead)["name"], "x" * 24)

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

    def plain_folder(self) -> str:
        """A folder with two files that is no git repository."""
        folder = os.path.realpath(tempfile.mkdtemp())
        (Path(folder) / "kept.txt").write_text("one\n")
        (Path(folder) / "old.txt").write_text("goes\n")
        return folder

    def test_a_task_in_a_folder_that_is_no_repository_works_there_and_shows_what_changed(self):
        folder = self.plain_folder()
        _, task, _ = self.harness("task", "new", "Tidy the notes", "--repo", folder)
        self.assertEqual(self.harness("task", "phase", task, "working")[0], 0)
        shown = json.loads(self.harness("task", "show", task)[1])
        snapshot = Path(self.state) / "snapshots" / task
        self.assertEqual((shown["worktree"], shown["branch"], shown["snapshot"]), (None, None, str(snapshot)))
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o700)
        self.assertEqual(sorted(os.listdir(folder)), ["kept.txt", "old.txt"], "the folder itself gets nothing")
        self.assertEqual(self.harness("task", "worktree", task)[1], folder)
        store = Store()
        text, where, _ = cli.prompt_for(store, "worker", task)
        self.assertEqual(where, folder)
        self.assertIn(f"Work in {folder}.", text)
        self.assertIn("no git repository", text)
        self.assertNotIn("on branch", text)
        # The worker changes a file, removes one and adds one, then hands the task over.
        (Path(folder) / "kept.txt").write_text("one\ntwo\n")
        (Path(folder) / "old.txt").unlink()
        (Path(folder) / "new.txt").write_text("fresh\n")
        self.assertEqual(self.harness("task", "phase", task, "delivery")[0], 0)
        self.assertIn(f"`harness task diff {task}`", cli.prompt_for(store, "reviewer", task)[0])
        code, diff, _ = self.harness("task", "diff", task)
        self.assertEqual(code, 0)
        for part in ("+two", "+++ b/new.txt", "+fresh", "deleted file mode", "--- a/old.txt"):
            self.assertIn(part, diff)
        # What a role left in the snapshot's configuration does not run.
        marker = Path(self.state) / "ran"
        (snapshot / "config").write_text(f"[core]\n\tbare = true\n[diff]\n\texternal = touch {marker}\n")
        self.assertIn("+two", self.harness("task", "diff", task)[1])
        self.assertFalse(marker.exists())
        # Another iteration goes on against the same snapshot; a done task keeps none.
        self.assertEqual(self.harness("task", "phase", task, "working", "--note", "more")[0], 0)
        self.assertIn("+two", self.harness("task", "diff", task)[1])
        self.harness("task", "phase", task, "delivery")
        self.assertEqual(self.harness("task", "phase", task, "done")[0], 0)
        self.assertFalse(snapshot.exists())
        code, _, err = self.harness("task", "diff", task)
        self.assertEqual(code, 1)
        self.assertIn("no snapshot", err)
        # Reopened, it starts from the folder as it is now, also when the folder became a repository meanwhile.
        subprocess.run(["git", "-C", folder, "init", "-q", "-b", "main"], check=True)
        self.assertEqual(self.harness("task", "reopen", task, "--note", "one more thing")[0], 0)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["worktree"], shown["branch"]), (None, None))
        self.assertEqual(self.harness("task", "diff", task), (0, "", ""))

    def test_one_task_at_a_time_is_open_in_a_folder_that_is_no_repository(self):
        folder = self.plain_folder()
        (Path(folder) / "inner").mkdir()
        _, first, _ = self.harness("task", "new", "First", "--repo", folder)
        _, second, _ = self.harness("task", "new", "Second", "--repo", folder)
        _, inner, _ = self.harness("task", "new", "Inner", "--repo", str(Path(folder) / "inner"))
        _, apart, _ = self.harness("task", "new", "Apart", "--repo", repository())
        self.assertEqual(self.harness("task", "phase", first, "working")[0], 0)
        for other in (second, inner):
            code, _, err = self.harness("task", "phase", other, "working")
            self.assertEqual(code, 1)
            self.assertIn(f"task {first} is still open", err)
            self.assertIn("no git repository", err)
            self.assertEqual(json.loads(self.harness("task", "show", other)[1])["phase"], "spec")
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        with mock.patch("os.execvp") as start:
            self.assertEqual(self.harness("run", "worker", second)[0], 1)
        start.assert_not_called()
        # A repository gives each task a worktree of its own: it is not held up.
        self.assertEqual(self.harness("task", "phase", apart, "working")[0], 0)
        # In delivery the first one is still open; done, it lets the next one in, and is not reopened beside it.
        self.harness("task", "phase", first, "delivery")
        self.assertEqual(self.harness("task", "phase", second, "working")[0], 1)
        self.harness("task", "phase", first, "done")
        self.assertEqual(self.harness("task", "phase", second, "working")[0], 0)
        code, _, err = self.harness("task", "reopen", first, "--note", "again")
        self.assertEqual(code, 1)
        self.assertIn(f"task {second} is still open", err)

    def test_the_change_of_a_task_on_a_branch_is_its_diff_against_its_base(self):
        repo = repository()
        _, task, _ = self.harness("task", "new", "Retry", "--repo", repo)
        code, _, err = self.harness("task", "diff", task)
        self.assertEqual(code, 1)
        self.assertIn("has no change yet", err)
        folder = self.harness("task", "worktree", task)[1]
        (Path(folder) / "retry.txt").write_text("twice\n")
        self.git(folder, "add", "-A")
        self.git(folder, "-c", "user.email=t@x.test", "-c", "user.name=t", "commit", "-q", "-m", "retry")
        code, diff, _ = self.harness("task", "diff", task)
        self.assertEqual(code, 0)
        self.assertIn("+twice", diff)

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
        self.assertNotIn("wait for you", text)
        # How its notes reach it, in its agent.
        self.assertIn('`harness note wait "$HARNESS_LEAD"`', text)
        for title in ("A", "B"):
            store.send_note(store.new_note(title)["id"], lead)
        text, _, env = cli.prompt_for(store, "lead", lead)
        self.assertIn("2 notes from the owner wait for you", text)
        self.assertIn('harness note inbox "$HARNESS_LEAD"', text)
        self.assertEqual(env["HARNESS_LEAD"], lead)

    def test_a_lead_started_again_goes_on_in_the_session_it_had(self):
        claude = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        _, lead, _ = self.harness("lead", "new", "Billing", "--dir", tempfile.mkdtemp())

        def run(*more):
            with mock.patch("os.execvp") as start:
                self.assertEqual(self.harness("run", "lead", lead, *more)[0], 0)
            return start.call_args.args[1], json.loads(self.harness("lead", "show", lead)[1])["session"]

        # The first time a new session, whose id the harness chooses and records.
        line, session = run()
        self.assertEqual(line[:4], ["claude", "--agent", "harness:lead", "--session-id"])
        first = line[4]
        self.assertRegex(first, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertIn("You lead Billing", line[5])
        self.assertEqual((session["session"], session["pid"]), (first, os.getpid()))
        # Claude Code kept nothing of it (it never said a word): a new one again.
        line, _ = run()
        second = line[4]
        self.assertEqual((line[3], second != first), ("--session-id", True))
        # With its transcript there, the lead goes on in it, and hears so.
        (claude / "projects" / "p").mkdir(parents=True)
        (claude / "projects" / "p" / f"{second}.jsonl").write_text("{}\n")
        line, session = run()
        self.assertEqual(line[:5], ["claude", "--agent", "harness:lead", "--resume", second])
        self.assertIn("your session was resumed", line[5])
        self.assertIn("harness note wait", line[5])
        self.assertNotIn("You lead Billing", line[5])
        self.assertEqual(session["session"], second)
        # Asked for a new one.
        line, session = run("--new")
        self.assertEqual(line[3], "--session-id")
        self.assertNotIn(line[4], (first, second))
        self.assertEqual(session["session"], line[4])
        # What is no id of a session never goes on a command line, and a session of another agent is not this one's.
        store = Store()
        (claude / "projects" / "p" / "--version.jsonl").write_text("{}\n")
        store.update_session("lead", lead, "lead", {"session": "--version"})
        self.assertEqual(run()[0][3], "--session-id")
        store.update_session("lead", lead, "lead", {"session": second, "agent": "codex"})
        self.assertEqual(run()[0][3], "--session-id")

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
        self.assertIn(f"harness task phase {task} delivery", line[3])
        self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(folder))
        self.assertEqual(os.environ["HARNESS_TASK"], task)
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["sessions"]["worker"]["pid"], os.getpid())
        with mock.patch("os.execvp") as start:
            self.harness("run", "reviewer", task)
        self.assertIn(f"diff main...harness/{task}", start.call_args.args[1][3])


    def delivered(self, repo: str | None = None, *more: str) -> str:
        """A task its worker handed over: in delivery."""
        _, task, _ = self.harness("task", "new", "Retry", *(("--repo", repo) if repo else ()), *more)
        self.assertEqual(self.harness("task", "phase", task, "working")[0], 0)
        self.assertEqual(self.harness("task", "phase", task, "delivery")[0], 0)
        return task

    def test_a_reviewer_approves_and_only_the_owner_or_the_lead_closes_the_task(self):
        task = self.delivered()
        code, out, _ = self.harness("task", "approve", task, "--note", "the tests pass")
        self.assertEqual(code, 0)
        self.assertIn("delivery ⚑", out)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["phase"], shown["approved"], shown["note"]),
                         ("delivery", True, "Reviewed: the tests pass Done, or another iteration?"))
        with mock.patch.dict(os.environ, {"HARNESS_TASK": task}):
            code, _, err = self.harness("task", "phase", task, "done")
        self.assertEqual(code, 1)
        self.assertIn(f"harness task approve {task}", err)
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["phase"], "delivery")
        with mock.patch.dict(os.environ, {"HARNESS_LEAD": "lead-1"}):
            self.assertEqual(self.harness("task", "phase", task, "done")[0], 0)
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["phase"], "done")
        # Approving works only in delivery.
        self.assertEqual(self.harness("task", "approve", task)[0], 1)
        # The owner in a terminal closes one too.
        other = self.delivered()
        self.assertEqual(self.harness("task", "phase", other, "done")[0], 0)

    def test_who_sends_a_task_back_and_what_the_worker_and_the_reviewer_hear_then(self):
        repo = repository()
        task = self.delivered(repo)
        with mock.patch.dict(os.environ, {"HARNESS_TASK": task}):
            self.assertEqual(self.harness("task", "phase", task, "working", "--note", "the CHF test fails",
                                          "--verdict", "converges", "--why", "one test is left")[0], 0)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["iteration"], shown["note_from"]), (2, "reviewer"))
        store = Store()
        text, folder, _ = cli.prompt_for(store, "worker", task)
        self.assertEqual(folder, shown["worktree"])
        self.assertIn("iteration 2", text)
        self.assertIn("the reviewer's findings to fix: the CHF test fails", text)
        self.assertIn("do not throw it away", text)
        self.assertIn(f"harness task phase {task} delivery", text)
        self.harness("task", "phase", task, "review")  # the old name, as an old worker says it
        text, _, _ = cli.prompt_for(store, "reviewer", task)
        self.assertIn("iteration 2; what the reviewer sent back to fix: the CHF test fails", text)
        self.assertIn(f"harness task approve {task}", text)
        self.harness("task", "approve", task)
        self.assertEqual(self.harness("task", "phase", task, "working", "--note", "log the retries too")[0], 0)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["iteration"], shown["note_from"], shown["approved"]), (3, "owner", False))
        text, _, _ = cli.prompt_for(store, "worker", task)
        self.assertIn("iteration 3, with a new request of the owner: log the retries too", text)
        self.assertNotIn("reviewer", text)
        self.harness("task", "phase", task, "delivery")
        text, _, _ = cli.prompt_for(store, "reviewer", task)
        self.assertIn("iteration 3; what the owner asked for: log the retries too", text)
        # The first iteration says none of it.
        _, first, _ = self.harness("task", "new", "First", "--repo", repo)
        self.harness("task", "phase", first, "working")
        text, _, _ = cli.prompt_for(store, "worker", first)
        self.assertNotIn("iteration", text)

    def test_a_reviewer_sends_a_task_back_only_with_a_verdict_and_why(self):
        task = self.delivered(repository())
        back = ("task", "phase", task, "working")
        with mock.patch.dict(os.environ, {"HARNESS_TASK": task}):
            for given, missing in (((), "--note, --verdict, --why"), (("--note", "fix it"), "--verdict, --why"),
                                   (("--note", "fix it", "--verdict", "circles"), "--why"),
                                   (("--note", "fix it", "--verdict", "circles", "--why", " "), "--why")):
                code, _, err = self.harness(*back, *given)
                self.assertEqual(code, 1)
                self.assertIn(f"needs {missing}: ", err)
            self.assertEqual(Store().task(task)["phase"], "delivery")
            self.assertNotIn("rounds", Store().task(task))
            code, out, _ = self.harness(*back, "--note", "say which currency", "--verdict", "circles", "--why", "the spec is unclear")
        self.assertEqual(code, 0)
        self.assertIn("delivery ⚑", out)
        self.assertIn("does not start", out)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual(shown["rounds"], [{"iteration": 1, "note": "say which currency", "verdict": "circles", "why": "the spec is unclear"}])
        # The lead needs none.
        self.assertEqual(self.harness(*back, "--note", "CHF, the spec says so now")[0], 0)
        self.assertEqual(Store().task(task)["phase"], "working")

    def test_a_worker_and_a_reviewer_hear_of_the_rounds_before(self):
        task = self.delivered(repository())
        store = Store()
        said = "What was sent back in review so far"
        for role in ("worker", "reviewer"):
            self.assertNotIn(said, cli.prompt_for(store, role, task)[0])
        with mock.patch.dict(os.environ, {"HARNESS_TASK": task}):
            for note, verdict, why in (("the CHF test fails", "converges", "one test is left"),
                                       ("say which currency", "circles", "the spec is unclear")):
                self.harness("task", "phase", task, "working", "--note", note, "--verdict", verdict, "--why", why)
                self.harness("task", "phase", task, "delivery") if verdict == "converges" else None
        self.harness("task", "phase", task, "working", "--note", "CHF, the spec says so now")
        for role in ("worker", "reviewer"):
            text = cli.prompt_for(store, role, task)[0]
            self.assertIn(f"{said}, the oldest first:\n- iteration 1 (converges: one test is left): the CHF test fails"
                          "\n- iteration 2 (circles: the spec is unclear): say which currency", text)
            self.assertIn("CHF, the spec says so now", text)
        self.assertIn("--verdict converges|circles --why", text)

    def done_task(self, repo: str, *more: str) -> tuple[str, dict]:
        task = self.delivered(repo, *more)
        self.assertEqual(self.harness("task", "phase", task, "done")[0], 0)
        return task, json.loads(self.harness("task", "show", task)[1])

    def git(self, repo: str, *args: str) -> str:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()

    def test_a_done_task_is_reopened_in_its_worktree_on_its_branch(self):
        repo = repository()
        task, done = self.done_task(repo)
        (Path(done["worktree"]) / "kept.txt").write_text("kept")
        code, _, err = self.harness("task", "phase", task, "working", "--note", "more")
        self.assertEqual(code, 1)
        self.assertIn(f"harness task reopen {task}", err)
        self.assertEqual(self.harness("task", "reopen", task, "--note", " ")[0], 1, "say what to do")
        code, out, _ = self.harness("task", "reopen", task, "--note", "retry twice, not once")
        self.assertEqual(code, 0, out)
        shown = json.loads(self.harness("task", "show", task)[1])
        self.assertEqual((shown["phase"], shown["iteration"], shown["note_from"], shown["reopened"]), ("working", 2, "owner", True))
        self.assertNotIn("done_at", shown)
        self.assertEqual(shown["worktree"], done["worktree"])
        self.assertEqual((Path(done["worktree"]) / "kept.txt").read_text(), "kept")
        text, _, _ = cli.prompt_for(Store(), "worker", task)
        self.assertIn("was done and is reopened", text)
        self.assertIn("retry twice, not once", text)
        self.assertEqual(self.harness("task", "reopen", task, "--note", "again")[0], 1, "only a done task")
        self.harness("task", "phase", task, "delivery")
        self.assertNotIn("reopened", json.loads(self.harness("task", "show", task)[1]))

    def test_a_reopened_task_whose_worktree_was_removed_gets_it_again_on_its_branch(self):
        repo = repository()
        task, done = self.done_task(repo)
        self.git(done["worktree"], "-c", "user.email=t@x.test", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "work")
        head = self.git(done["worktree"], "rev-parse", "HEAD")
        self.git(repo, "worktree", "remove", done["worktree"])
        self.assertEqual(self.harness("task", "reopen", task, "--note", "more")[0], 0)
        self.assertTrue(Path(done["worktree"]).is_dir())
        self.assertEqual(self.git(done["worktree"], "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(done["worktree"], "branch", "--show-current"), f"harness/{task}")

    def test_a_reopened_task_whose_branch_is_gone_starts_it_anew_from_its_base_or_one_given(self):
        repo = repository()
        task, done = self.done_task(repo)
        self.git(repo, "worktree", "remove", done["worktree"])
        self.git(repo, "branch", "-D", f"harness/{task}")
        self.assertEqual(self.harness("task", "reopen", task, "--note", "more")[0], 0)
        self.assertEqual(self.git(done["worktree"], "branch", "--show-current"), f"harness/{task}")
        self.assertEqual(self.git(done["worktree"], "rev-parse", "HEAD"), self.git(repo, "rev-parse", "main"))
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["base"], "main")
        # Its base is gone too: the command asks for one.
        self.git(repo, "branch", "feature", "main")
        other, done = self.done_task(repo, "--base", "feature")
        self.git(repo, "worktree", "remove", done["worktree"])
        self.git(repo, "branch", "-D", f"harness/{other}", "feature")
        code, _, err = self.harness("task", "reopen", other, "--note", "more")
        self.assertEqual(code, 1)
        self.assertIn("--base", err)
        self.assertEqual(json.loads(self.harness("task", "show", other)[1])["phase"], "done")
        self.assertEqual(self.harness("task", "reopen", other, "--note", "more", "--base", "nothing")[0], 1)
        self.assertEqual(self.harness("task", "reopen", other, "--note", "more", "--base", "main")[0], 0)
        shown = json.loads(self.harness("task", "show", other)[1])
        self.assertEqual((shown["phase"], shown["base"]), ("working", "main"))
        self.assertEqual(self.git(shown["worktree"], "branch", "--show-current"), f"harness/{other}")

    def test_a_worker_or_a_reviewer_does_not_reopen_a_task(self):
        repo = repository()
        task, _ = self.done_task(repo)
        with mock.patch.dict(os.environ, {"HARNESS_TASK": task}):
            code, _, err = self.harness("task", "reopen", task, "--note", "more")
        self.assertEqual(code, 1)
        self.assertIn("worker or a reviewer", err)
        self.assertEqual(json.loads(self.harness("task", "show", task)[1])["phase"], "done")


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
        os.environ.pop("HARNESS_TASK", None)
        os.environ.pop("HARNESS_LEAD", None)
        self.store = Store()
        self.repo = repository()
        self.task = self.store.new_task("Retry failed charges", repo=self.repo)["id"]

    def test_working_starts_the_worker_and_delivery_the_reviewer(self):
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
            cli.move(self.store, self.task, "delivery", None)
            self.assertEqual(calls[-1][0][5], "harness:reviewer")
            self.assertEqual(self.store.task(self.task)["phase"], "delivery")
            self.assertIn(f"harness task approve {self.task}", calls[-1][0][-1])
            # The owner asks for another iteration: the worker starts again, in the same worktree.
            worktree = self.store.task(self.task)["worktree"]
            cli.move(self.store, self.task, "working", "also log the retries", "owner")
            self.assertEqual(calls[-1][0][5], "harness:worker")
            self.assertEqual(calls[-1][1]["cwd"], worktree)
            self.assertIn("iteration 2", calls[-1][0][-1])
            cli.move(self.store, self.task, "review", None)
        self.assertEqual(calls[-1][0][5], "harness:reviewer")
        self.assertEqual(self.store.task(self.task)["phase"], "delivery")
        self.assertEqual(len(calls), 4)

    def test_a_stopped_task_starts_no_one(self):
        self.store.set_phase(self.task, "working")
        self.store.set_phase(self.task, "delivery")
        with mock.patch("harness.background.start") as start:
            held = cli.move(self.store, self.task, "working", "say which currency", "reviewer", verdict="circles", why="unclear")
            self.assertTrue(stopped(held))
            start.assert_not_called()
            cli.move(self.store, self.task, "working", "CHF", "owner")
        self.assertEqual([call.args[1] for call in start.call_args_list], ["worker"])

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
        target = Path(tempfile.mkdtemp()) / "claude"
        agents.Claude().write_files(target, "1.2.3")
        market = json.loads((target / ".claude-plugin" / "marketplace.json").read_text())
        self.assertEqual((market["name"], market["plugins"]), ("panesmith-harness", [{"name": "harness", "source": "./plugins/harness"}]))
        plugin = target / "plugins" / "harness"
        self.assertRegex(json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["version"], r"^1\.2\.3\+[0-9a-f]{12}$")
        reviewer = (plugin / "agents" / "reviewer.md").read_text()
        self.assertIn("disallowedTools: Edit, Write, NotebookEdit", reviewer)
        self.assertNotIn("disallowedTools", (plugin / "agents" / "worker.md").read_text())
        self.assertIn("You are a **reviewer**", reviewer)

    def test_a_changed_role_is_a_new_version_of_the_plugin(self):
        claude = agents.Claude()

        def version_of(files):
            return json.loads(files["plugins/harness/.claude-plugin/plugin.json"])["version"]

        same = claude.plugin_files("0.1.0")
        self.assertEqual(version_of(same), version_of(claude.plugin_files("0.1.0")))
        read = agents.read_role

        def edited(role):
            meta, body = read(role)
            return (meta, body + "More.\n") if role == "lead" else (meta, body)

        with mock.patch.object(agents, "read_role", side_effect=edited):
            changed = claude.plugin_files("0.1.0")
        self.assertTrue(version_of(changed).startswith("0.1.0+"))
        self.assertNotEqual(version_of(same), version_of(changed))

    def test_the_plugin_has_a_stop_hook_that_asks_the_harness_of_the_terminal(self):
        files = agents.Claude().plugin_files("1.2.3")
        hooks = json.loads(files["plugins/harness/hooks/hooks.json"])["hooks"]
        command = hooks["Stop"][0]["hooks"][0]["command"]
        self.assertIn("harness note check-stop", command)
        self.assertTrue(command.endswith("exit 0"))

    def test_the_stop_hook_is_silent_outside_a_lead_and_never_fails(self):
        state = Path(tempfile.mkdtemp())
        # The `harness` command of Panesmith's terminals, on the PATH.
        bin_dir = Path(tempfile.mkdtemp())
        launcher = bin_dir / "harness"
        launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'bin' / 'harness'} \"$@\"\n")
        launcher.chmod(0o755)
        command = agents.Claude().stop_hook()
        lead = Store(state).new_lead("Billing")["id"]
        base = {key: value for key, value in os.environ.items() if not key.startswith("HARNESS_")}
        path = f"{bin_dir}{os.pathsep}{base.get('PATH', '')}"

        def hook(**env):
            return subprocess.run(["sh", "-c", command], input="{}", capture_output=True, text=True,
                                  env={**base, "PATH": path, "HARNESS_STATE": str(state), **env})

        for env in ({}, {"HARNESS_LEAD": lead, "HARNESS_TASK": "a-task"}, {"HARNESS_LEAD": "no-such-lead"},
                    {"HARNESS_LEAD": lead, "HARNESS_STATE": "/dev/null/state"}):
            done = hook(**env)
            self.assertEqual((done.returncode, done.stdout), (0, ""), env)
        done = hook(HARNESS_LEAD=lead)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stdout)["decision"], "block")
        # Outside Panesmith's terminals there is no `harness`: silent.
        missing = subprocess.run(["sh", "-c", command], input="{}", capture_output=True, text=True,
                                 env={**base, "PATH": "/usr/bin:/bin", "HARNESS_LEAD": lead})
        self.assertEqual((missing.returncode, missing.stdout), (0, ""))

    def test_the_plugin_in_the_repository_is_written_from_the_roles(self):
        check = subprocess.run([sys.executable, "-I", str(ROOT / "dev" / "agents.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        manifest = json.loads((ROOT / "panesmith-harness.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["agents"], {"claude-code": "agents/claude", "codex": "agents/codex"})


class StopCheckTest(unittest.TestCase):
    """`harness note check-stop`: what the Stop hook says when an agent ends its turn."""

    def setUp(self):
        self.store = Store(Path(tempfile.mkdtemp()))
        self.lead = self.store.new_lead("Billing")["id"]
        self.env = {"HARNESS_LEAD": self.lead}

    def send(self):
        note = self.store.new_note("RAM usage")["id"]
        self.store.send_note(note, self.lead)
        return note

    def test_a_lead_without_a_note_wait_is_reminded_to_start_it(self):
        said = cli.stop_check(self.store, self.env, '{"stop_hook_active": false}')
        self.assertEqual(said["decision"], "block")
        self.assertIn(f"harness note wait {self.lead}", said["reason"])

    def test_a_waiting_note_blocks_and_stays_waiting(self):
        note = self.send()
        with self.store.waiting_for_notes(self.lead):
            said = cli.stop_check(self.store, self.env, "{}")
        self.assertEqual(said["decision"], "block")
        self.assertIn("1 note from the owner waits for you", said["reason"])
        self.assertIn(f"harness note inbox {self.lead}", said["reason"])
        self.assertEqual(self.store.note(note)["state"], "waiting")

    def test_nothing_while_note_wait_runs(self):
        with self.store.waiting_for_notes(self.lead):
            self.assertTrue(self.store.someone_waits(self.lead))
            self.assertIsNone(cli.stop_check(self.store, self.env, "{}"))
        self.assertFalse(self.store.someone_waits(self.lead))
        self.assertEqual(cli.stop_check(self.store, self.env, "{}")["decision"], "block")

    def test_note_wait_holds_the_mark_while_it_waits(self):
        seen = []

        def sleep(_):
            seen.append(self.store.someone_waits(self.lead))
            self.send()

        with mock.patch("time.sleep", side_effect=sleep):
            notes = cli.wait_for_notes(self.store, self.lead)
        self.assertEqual((seen, len(notes)), ([True], 1))
        self.assertFalse(self.store.someone_waits(self.lead))

    def test_a_note_wait_in_another_process_counts(self):
        harness = Path(__file__).resolve().parent.parent / "bin" / "harness"
        env = {**os.environ, "HARNESS_STATE": str(self.store.root)}
        waiter = subprocess.Popen([sys.executable, str(harness), "note", "wait", self.lead], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if self.store.someone_waits(self.lead):
                    break
                subprocess.run(["sleep", "0.05"], check=True)
            self.assertIsNone(cli.stop_check(self.store, self.env, "{}"))
        finally:
            waiter.kill()
            waiter.wait()
        self.assertEqual(cli.stop_check(self.store, self.env, "{}")["decision"], "block")

    def test_workers_reviewers_others_and_a_second_stop_are_let_go(self):
        self.send()
        self.assertIsNone(cli.stop_check(self.store, {}, "{}"))
        self.assertIsNone(cli.stop_check(self.store, {**self.env, "HARNESS_TASK": "a-task"}, "{}"))
        self.assertIsNone(cli.stop_check(self.store, self.env, '{"stop_hook_active": true}'))

    def test_the_command_prints_the_block_and_never_fails(self):
        # The tests may run inside a worker of the harness: no task of its own here.
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("HARNESS_TASK", None)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HARNESS_LEAD": self.lead}), mock.patch.object(cli, "Store", return_value=self.store), \
                mock.patch("sys.stdin", io.StringIO("not json")), redirect_stdout(out):
            self.assertEqual(cli.main(["note", "check-stop"]), 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HARNESS_LEAD": "lead-gone"}), mock.patch.object(cli, "Store", return_value=self.store), \
                mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out):
            self.assertEqual(cli.main(["note", "check-stop"]), 0)
        self.assertEqual(out.getvalue(), "")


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
