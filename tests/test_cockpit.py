import json
import os
import time
from pathlib import Path
from unittest import mock

from helpers import TempCase

from cockpit import main as cockpit_main
from harness import sessions as sessions_lib
from harness.store import Store


class Sink:
    def __init__(self):
        self.posted = []

    def post(self, item):
        self.posted.append(item)


class CockpitTest(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.claude = self.base / "claude"
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def register(self, pid, session, status="busy", **more):
        (self.claude / "sessions").mkdir(parents=True, exist_ok=True)
        entry = {"pid": pid, "sessionId": session, "status": status, "cwd": f"/w/{session}", **more}
        (self.claude / "sessions" / f"{pid}.json").write_text(json.dumps(entry))
        project = self.claude / "projects" / "p"
        (project / session / "subagents").mkdir(parents=True, exist_ok=True)
        (project / f"{session}.jsonl").write_text("")
        return project / session

    def test_a_task_in_delivery_says_its_iteration_and_whether_it_is_approved(self):
        lead = self.store.new_lead("Billing", str(self.base))
        task = self.store.new_task("Retry", lead["id"])["id"]
        self.store.set_phase(task, "working")
        self.store.set_phase(task, "delivery")
        self.store.set_phase(task, "working", "the CHF test fails", "reviewer")
        self.store.set_phase(task, "delivery")
        self.store.approve(task)
        cockpit = cockpit_main.Cockpit(lambda message: None, Sink(), lead["id"], store=self.store)
        [shown] = cockpit.build([])["tasks"]
        self.assertEqual((shown["phase"], shown["approved"], shown["needs_owner"], shown["iteration"]), ("delivery", True, True, 2))

    def test_the_lead_its_open_tasks_and_the_sessions_of_their_roles(self):
        lead = self.store.new_lead("Billing", str(self.base))
        open_task = self.store.new_task("Retry", lead["id"])
        self.store.set_phase(open_task["id"], "working")
        time.sleep(0.002)  # the tasks show in the order they were made, to the millisecond
        done = self.store.new_task("Old", lead["id"])
        self.store.set_phase(done["id"], "done")
        self.store.new_task("Of another lead")
        me = os.getpid()
        self.store.set_session("task", open_task["id"], "worker", {"role": "worker", "agent": "claude", "pid": me})
        folder = self.register(me, "S1")
        (folder / "subagents" / "agent-x.jsonl").write_text("")
        (folder / "subagents" / "agent-x.meta.json").write_text(json.dumps({"description": "run tests"}))
        files = Sink()
        cockpit = cockpit_main.Cockpit(lambda message: None, files, lead["id"], store=self.store)
        terminals = [{"id": "t7", "shell": os.getppid()}]
        with mock.patch.object(sessions_lib, "parents", return_value={me: os.getppid()}):
            state = cockpit.build(terminals)
        self.assertEqual(state["lead"]["name"], "Billing")
        self.assertIsNone(state["session"])
        # Its done task (done just now, within the window) comes after, without sessions.
        self.assertEqual([(task["id"], task["phase"]) for task in state["tasks"]], [(open_task["id"], "working"), (done["id"], "done")])
        [worker] = state["tasks"][0]["sessions"]
        self.assertEqual((worker["id"], worker["role"], worker["state"], worker["terminal"]), ("S1", "worker", "working", "t7"))
        self.assertEqual([(a["label"], a["state"]) for a in worker["agents"]], [("run tests", "running")])
        self.assertNotIn("tokens", json.dumps(state))
        # The session ended: it stays, ended, without a terminal.
        (self.claude / "sessions" / f"{me}.json").unlink()
        state = cockpit.build(terminals)
        self.assertEqual((state["tasks"][0]["sessions"][0]["state"], state["tasks"][0]["sessions"][0]["terminal"]), ("ended", None))
        # Files gets the lead's folder and the open task's folder with its spec, from the start.
        cockpit.update(terminals)
        folder = str(self.store.task_dir(open_task["id"]))
        self.assertEqual(files.posted[-1], ("sessions", [str(self.base), folder], {folder: "task"}))
        self.assertEqual(state["tasks"][0]["folder"], folder)

    def test_the_done_tasks_of_the_lead_in_the_window_show_without_sessions(self):
        lead = self.store.new_lead("Billing", str(self.base))
        old = self.store.new_task("Old", lead["id"])
        with mock.patch("harness.store.now", return_value=1_000):
            self.store.set_phase(old["id"], "done")
        fresh = self.store.new_task("Fresh", lead["id"])
        self.store.set_session("task", fresh["id"], "worker", {"role": "worker", "agent": "claude", "pid": os.getpid()})
        self.store.set_phase(fresh["id"], "done")
        other = self.store.new_task("Of another lead")
        self.store.set_phase(other["id"], "done")
        files = Sink()
        cockpit = cockpit_main.Cockpit(lambda message: None, files, lead["id"], store=self.store)
        self.register(os.getpid(), "S1")
        state = cockpit.build([])
        [shown] = state["tasks"]
        self.assertEqual((shown["id"], shown["phase"], shown["sessions"]), (fresh["id"], "done", []))
        self.assertEqual(shown["done_at"], self.store.task(fresh["id"])["done_at"])
        # The Control panel set all: the old one too, at the next update. Done tasks' folders are not watched.
        self.store.set_done_days(None)
        cockpit.update([])
        self.assertEqual(sorted(t["id"] for t in cockpit.current["tasks"]), sorted([old["id"], fresh["id"]]))
        self.assertEqual(files.posted[-1], ("sessions", [str(self.base)], {}))

    def test_says_whether_the_lead_started_again_goes_on_in_its_session(self):
        lead = self.store.new_lead("Billing", str(self.base))
        cockpit = cockpit_main.Cockpit(lambda message: None, Sink(), lead["id"], store=self.store)
        self.assertIs(cockpit.build([])["resumable"], False)
        self.store.set_session("lead", lead["id"], "lead", {"role": "lead", "agent": "claude", "pid": 1, "session": "S9"})
        self.assertIs(cockpit.build([])["resumable"], False, "Claude Code keeps no transcript of it")
        (self.claude / "projects" / "p").mkdir(parents=True)
        (self.claude / "projects" / "p" / "S9.jsonl").write_text("{}\n")
        state = cockpit.build([])
        self.assertEqual((state["resumable"], state["session"]), (True, None))

    def test_a_window_without_a_lead_or_with_an_unknown_one_says_so(self):
        cockpit = cockpit_main.Cockpit(lambda message: None, Sink(), None, store=self.store)
        self.assertEqual(cockpit.build([])["error"], "This window shows no lead.")
        sent = []
        unknown = cockpit_main.Cockpit(sent.append, Sink(), "lead-none", store=self.store)
        unknown.update([])
        self.assertIn("no lead lead-none", sent[-1]["error"])
        self.assertEqual(cockpit_main.lead_of('{"lead": "lead-1"}'), "lead-1")
        self.assertIsNone(cockpit_main.lead_of("not json"))

    def test_starts_the_lead_again_in_a_waiting_terminal_or_a_new_one_and_shows_a_running_one(self):
        lead = self.store.new_lead("Billing", str(self.base))
        sent = []
        cockpit = cockpit_main.Cockpit(sent.append, Sink(), lead["id"], store=self.store)
        runs = lambda: [m["panesmith"] for m in sent if "panesmith" in m and m["panesmith"]["op"] in ("run", "show")]
        # No terminal waits: a new one named by the lead's id, in the lead's folder.
        cockpit.start_lead()
        self.assertEqual(runs()[-1] | {"id": None}, {"id": None, "op": "run", "command": "lead", "args": {"lead": lead["id"]},
                                                     "name": lead["id"], "dir": str(self.base)})
        cockpit.answer({"id": runs()[-1]["id"], "ok": True, "terminal": "t4"})
        self.assertEqual(sent[-1], {"type": "lead_started", "ok": True, "error": None})
        # A terminal of the lead in this layout where only a shell waits: there; one busy or elsewhere is not taken.
        # Layouts opened before the terminal had the lead's id named it lead.
        cockpit.ask()
        cockpit.answer({"id": cockpit.asked, "ok": True, "terminals": [
            {"id": "t1", "name": "lead", "here": False, "idle": True},
            {"id": "t2", "name": lead["id"], "here": True, "idle": False},
            {"id": "t3", "name": "lead", "here": True, "idle": True},
        ]})
        cockpit.start_lead()
        self.assertEqual(runs()[-1]["terminal"], "t3")
        # One at a time.
        cockpit.start_lead()
        self.assertEqual(sent[-1], {"type": "lead_started", "ok": False, "error": "the lead is starting already"})
        cockpit.answer({"id": runs()[-1]["id"], "ok": False, "error": "the terminal is busy"})
        self.assertEqual(sent[-1], {"type": "lead_started", "ok": False, "error": "the terminal is busy"})
        # While it runs: its terminal shows.
        cockpit.current = {"session": {"state": "working", "terminal": "t3"}}
        cockpit.start_lead()
        self.assertEqual(runs()[-1] | {"id": None}, {"id": None, "op": "show", "terminal": "t3"})
