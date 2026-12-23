import json
import os
from unittest import mock

from helpers import TempCase

from harness import sessions as sessions_lib
from harness.store import DAY_MS, Store
from panel import main as panel_main


class PanelTest(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.sent = []
        self.started = []
        self.served = []
        self.panel = panel_main.Panel(self.sent.append, store=self.store, clock=lambda: 0.0,
                                      start=lambda store, task: self.started.append(task),
                                      serve=lambda store: self.served.append(store) or None)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.base / "claude")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self):
        """The last request to Panesmith."""
        return next(m["panesmith"] for m in reversed(self.sent) if "panesmith" in m)

    def reply(self, **answer):
        self.panel.handle({"panesmith": {"id": self.request()["id"], **answer}})

    def results(self):
        return [m for m in self.sent if m.get("type") == "result"]

    def test_a_new_lead_gets_a_layout_with_its_terminal_and_its_cockpit(self):
        self.panel.handle({"type": "new_lead", "name": "Billing", "dir": str(self.base)})
        asked = self.request()
        self.assertEqual((asked["op"], asked["name"], asked["show"]), ("open-layout", "Billing", True))
        [lead] = self.store.leads()
        terminal, cockpit = asked["tiles"]["row"]
        self.assertEqual(terminal["terminal"], {"name": lead["id"], "dir": str(self.base), "run": "lead", "args": {"lead": lead["id"]}})
        self.assertEqual(cockpit["window"]["app"], "lead-cockpit")
        self.assertEqual(cockpit["window"]["params"], {"lead": lead["id"]})
        self.reply(ok=True, layout="uid-1")
        self.assertEqual(self.store.lead(lead["id"])["layout"], "uid-1")
        self.assertEqual(self.results()[-1], {"type": "result", "action": "new_lead", "ok": True, "error": None})

    def test_a_new_lead_needs_a_folder_that_is_there_and_a_name_a_layout_can_have(self):
        for message, error in (
            ({"name": "Billing"}, "needs a folder"),
            ({"name": "Billing", "dir": None}, "needs a folder"),
            ({"name": "Billing", "dir": "  "}, "needs a folder"),
            ({"name": "Billing", "dir": str(self.base / "gone")}, "is not there"),
            ({"name": "x" * 25, "dir": str(self.base)}, "1 to 24 characters"),
        ):
            self.panel.handle({"type": "new_lead", **message})
            self.assertIn(error, self.results()[-1]["error"])
        self.assertEqual(self.store.leads(), [])
        self.assertFalse(any("panesmith" in m for m in self.sent))
        # The longest name is the longest a layout of Panesmith has.
        self.panel.handle({"type": "new_lead", "name": "x" * 24, "dir": str(self.base)})
        self.assertEqual(self.request()["name"], "x" * 24)

    def test_opening_a_lead_shows_its_layout_or_opens_it_again(self):
        lead = self.store.new_lead("Billing")
        self.store.set_lead_layout(lead["id"], "uid-1")
        self.panel.handle({"type": "open_lead", "lead": lead["id"]})
        self.assertEqual(self.request()["op"], "layouts")
        self.reply(ok=True, layouts=[{"uid": "uid-1", "name": "Billing"}])
        self.assertEqual(self.request(), {"id": self.request()["id"], "op": "show-layout", "layout": "uid-1"})
        self.reply(ok=True)
        self.assertTrue(self.results()[-1]["ok"])
        # Closed meanwhile: a new layout.
        self.panel.handle({"type": "open_lead", "lead": lead["id"]})
        self.reply(ok=True, layouts=[])
        self.assertEqual(self.request()["op"], "open-layout")
        self.reply(ok=True, layout="uid-2")
        self.assertEqual(self.store.lead(lead["id"])["layout"], "uid-2")

    def test_the_owner_starts_no_worker_or_reviewer_from_the_panel(self):
        task = self.store.new_task("Retry")
        self.panel.handle({"type": "start", "task": task["id"], "role": "worker"})
        self.assertIn({"type": "error", "error": "invalid window message"}, self.sent)

    def test_one_action_at_a_time_and_panesmith_that_does_not_answer(self):
        self.panel.handle({"type": "new_lead", "name": "A", "dir": str(self.base)})
        self.panel.handle({"type": "new_lead", "name": "B", "dir": str(self.base)})
        self.assertEqual(self.results()[-1]["error"], "another action is still running")
        self.panel.clock = lambda: 1000.0
        self.panel.check_timeout()
        self.assertIn("did not answer", self.results()[-1]["error"])

    def test_the_state_has_every_task_with_the_state_of_its_roles(self):
        lead = self.store.new_lead("Billing")
        task = self.store.new_task("Retry", lead["id"])
        self.store.ask_owner(task["id"], "Which currency?")
        self.store.set_session("task", task["id"], "worker", {"role": "worker", "agent": "claude", "pid": os.getpid()})
        live = {os.getpid(): {"pid": os.getpid(), "sessionId": "S1", "status": "busy"}}
        with mock.patch.object(sessions_lib, "registry", return_value=live), \
                mock.patch.object(sessions_lib, "parents", return_value={os.getpid(): 77}):
            self.panel.terminals = [{"id": "t3", "shell": 77}]
            state = self.panel.build()
        [shown] = state["tasks"]
        self.assertEqual((shown["lead_name"], shown["needs_owner"], shown["note"]), ("Billing", True, "Which currency?"))
        self.assertEqual(shown["roles"], {"worker": {"state": "working", "waiting": None, "background": False, "terminal": "t3"}})

    def test_the_state_says_who_sent_a_task_back(self):
        task = self.store.new_task("Retry", self.store.new_lead("Billing")["id"])["id"]
        self.store.set_phase(task, "working")
        self.assertIsNone(self.panel.build()["tasks"][0]["note_from"])
        self.store.set_phase(task, "delivery")
        self.store.set_phase(task, "working", "the CHF test fails", "reviewer")
        [shown] = self.panel.build()["tasks"]
        self.assertEqual((shown["note"], shown["note_from"]), ("the CHF test fails", "reviewer"))

    def test_removing_a_lead_from_the_panel(self):
        lead = self.store.new_lead("Billing")
        task = self.store.new_task("Retry", lead["id"])
        self.store.set_phase(task["id"], "working")
        self.panel.handle({"type": "remove_lead", "lead": lead["id"], "tasks": "delete"})
        result = self.results()[-1]
        self.assertEqual((result["action"], result["ok"]), ("remove_lead", False))
        self.assertIn(task["id"], result["error"])
        self.assertEqual(len(self.store.leads()), 1)
        self.panel.handle({"type": "remove_lead", "lead": lead["id"], "tasks": "keep"})
        self.assertEqual(self.results()[-1], {"type": "result", "action": "remove_lead", "ok": True, "error": None})
        state = self.sent[-1]
        self.assertEqual((state["type"], state["leads"]), ("state", []))
        self.assertEqual([(t["id"], t["lead"], t["lead_name"]) for t in state["tasks"]], [(task["id"], None, None)])
        self.assertIsNone(self.panel.operation)
        self.panel.handle({"type": "remove_lead", "lead": lead["id"]})
        self.assertIn("no lead", self.results()[-1]["error"])
        self.panel.handle({"type": "remove_lead", "lead": lead["id"], "tasks": "all"})
        self.assertFalse(self.results()[-1]["ok"])

    def test_a_lead_is_not_removed_while_another_action_runs(self):
        lead = self.store.new_lead("Billing")
        self.panel.handle({"type": "open_lead", "lead": lead["id"]})
        self.panel.handle({"type": "remove_lead", "lead": lead["id"]})
        self.assertEqual(self.results()[-1]["error"], "another action is still running")
        self.assertEqual(len(self.store.leads()), 1)

    def test_the_state_has_the_done_tasks_in_the_window_and_the_setting(self):
        old = self.store.new_task("Old")
        with mock.patch("harness.store.now", return_value=1_000):
            self.store.set_phase(old["id"], "done")
        fresh = self.store.new_task("Fresh")
        self.store.set_phase(fresh["id"], "done")
        waiting = self.store.new_task("Waiting")
        state = self.panel.build()
        self.assertEqual(state["settings"], {"done_days": 30})
        self.assertEqual([t["id"] for t in state["tasks"]], [fresh["id"], waiting["id"]])
        shown = {t["id"]: t for t in state["tasks"]}
        self.assertEqual(shown[fresh["id"]]["done_at"], self.store.task(fresh["id"])["done_at"])
        self.assertIsNone(shown[waiting["id"]]["done_at"])
        # All: the old one too; the window sends no message but the new state.
        self.panel.handle({"type": "set_done_days", "days": None})
        self.assertEqual(self.results()[-1], {"type": "result", "action": "set_done_days", "ok": True, "error": None})
        state = self.sent[-1]
        self.assertEqual((state["type"], state["settings"]), ("state", {"done_days": None}))
        self.assertEqual(sorted(t["id"] for t in state["tasks"]), sorted([old["id"], fresh["id"], waiting["id"]]))
        self.assertEqual(self.store.settings(), {"done_days": None})
        self.panel.handle({"type": "set_done_days", "days": 7})
        self.assertEqual(self.store.settings(), {"done_days": 7})
        # A message the harness does not take changes nothing.
        for bad in [{"days": 0}, {"days": "7"}, {"days": True}, {}]:
            self.panel.handle({"type": "set_done_days", **bad})
            self.assertFalse(self.results()[-1]["ok"], bad)
        self.assertEqual(self.store.settings(), {"done_days": 7})
        self.assertEqual(DAY_MS, 86_400_000)

    def test_the_leads_count_every_task_also_the_done_ones_outside_the_window(self):
        lead = self.store.new_lead("Billing")
        other = self.store.new_lead("Search")
        old = self.store.new_task("Old", lead["id"])
        with mock.patch("harness.store.now", return_value=1_000):
            self.store.set_phase(old["id"], "done")
        state = self.panel.build()
        self.assertEqual(state["tasks"], [])
        counts = {l["id"]: (l["tasks"], l["open"]) for l in state["leads"]}
        self.assertEqual(counts, {lead["id"]: (1, 0), other["id"]: (0, 0)})
        open_task = self.store.new_task("Retry", lead["id"])
        state = self.panel.build()
        self.assertEqual([t["id"] for t in state["tasks"]], [open_task["id"]])
        self.assertEqual({l["id"]: (l["tasks"], l["open"]) for l in state["leads"]}[lead["id"]], (2, 1))

    def delivered(self, approve=True):
        task = self.store.new_task("Retry")["id"]
        self.store.set_phase(task, "working")
        self.store.set_phase(task, "delivery")
        if approve:
            self.store.approve(task, "the tests pass")
        return task

    def test_a_task_in_delivery_shows_its_iteration_and_whether_its_reviewer_approved_it(self):
        task = self.delivered(approve=False)
        [shown] = self.panel.build()["tasks"]
        self.assertEqual((shown["phase"], shown["approved"], shown["iteration"], shown["needs_owner"]), ("delivery", False, 1, False))
        self.store.approve(task)
        self.store.set_phase(task, "working", "more")
        self.store.set_phase(task, "delivery")
        self.store.approve(task)
        [shown] = self.panel.build()["tasks"]
        self.assertEqual((shown["approved"], shown["iteration"], shown["needs_owner"]), (True, 2, True))

    def test_a_stopped_task_shows_why_as_a_question_does(self):
        task = self.delivered(approve=False)
        self.panel.build()
        self.store.set_phase(task, "working", "say which currency", "reviewer", "circles", "the spec is unclear")
        state = self.panel.build()
        [shown] = state["tasks"]
        note = "The work goes in circles.\nWhy: the spec is unclear\nStill to fix: say which currency"
        self.assertEqual((shown["phase"], shown["approved"], shown["needs_owner"], shown["note"]), ("delivery", False, True, note))
        self.assertIn("goes in circles", state["events"][0]["text"])

    def test_the_owner_closes_an_approved_task(self):
        task = self.delivered()
        self.panel.handle({"type": "task_done", "task": task})
        self.assertEqual(self.results()[-1], {"type": "result", "action": "task_done", "ok": True, "error": None, "task": task})
        self.assertEqual(self.store.task(task)["phase"], "done")
        self.assertEqual(self.sent[-1]["type"], "state")
        self.assertEqual(self.sent[-1]["tasks"][0]["phase"], "done")
        self.assertEqual(self.started, [])
        # Done already: not in delivery any more.
        self.panel.handle({"type": "task_done", "task": task})
        self.assertFalse(self.results()[-1]["ok"])
        self.assertIn("delivery", self.results()[-1]["error"])

    def test_the_owner_asks_for_another_iteration_and_its_worker_starts(self):
        task = self.delivered()
        self.panel.handle({"type": "task_iterate", "task": task, "note": "  log the retries too "})
        self.assertEqual(self.results()[-1], {"type": "result", "action": "task_iterate", "ok": True, "error": None, "task": task})
        record = self.store.task(task)
        self.assertEqual((record["phase"], record["iteration"], record["note_from"], record["note"], record["approved"]),
                         ("working", 2, "owner", "log the retries too", False))
        self.assertEqual(self.started, [task])

    def test_wrong_answers_to_a_task_change_nothing(self):
        task = self.delivered()
        working = self.store.new_task("Other")["id"]
        self.store.set_phase(working, "working")
        before = self.store.task(task)
        for bad in [{"type": "task_iterate", "task": task}, {"type": "task_iterate", "task": task, "note": "   "},
                    {"type": "task_iterate", "task": task, "note": 5}, {"type": "task_iterate", "task": task, "note": "x" * 2001},
                    {"type": "task_iterate", "task": working, "note": "more"}, {"type": "task_iterate", "task": "none", "note": "more"},
                    {"type": "task_iterate", "task": ["x"], "note": "more"}, {"type": "task_iterate", "task": "../x", "note": "more"},
                    {"type": "task_done", "task": working}, {"type": "task_done", "task": None}, {"type": "task_done"}]:
            self.panel.handle(bad)
            result = self.results()[-1]
            self.assertEqual((result["action"], result["ok"]), (bad["type"], False), bad)
            self.assertTrue(result["error"], bad)
        self.assertEqual(self.store.task(task), before)
        self.assertEqual(self.store.task(working)["phase"], "working")
        self.assertEqual(self.started, [])


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class PanelEventsTest(PanelTest):
    """A click on a task shows its lead's layout; the events say what failed and what changed."""

    def setUp(self):
        super().setUp()
        self.wall = Clock()
        self.panel.events.now = self.wall

    def events(self):
        return [(e["level"], e["text"]) for e in self.panel.build()["events"]]

    def test_a_click_on_a_task_shows_the_layout_of_its_lead_or_opens_it_again_and_says_so(self):
        lead = self.store.new_lead("Billing")
        self.store.set_lead_layout(lead["id"], "uid-1")
        task = self.store.new_task("Retry", lead["id"])["id"]
        self.panel.build()
        self.panel.handle({"type": "open_task", "task": task})
        self.assertEqual(self.request()["op"], "layouts")
        self.reply(ok=True, layouts=[{"uid": "uid-1"}])
        self.assertEqual(self.request()["op"], "show-layout")
        self.reply(ok=True)
        self.assertEqual(self.results()[-1], {"type": "result", "action": "open_task", "ok": True, "error": None})
        self.assertEqual(self.events(), [], "showing a layout that is there is no event")
        # Its layout closed meanwhile: a new one, and the events say so.
        self.panel.handle({"type": "open_task", "task": task})
        self.reply(ok=True, layouts=[])
        self.assertEqual(self.request()["op"], "open-layout")
        self.reply(ok=True, layout="uid-2")
        self.assertEqual(self.store.lead(lead["id"])["layout"], "uid-2")
        self.assertEqual(self.events(), [("info", "The layout of Billing was closed: it opened again for Retry.")])

    def test_a_task_whose_lead_is_gone_has_no_layout_which_the_events_say(self):
        orphan = self.store.new_task("Sync invoices")["id"]
        lead = self.store.new_lead("Reports")
        removed = self.store.new_task("Export", lead["id"])["id"]
        (self.store.root / "leads" / f"{lead['id']}.json").unlink()
        self.panel.handle({"type": "open_task", "task": orphan})
        self.panel.handle({"type": "open_task", "task": removed})
        self.panel.handle({"type": "open_task", "task": "task-none"})
        self.assertFalse(any("panesmith" in m for m in self.sent), "Panesmith is asked nothing")
        self.assertEqual([r["ok"] for r in self.results()], [False, False, False])
        levels, texts = zip(*self.events())
        self.assertEqual(set(levels), {"error"})
        self.assertIn("Open task: no task task-none", texts[0])
        self.assertEqual(texts[1], f"Open task: the lead of Export ({lead['id']}) was removed, so it has no layout to show.")
        self.assertEqual(texts[2], "Open task: Sync invoices has no lead, so it has no layout to show.")

    def test_what_failed_is_an_event(self):
        self.panel.handle({"type": "new_lead", "name": "A", "dir": str(self.base)})
        self.panel.handle({"type": "new_lead", "name": "B", "dir": str(self.base)})
        self.panel.clock = lambda: 1000.0
        self.panel.check_timeout()
        self.panel.handle({"type": "nonsense"})
        self.assertEqual(self.events(), [
            ("error", "invalid window message"),
            ("error", "New lead: Panesmith did not answer within 30 s"),
            ("error", "New lead: another action is still running"),
        ])
        self.assertEqual(self.sent[-1]["type"], "state", "the window gets the event at once")

    def test_the_events_say_what_changed_on_the_tasks_and_leads_since_the_last_state(self):
        lead = self.store.new_lead("Billing")
        old = self.store.new_task("Old", lead["id"])["id"]
        self.store.set_phase(old, "done")
        task = self.store.new_task("Retry", lead["id"])["id"]
        self.assertEqual(self.events(), [], "the first state is where the events start from")
        self.store.set_phase(task, "working")
        fresh = self.store.new_task("Fresh", lead["id"])["id"]
        self.store.new_lead("Reports")
        self.assertCountEqual(self.events(), [("", "New lead Reports."), ("", "New task Fresh in Spec."), ("", "Retry went to Working.")])
        self.panel.events.clear()
        self.store.set_phase(task, "delivery")
        self.store.set_phase(task, "working", "the CHF test fails", "reviewer")
        self.store.ask_owner(fresh, "Which currency?")
        self.assertEqual(self.events(), [("ask", "Fresh asks you: Which currency?")], "only the change between two states")
        self.store.set_phase(task, "delivery")
        self.panel.build()
        self.store.set_phase(task, "working", "the CHF test fails", "reviewer")
        self.assertEqual(self.events()[0], ("", "Retry went back to Working: the reviewer found what to fix."))
        self.store.set_phase(task, "delivery")
        self.store.approve(task)
        self.assertEqual(self.events()[:2], [("good", "The reviewer approved Retry: it waits for you."), ("", "Retry went to Delivery.")])
        self.panel.events.clear()
        self.store.set_phase(task, "done")
        self.store.remove_lead(self.store.leads()[1]["id"])
        self.assertEqual(self.events(), [("", "The lead Reports was removed."), ("good", "Retry is done.")])
        # A done task that shows again, as the window of done tasks grew, is no new task.
        self.store.set_done_days(1)
        record = self.store.task(old) | {"done_at": int((self.wall.now - 5 * 86400) * 1000)}
        (self.store.task_dir(old) / "task.json").write_text(json.dumps(record))
        self.panel.events.clear()
        self.panel.build()
        self.store.set_done_days(None)
        self.assertEqual(self.events(), [])

    def test_the_events_say_when_a_role_starts_ends_or_waits(self):
        task = self.store.new_task("Retry")["id"]
        self.store.set_session("task", task, "worker", {"role": "worker", "agent": "claude", "pid": os.getpid()})
        live = {os.getpid(): {"pid": os.getpid(), "sessionId": "S1", "status": "busy"}}
        with mock.patch.object(sessions_lib, "registry", return_value={}):
            self.panel.build()
        with mock.patch.object(sessions_lib, "registry", return_value=live):
            self.assertEqual(self.events(), [("info", "The worker of Retry started.")])
        live[os.getpid()]["waitingFor"] = "approve Bash"
        with mock.patch.object(sessions_lib, "registry", return_value=live):
            self.assertEqual(self.events()[0], ("ask", "The worker of Retry waits for you: approve Bash."))
        with mock.patch.object(sessions_lib, "registry", return_value={}):
            self.assertEqual(self.events()[0], ("", "The worker of Retry ended."))

    def test_an_event_shows_for_half_an_hour_and_the_owner_clears_them(self):
        self.panel.handle({"type": "nonsense"})
        self.wall.now += panel_main.EVENTS_S - 1
        self.assertEqual(len(self.events()), 1)
        self.wall.now += 2
        self.assertEqual(self.events(), [])
        self.panel.handle({"type": "nonsense"})
        self.panel.handle({"type": "clear_events"})
        self.assertEqual(self.sent[-1]["events"], [])
        for _ in range(panel_main.MAX_EVENTS + 5):
            self.panel.events.add("", "x")
        self.assertEqual(len(self.events()), panel_main.MAX_EVENTS)

    def test_a_state_that_cannot_be_read_is_an_event_once(self):
        self.store.new_lead("Billing")
        (self.store.root / "leads" / "broken.json").write_text("{")
        with mock.patch.object(self.store, "status", side_effect=panel_main.HarnessError("leads/broken.json cannot be read")):
            self.panel.send_state()
            self.panel.send_state(force=True)
        self.assertEqual([e["text"] for e in self.sent[-1]["events"]],
                         ["The state of the harness cannot be read: leads/broken.json cannot be read"])
