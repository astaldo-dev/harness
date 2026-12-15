"""The backend of a lead's cockpit: its agents graph, Files and Git.

The window's params name the lead (`{"lead": "<lead id>"}`, in `PANESMITH_PARAMS`). Every `TICK_S` seconds the backend
asks Panesmith for the terminals (`{"panesmith": {"id", "op": "terminals"}}`); with the answer it reads the lead and
its tasks from the harness's state (those not done, and the done ones within the window of `Store.settings`, which the
Control panel sets), the agent session of each recorded role (`harness.sessions`) and which terminal each session
runs in; a done task comes with its `done_at` and without sessions. The window gets `state` when it changed; Files
gets the lead's folder and the folder of each open task (with its `spec.md`, from the moment the lead makes it) and
its worktree as roots, and the roots of Files are the tabs of Git.

From the window: `state` (answers `state`), `start_lead` (the lead again: shows its terminal while it runs, else
runs `harness run lead <lead>` in a terminal of this layout where only a shell waits, the one it ran in or one named
`lead`, else in a new terminal `lead` in its folder; answers `lead_started` with `ok` and `error`), the messages of
Files (`files.MESSAGE_TYPES`) and of Git
(`git.MESSAGE_TYPES`); another `type` is an `error`. To the window: `state` (`lead`, `session`, `resumable`: the lead
started again goes on in the session it had, `tasks`, `error`),
`error` (`error`), and the messages of Files and Git.

`backend.py --search` is the search child of Files.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

from cockpit import files as files_lib
from cockpit import git as git_lib
from harness import agents
from harness import sessions as sessions_lib
from harness.store import HarnessError, Store, done_time, iteration_of

TICK_S = 2.0
STOP_S = 5.0
MAX_MESSAGE = 1_000_000
ROLES = ("worker", "reviewer")


def lead_of(params):
    """The lead the window shows, from its params."""
    try:
        data = json.loads(params or "null")
    except ValueError:
        return None
    lead = data.get("lead") if isinstance(data, dict) else None
    return lead if isinstance(lead, str) else None


class Cockpit:
    """Asks for the terminals and answers `state`. The state is built in a thread of its own (`serve`): reading the
    sessions takes a moment, and the window, Files and Git do not wait for it."""

    def __init__(self, send, files, lead, store=None, sessions=None):
        self.send = send
        self.files = files
        self.lead = lead
        self.store = store or Store()
        self.sessions = sessions or sessions_lib.Sessions()
        self.inbox = queue.Queue()
        self.lock = threading.Lock()
        self.asked = 0
        self.waiting = False
        self.current = None  # the last state, `None` before the first
        self.last = None  # the last `state` sent
        self.terminals = []  # the last answer to `terminals`
        self.lead_terminal = None  # the terminal the lead last ran in
        self.starting = None  # the id of the request that starts the lead
        self.started_at = 0.0  # when it was sent: one Panesmith does not answer is given up after STOP_S * 6
        self.runs = 0

    def ask(self):
        if self.waiting:
            return
        self.asked += 1
        self.waiting = True
        self.send({"panesmith": {"id": self.asked, "op": "terminals"}})

    def answer(self, reply):
        if not isinstance(reply, dict):
            return
        if self.starting is not None and reply.get("id") == self.starting:
            self.starting = None
            error = None if reply.get("ok") is True else (reply.get("error") or "Panesmith refused to start the lead")
            self.send({"type": "lead_started", "ok": error is None, "error": error})
            return
        if reply.get("id") != self.asked:
            return
        terminals = reply.get("terminals") if reply.get("ok") is True else []
        self.terminals = [item for item in terminals or [] if isinstance(item, dict)]
        self.inbox.put(self.terminals)

    def start_lead(self):
        """The lead again: its terminal shown while it runs, else `harness run lead` in a terminal of this layout where
        only a shell waits (the one it ran in, else one named `lead`), else in a new terminal `lead` in its folder.
        `harness run lead` goes on in the session the lead had while its agent keeps it (`resumable` of the state)."""
        if self.starting is not None and time.monotonic() - self.started_at > STOP_S * 6:
            self.starting = None
        if self.lead is None or self.starting is not None:
            self.send({"type": "lead_started", "ok": False, "error": "the lead is starting already" if self.lead else "This window shows no lead."})
            return
        with self.lock:
            session = (self.current or {}).get("session") or None
        self.runs += 1
        self.starting = f"lead-{self.runs}"
        self.started_at = time.monotonic()
        if session and session.get("state") != "ended" and session.get("terminal"):
            self.send({"panesmith": {"id": self.starting, "op": "show", "terminal": session["terminal"]}})
            return
        here = [t for t in self.terminals if t.get("here") is True and t.get("idle") is True]
        chosen = next((t for t in here if t.get("id") == self.lead_terminal), None) or next(
            (t for t in here if t.get("name") in (self.lead, "lead")), None)
        run = {"id": self.starting, "op": "run", "command": "lead", "args": {"lead": self.lead}}
        if chosen is not None:
            run["terminal"] = chosen["id"]
        else:
            run["name"] = self.lead
            try:
                folder = self.store.lead(self.lead).get("dir")
            except HarnessError:
                folder = None
            if folder:
                run["dir"] = folder
        self.send({"panesmith": run})

    def serve(self):
        while True:
            terminals = self.inbox.get()
            if terminals is None:
                return
            self.update(terminals)
            self.waiting = False

    def build(self, terminals):
        """The lead, its session and its open tasks with the sessions of their roles."""
        if self.lead is None:
            return {"lead": None, "session": None, "tasks": [], "error": "This window shows no lead."}
        lead = self.store.lead(self.lead)
        live = sessions_lib.registry()
        table = sessions_lib.parents()
        shells = [(item.get("id"), item.get("shell")) for item in terminals if type(item.get("shell")) is int]

        def terminal_of(pid):
            return next((terminal for terminal, shell in shells if sessions_lib.under(pid, shell, table)), None)

        def with_terminal(session):
            if session is not None:
                session["terminal"] = terminal_of(session["pid"]) if session["state"] != "ended" else None
            return session

        pids = set()
        lead_session = with_terminal(self.sessions.session(lead.get("session"), live))
        if lead_session and lead_session.get("terminal"):
            self.lead_terminal = lead_session["terminal"]
        if isinstance(lead.get("session"), dict):
            pids.add(lead["session"].get("pid"))
        tasks = []
        for task in self.store.shown_tasks():
            if task.get("lead") != self.lead:
                continue
            if task.get("phase") == "done":
                # Shown muted, without its sessions: no one works on it any more.
                tasks.append({key: task.get(key) for key in ("id", "title", "phase", "note", "needs_owner", "approved", "branch", "worktree")}
                             | {"folder": str(self.store.task_dir(task["id"])), "sessions": [], "done_at": done_time(task), "iteration": iteration_of(task)})
                continue
            recorded = task.get("sessions") if isinstance(task.get("sessions"), dict) else {}
            found = []
            for role in ROLES:
                session = with_terminal(self.sessions.session(recorded.get(role), live))
                if isinstance(recorded.get(role), dict):
                    pids.add(recorded[role].get("pid"))
                if session is not None:
                    found.append(session)
            tasks.append({key: task.get(key) for key in ("id", "title", "phase", "note", "needs_owner", "approved", "branch", "worktree")}
                         | {"folder": str(self.store.task_dir(task["id"])), "sessions": found, "done_at": None, "iteration": iteration_of(task)})
        self.sessions.forget(pids)
        return {"lead": {key: lead.get(key) for key in ("id", "name", "dir")}, "session": lead_session,
                "resumable": agents.session_to_resume(lead) is not None, "tasks": tasks, "error": None}

    def update(self, terminals):
        try:
            current = self.build(terminals)
        except HarnessError as failure:
            current = {**(self.current or {"lead": None, "session": None, "tasks": []}), "error": str(failure)}
        except Exception as failure:  # the window keeps what it had and shows why
            print(f"error: cockpit: {failure!r}", file=sys.stderr)
            current = {**(self.current or {"lead": None, "session": None, "tasks": []}), "error": f"Reading the lead failed: {failure}"}
        with self.lock:
            self.current = current
        lead = current.get("lead") or {}
        # The lead's folder, then each open task's: its folder with spec.md from the start, its worktree once it has one.
        # A done task's are not watched.
        roots = [lead["dir"]] if lead.get("dir") else []
        kinds = {}
        for task in current.get("tasks", []):
            if task.get("phase") == "done":
                continue
            for kind, path in (("task", task.get("folder")), ("worktree", task.get("worktree"))):
                if path:
                    roots.append(path)
                    kinds.setdefault(path, kind)
        self.files.post(("sessions", roots, kinds))
        self.send_state()

    def message(self):
        return {"type": "state", **(self.current or {"lead": None, "session": None, "tasks": [], "error": None})}

    def send_state(self, force=False):
        with self.lock:
            message = self.message()
            if not force and message == self.last:
                return
            self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self.send({"type": "error", "error": "The lead's state is too large to show."})
            return
        self.send(message)


class FilesUnavailable:
    """Instead of `Files` when it cannot start: the window's messages of Files get `files_error`."""

    def __init__(self, error, send):
        self.error = error
        self.send = send

    def post(self, item):
        if item is not None and item[0] == "message":
            self.send({"type": "files_error", "error": self.error})


def main(argv, script):
    if argv[1:] == ["--search"]:
        return files_lib.search_main(argv[1:])
    send_lock = threading.Lock()

    def send(message):
        # Bytes, not text: a strict stdout would end the backend at a file name that is not UTF-8.
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with send_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    here = Path.cwd()  # the window's folder
    git = git_lib.Git(here / "git.json", send)
    git.start()

    def send_files(message):
        send(message)
        if message.get("type") == "roots":
            git.post(("roots", [{"id": root["id"], "path": root["path"], "missing": root["missing"]}
                                for root in message["roots"]]))

    search = [sys.executable, "-I", os.path.abspath(script), "--search"]
    try:
        files = files_lib.Files(here / "files.json", send_files, search)
    except OSError as error:
        print(f"error: files: {error}", file=sys.stderr)
        files = FilesUnavailable(f"watching files: {error.strerror or error}", send)
        git.post(("roots", []))
    else:
        files.start()
    cockpit = Cockpit(send, files, lead_of(os.environ.get("PANESMITH_PARAMS")))
    threads = [threading.Thread(target=cockpit.serve, daemon=True)]
    if isinstance(files, files_lib.Files):
        threads.append(threading.Thread(target=files.serve, daemon=True))
    threads.append(threading.Thread(target=git.serve, daemon=True))
    for thread in threads:
        thread.start()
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
                files.post(None)
                git.post(None)
                cockpit.inbox.put(None)
                for thread in threads:
                    thread.join(STOP_S)
                return 0
            if line:
                route(line, cockpit, files, git, send)
            if time.monotonic() >= next_tick:
                cockpit.ask()
                next_tick = time.monotonic() + TICK_S
    except BrokenPipeError:
        return 0
    finally:
        git.stop_net()
        if isinstance(files, files_lib.Files):
            files.cancel_search()


def route(line, cockpit, files, git, send):
    """A line on stdin: Panesmith's answer, or a message of the window for the cockpit, Files or Git."""
    try:
        message = json.loads(line)
    except ValueError:
        send({"type": "error", "error": "invalid window message"})
        return
    if isinstance(message, dict) and set(message) == {"panesmith"}:
        cockpit.answer(message["panesmith"])
        return
    kind = message.get("type") if isinstance(message, dict) else None
    if kind == "state":
        cockpit.send_state(force=True)
    elif kind == "start_lead":
        cockpit.start_lead()
    elif kind in files_lib.MESSAGE_TYPES:
        files.post(("message", message))
    elif kind in git_lib.MESSAGE_TYPES:
        git.post(("message", message))
    else:
        send({"type": "error", "error": "invalid window message"})
