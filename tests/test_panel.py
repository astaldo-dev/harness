import os
from unittest import mock

from helpers import TempCase

from harness import sessions as sessions_lib
from harness.store import Store
from panel import main as panel_main


class PanelTest(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.sent = []
        self.panel = panel_main.Panel(self.sent.append, store=self.store, clock=lambda: 0.0)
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
        self.assertEqual(terminal["terminal"], {"name": "lead", "dir": str(self.base), "run": "lead", "args": {"lead": lead["id"]}})
        self.assertEqual(cockpit["window"]["app"], "lead-cockpit")
        self.assertEqual(cockpit["window"]["params"], {"lead": lead["id"]})
        self.reply(ok=True, layout="uid-1")
        self.assertEqual(self.store.lead(lead["id"])["layout"], "uid-1")
        self.assertEqual(self.results()[-1], {"type": "result", "action": "new_lead", "ok": True, "error": None})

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

    def test_a_role_starts_in_a_terminal_of_the_leads_layout(self):
        lead = self.store.new_lead("Billing")
        self.store.set_lead_layout(lead["id"], "uid-1")
        task = self.store.new_task("Retry failed charges", lead["id"], str(self.base))
        self.panel.handle({"type": "start", "task": task["id"], "role": "worker"})
        self.assertEqual(self.request() | {"id": None}, {
            "id": None, "op": "run", "command": "worker", "args": {"task": task["id"]}, "name": f"worker-{task['id']}",
            "dir": str(self.base), "layout": "uid-1",
        })
        self.reply(ok=False, error="the user did not allow it")
        self.assertEqual(self.results()[-1]["error"], "the user did not allow it")
        self.panel.handle({"type": "start", "task": task["id"], "role": "lead"})
        self.assertFalse(self.results()[-1]["ok"])

    def test_one_action_at_a_time_and_panesmith_that_does_not_answer(self):
        self.panel.handle({"type": "new_lead", "name": "A"})
        self.panel.handle({"type": "new_lead", "name": "B"})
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
        self.assertEqual(shown["roles"], {"worker": {"state": "working", "waiting": None, "terminal": "t3"}})
