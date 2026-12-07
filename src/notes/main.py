"""The backend of Notes: the owner's notes on a board, and sending one to a lead.

Every `TICK_S` seconds the backend asks Panesmith for the terminals; with the answer it reads the notes and the leads
of the harness's state, whether each lead runs (its recorded session is alive, and the terminal it runs in), and
sends `state` when it changed: a note a lead got or resolved shows within a tick.

From the window (untrusted, checked):
- `state`: answers `state`;
- `new` (`title`, `body`, `color`): a new note, a draft;
- `update` (`note`, and any of `title`, `body`, `color`);
- `remove` (`note`): in any state;
- `send` (`note`, `lead`, `extra`): the note waits for the lead (`Store.send_note`). A lead that runs gets it from its
  `harness note wait`; one that does not is started: `harness run lead <lead>` in its terminal (named by the lead's
  id) while only a shell waits there, else in a new terminal of that name in the lead's folder. When it cannot start,
  the note stays waiting and the `result` says why; the lead gets it when it starts.

To the window: `state` (`notes`, `leads`, `colors`, `error`), `result` (`action`, `ok`, `error`, `note`, and for
`send` `sent`: the note waits for its lead, even when the lead could not start), `error` (`error`).

Panesmith hears `{"panesmith": {"id", "op", ...}}` (`terminals`, `run`) and answers on stdin. One action runs at a
time: a flow is a generator whose every `yield` is a request to Panesmith and whose `return` is the error or `None`.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time

from harness import sessions as sessions_lib
from harness.store import NOTE_COLORS, HarnessError, Store

TICK_S = 2.0
TIMEOUT_S = 30.0
MAX_MESSAGE = 1_000_000
NOTE_KEYS = ("id", "title", "body", "color", "state", "lead", "extra", "sent", "result", "created", "updated")


def text_or_none(value, what):
    """A text of the window's message, or `None` when it is missing."""
    if value is None or isinstance(value, str):
        return value
    raise HarnessError(f"{what} is a text")


class Notes:
    def __init__(self, send, store=None, sessions=None, clock=time.monotonic):
        self.send = send
        self.store = store or Store()
        self.sessions = sessions or sessions_lib.Sessions()
        self.clock = clock
        self.requests = 0
        self.asked = None  # the id of the `terminals` request that waits for its answer
        self.terminals = []
        self.operation = None  # {"flow", "action", "note", "request", "deadline"}
        self.last = None

    # -- state -------------------------------------------------------------------------------------------------------

    def request(self, body):
        self.requests += 1
        request = str(self.requests)
        self.send({"panesmith": {"id": request, **body}})
        return request

    def tick(self):
        if self.asked is None:
            self.asked = self.request({"op": "terminals"})
        self.check_timeout()

    def leads(self, terminals):
        """Each lead with whether it runs and the terminal it runs in, as the panel and the cockpit see it."""
        live = sessions_lib.registry()
        table = sessions_lib.parents()
        shells = [(item.get("id"), item.get("shell")) for item in terminals if type(item.get("shell")) is int]
        found, pids = [], set()
        for lead in self.store.leads():
            recorded = lead.get("session")
            if isinstance(recorded, dict):
                pids.add(recorded.get("pid"))
            session = self.sessions.session(recorded, live)
            running = session is not None and session["state"] != "ended"
            terminal = None
            if running and type(session.get("pid")) is int:
                terminal = next((t for t, shell in shells if sessions_lib.under(session["pid"], shell, table)), None)
            found.append({"id": lead["id"], "name": lead.get("name"), "dir": lead.get("dir"),
                          "layout": lead.get("layout"), "running": running, "terminal": terminal})
        self.sessions.forget(pids)
        return found

    def build(self):
        leads = self.leads(self.terminals)
        names = {lead["id"]: lead["name"] for lead in leads}
        notes = [{key: note.get(key) for key in NOTE_KEYS} | {"lead_name": names.get(note.get("lead"))}
                 for note in self.store.notes()]
        shown = [{key: lead[key] for key in ("id", "name", "running")} for lead in leads]
        return {"type": "state", "notes": notes, "leads": shown, "colors": list(NOTE_COLORS), "error": None}

    def send_state(self, force=False):
        try:
            message = self.build()
        except HarnessError as failure:
            message = {"type": "state", "notes": [], "leads": [], "colors": list(NOTE_COLORS), "error": str(failure)}
        if not force and message == self.last:
            return
        self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self.send({"type": "error", "error": "The notes are too many to show."})
            return
        self.send(message)

    # -- messages ----------------------------------------------------------------------------------------------------

    def handle(self, message):
        if isinstance(message, dict) and set(message) == {"panesmith"}:
            self.answer(message["panesmith"])
            return
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "state":
            self.send_state(force=True)
        elif kind == "new":
            self.start_operation(kind, None, self.new_flow(message.get("title"), message.get("body"), message.get("color")))
        elif kind == "update":
            self.start_operation(kind, message.get("note"), self.update_flow(
                message.get("note"), message.get("title"), message.get("body"), message.get("color")))
        elif kind == "remove":
            self.start_operation(kind, message.get("note"), self.remove_flow(message.get("note")))
        elif kind == "send":
            self.start_operation(kind, message.get("note"), self.send_flow(
                message.get("note"), message.get("lead"), message.get("extra")))
        else:
            self.send({"type": "error", "error": "invalid window message"})

    def answer(self, body):
        if not isinstance(body, dict):
            return
        if body.get("id") is not None and body.get("id") == self.asked:
            self.asked = None
            self.terminals = [item for item in body.get("terminals") or [] if isinstance(item, dict)] if body.get("ok") else []
            self.send_state()
            return
        operation = self.operation
        if operation is None or operation["request"] is None or body.get("id") != operation["request"]:
            return
        self.advance(body)

    # -- actions -----------------------------------------------------------------------------------------------------

    def start_operation(self, action, note, flow):
        note = note if isinstance(note, str) else None
        if self.operation is not None:
            flow.close()
            self.send({"type": "result", "action": action, "note": note, "ok": False,
                       "error": "another action is still running"})
            return
        self.operation = {"flow": flow, "action": action, "note": note, "request": None, "deadline": None}
        self.advance(None)

    def advance(self, response):
        operation = self.operation
        try:
            body = operation["flow"].send(response)
        except StopIteration as done:
            error = done.value
        except HarnessError as failure:
            error = str(failure)
        else:
            operation["request"] = self.request(body)
            operation["deadline"] = self.clock() + TIMEOUT_S
            return
        self.operation = None
        result = {"type": "result", "action": operation["action"], "note": operation["note"], "ok": error is None,
                  "error": error}
        if operation["action"] == "send":
            result["sent"] = operation.get("sent", False)
        self.send(result)
        self.send_state(force=True)

    def check_timeout(self):
        operation = self.operation
        if operation is not None and operation["deadline"] is not None and self.clock() >= operation["deadline"]:
            operation["request"] = None
            self.advance({"ok": False, "error": f"Panesmith did not answer within {TIMEOUT_S:g} s"})

    @staticmethod
    def refusal(response):
        error = response.get("error") if isinstance(response, dict) else None
        return error if isinstance(error, str) and error else "Panesmith refused the request"

    def new_flow(self, title, body, color):
        if not isinstance(title, str):
            return "a note has a title"
        note = self.store.new_note(title, text_or_none(body, "a note's body"), text_or_none(color, "a color"))
        self.operation["note"] = note["id"]
        return None
        yield  # a flow, though it asks Panesmith nothing

    def update_flow(self, note, title, body, color):
        if not isinstance(note, str):
            return "note is the id of a note"
        self.store.update_note(note, text_or_none(title, "a title"), text_or_none(body, "a note's body"),
                               text_or_none(color, "a color"))
        return None
        yield

    def remove_flow(self, note):
        if not isinstance(note, str):
            return "note is the id of a note"
        self.store.remove_note(note)
        return None
        yield

    def send_flow(self, note, lead_id, extra):
        """The note waits for the lead; a lead that does not run is started, so it gets it."""
        if not isinstance(note, str):
            return "note is the id of a note"
        if not isinstance(lead_id, str):
            return "send the note to a lead"
        self.store.send_note(note, lead_id, text_or_none(extra, "the extra description"))
        self.operation["sent"] = True
        listing = yield {"op": "terminals"}
        terminals = [item for item in listing.get("terminals") or [] if isinstance(item, dict)] if listing.get("ok") else []
        lead = next((item for item in self.leads(terminals) if item["id"] == lead_id), None)
        if lead is None:
            return f"no lead {lead_id}"
        if lead["running"]:
            return None  # its `harness note wait` gets the note
        why = yield from self.start_lead(lead, terminals)
        if why is None:
            return None
        return f"The note waits for {lead['name']}, who could not start: {why}. {lead['name']} gets it when it starts."

    def start_lead(self, lead, terminals):
        """`harness run lead` in the lead's terminal while only a shell waits there, else in a new terminal named by
        the lead's id in its folder (and in its layout while that is open). The error, or `None`."""
        own = [t for t in terminals if t.get("name") == lead["id"] and isinstance(t.get("id"), str)]
        run = {"op": "run", "command": "lead", "args": {"lead": lead["id"]}}
        if own:
            idle = next((t for t in own if t.get("idle") is True), None)
            if idle is None:
                busy = own[0]
                program = busy.get("program") if isinstance(busy.get("program"), str) else "another program"
                return f"{program} runs in its terminal {busy.get('name')}"
            run["terminal"] = idle["id"]
        else:
            run["name"] = lead["id"]
            if lead.get("dir"):
                run["dir"] = lead["dir"]
            if lead.get("layout") and any(t.get("layoutUid") == lead["layout"] for t in terminals):
                run["layout"] = lead["layout"]
        started = yield run
        return None if started.get("ok") else self.refusal(started)


def main(argv, script):
    send_lock = threading.Lock()

    def send(message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with send_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    notes = Notes(send)
    lines = queue.Queue()

    def read_stdin():
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", errors="replace")
            if line.strip():
                lines.put(line)
        lines.put(None)

    threading.Thread(target=read_stdin, daemon=True).start()
    next_tick = time.monotonic()
    try:
        while True:
            try:
                line = lines.get(timeout=max(0.0, next_tick - time.monotonic()))
            except queue.Empty:
                line = ""
            if line is None:
                return 0
            if line:
                try:
                    notes.handle(json.loads(line))
                except ValueError:
                    send({"type": "error", "error": "invalid window message"})
            if time.monotonic() >= next_tick:
                notes.tick()
                next_tick = time.monotonic() + TICK_S
    except BrokenPipeError:
        return 0
