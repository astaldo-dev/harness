import os
from unittest import mock

from helpers import TempCase

from harness import sessions as sessions_lib
from harness.store import Store
from notes import main as notes_main


class NotesTest(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.sent = []
        self.notes = notes_main.Notes(self.sent.append, store=self.store, clock=lambda: 0.0)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.base / "claude")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self):
        """The last request to Panesmith."""
        return next(m["panesmith"] for m in reversed(self.sent) if "panesmith" in m)

    def reply(self, **answer):
        self.notes.handle({"panesmith": {"id": self.request()["id"], **answer}})

    def results(self):
        return [m for m in self.sent if m.get("type") == "result"]

    def state(self):
        return next(m for m in reversed(self.sent) if m.get("type") == "state")

    def running(self, lead, shell=77):
        """Lead `lead` runs as this process, under the shell `shell`."""
        self.store.set_session("lead", lead, "lead", {"role": "lead", "agent": "claude", "pid": os.getpid()})
        live = {os.getpid(): {"pid": os.getpid(), "sessionId": "S1", "status": "idle"}}
        registry = mock.patch.object(sessions_lib, "registry", return_value=live)
        parents = mock.patch.object(sessions_lib, "parents", return_value={os.getpid(): shell})
        registry.start()
        parents.start()
        self.addCleanup(registry.stop)
        self.addCleanup(parents.stop)

    def test_the_state_has_the_notes_and_the_leads_with_whether_they_run(self):
        billing = self.store.new_lead("Billing")["id"]
        search = self.store.new_lead("Search")["id"]
        note = self.store.new_note("Retry", "Body", "pink")["id"]
        self.store.send_note(note, billing, "soon")
        self.running(billing)
        self.notes.tick()
        self.assertEqual(self.request()["op"], "terminals")
        self.reply(ok=True, terminals=[{"id": "t1", "name": billing, "shell": 77}])
        state = self.state()
        self.assertEqual({lead["id"]: lead for lead in state["leads"]},
                         {billing: {"id": billing, "name": "Billing", "running": True},
                          search: {"id": search, "name": "Search", "running": False}})
        [shown] = state["notes"]
        self.assertEqual((shown["id"], shown["state"], shown["lead_name"], shown["extra"], shown["color"]),
                         (note, "waiting", "Billing", "soon", "pink"))
        self.assertIn("yellow", state["colors"])
        # The same state is not sent again; a change shows at the next tick.
        count = len(self.sent)
        self.notes.tick()
        self.reply(ok=True, terminals=[{"id": "t1", "name": billing, "shell": 77}])
        self.assertEqual(len(self.sent), count + 1)
        self.store.deliver_notes(billing)
        self.notes.tick()
        self.reply(ok=True, terminals=[{"id": "t1", "name": billing, "shell": 77}])
        self.assertEqual(self.state()["notes"][0]["state"], "delivered")

    def test_new_update_and_remove(self):
        self.notes.handle({"type": "new", "title": "Idea", "body": "One\ntwo", "color": "green"})
        result = self.results()[-1]
        self.assertTrue(result["ok"], result)
        [note] = self.store.notes()
        self.assertEqual(result["note"], note["id"])
        self.assertEqual((note["title"], note["body"], note["color"], note["state"]), ("Idea", "One\ntwo", "green", "draft"))
        self.assertEqual(self.state()["notes"][0]["id"], note["id"])
        self.notes.handle({"type": "update", "note": note["id"], "title": "Better idea", "color": "blue"})
        self.assertTrue(self.results()[-1]["ok"])
        changed = self.store.note(note["id"])
        self.assertEqual((changed["title"], changed["body"], changed["color"]), ("Better idea", "One\ntwo", "blue"))
        self.notes.handle({"type": "remove", "note": note["id"]})
        self.assertEqual(self.results()[-1], {"type": "result", "action": "remove", "note": note["id"], "ok": True, "error": None})
        self.assertEqual(self.store.notes(), [])

    def test_messages_of_the_window_are_checked(self):
        note = self.store.new_note("Fine")["id"]
        for message in [{"type": "new"}, {"type": "new", "title": 5}, {"type": "new", "title": "T", "body": ["x"]},
                        {"type": "new", "title": "T", "color": "red"}, {"type": "new", "title": "x" * 201},
                        {"type": "update", "note": note, "title": {"a": 1}}, {"type": "update", "note": "../x"},
                        {"type": "remove", "note": None}, {"type": "remove", "note": "note-00000000"},
                        {"type": "send", "note": note}, {"type": "send", "note": note, "lead": "lead-none"},
                        {"type": "send", "note": note, "lead": 3}]:
            with self.subTest(message=message):
                self.notes.handle(message)
                result = self.results()[-1]
                self.assertFalse(result["ok"])
                self.assertIsNone(self.notes.operation)
        self.notes.handle({"type": "exec", "command": "rm"})
        self.assertEqual(self.sent[-1], {"type": "error", "error": "invalid window message"})
        self.notes.handle(["state"])
        self.assertEqual(self.sent[-1], {"type": "error", "error": "invalid window message"})
        self.assertEqual([n["title"] for n in self.store.notes()], ["Fine"])
        self.assertEqual(self.store.note(note)["state"], "draft")

    def test_a_note_for_a_lead_that_runs_only_waits_for_it(self):
        lead = self.store.new_lead("Billing")["id"]
        note = self.store.new_note("Retry")["id"]
        self.running(lead)
        self.notes.handle({"type": "send", "note": note, "lead": lead, "extra": "by Friday"})
        self.assertEqual(self.request()["op"], "terminals")
        self.reply(ok=True, terminals=[{"id": "t1", "name": lead, "shell": 77, "idle": False}])
        self.assertEqual(self.results()[-1], {"type": "result", "action": "send", "note": note, "ok": True,
                                              "error": None, "sent": True})
        self.assertNotIn("run", [m["panesmith"]["op"] for m in self.sent if "panesmith" in m])
        record = self.store.note(note)
        self.assertEqual((record["state"], record["lead"], record["extra"]), ("waiting", lead, "by Friday"))

    def test_a_lead_that_does_not_run_starts_in_its_terminal(self):
        lead = self.store.new_lead("Billing", str(self.base))["id"]
        note = self.store.new_note("Retry")["id"]
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[{"id": "t1", "name": "other", "idle": True},
                                       {"id": "t4", "name": lead, "idle": True}])
        run = self.request()
        self.assertEqual({k: v for k, v in run.items() if k != "id"},
                         {"op": "run", "command": "lead", "args": {"lead": lead}, "terminal": "t4"})
        self.reply(ok=True, terminal="t4")
        self.assertTrue(self.results()[-1]["ok"])
        self.assertEqual(self.store.note(note)["state"], "waiting")

    def test_a_lead_without_a_terminal_starts_in_a_new_one_in_its_folder(self):
        lead = self.store.new_lead("Billing", str(self.base))["id"]
        self.store.set_lead_layout(lead, "uid-1")
        note = self.store.new_note("Retry")["id"]
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[{"id": "t1", "name": "x", "layoutUid": "uid-1"}])
        run = self.request()
        self.assertEqual({k: v for k, v in run.items() if k != "id"},
                         {"op": "run", "command": "lead", "args": {"lead": lead}, "name": lead,
                          "dir": str(self.base), "layout": "uid-1"})
        self.reply(ok=True, terminal="t9")
        self.assertTrue(self.results()[-1]["ok"])
        # Its layout closed: the layout of the window.
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[])
        self.assertNotIn("layout", self.request())

    def test_a_lead_that_cannot_start_leaves_the_note_waiting_and_says_why(self):
        lead = self.store.new_lead("Billing")["id"]
        note = self.store.new_note("Retry")["id"]
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[{"id": "t4", "name": lead, "idle": False, "program": "vim"}])
        result = self.results()[-1]
        self.assertEqual((result["ok"], result["sent"]), (False, True))
        self.assertIn("vim runs in its terminal", result["error"])
        self.assertIn("gets it when it starts", result["error"])
        self.assertEqual(self.store.note(note)["state"], "waiting")
        # Panesmith refuses.
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[])
        self.reply(ok=False, error="the command is not allowed")
        result = self.results()[-1]
        self.assertFalse(result["ok"])
        self.assertIn("the command is not allowed", result["error"])
        self.assertEqual(self.store.note(note)["state"], "waiting")
        # Panesmith does not answer.
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.reply(ok=True, terminals=[])
        self.notes.clock = lambda: 1000.0
        self.notes.check_timeout()
        self.assertIn("did not answer", self.results()[-1]["error"])
        self.assertIsNone(self.notes.operation)

    def test_one_action_at_a_time(self):
        lead = self.store.new_lead("Billing")["id"]
        note = self.store.new_note("Retry")["id"]
        self.notes.handle({"type": "send", "note": note, "lead": lead})
        self.notes.handle({"type": "remove", "note": note})
        self.assertEqual(self.results()[-1]["error"], "another action is still running")
        self.assertEqual(len(self.store.notes()), 1)
