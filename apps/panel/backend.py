#!/usr/bin/env python3
"""The backend of the panel window of the Panesmith harness.

Written by dev/bundle.py from harness/, src/panel; change it there. Each module below is loaded as a module of its own."""

import sys
import types

SOURCES = {}

SOURCES['harness.store'] = r'''"""The state of the harness: leads and their tasks, as JSON files.

Everything lives under one folder, `state_dir()`:

- `leads/<id>.json`: a lead, the agent session that plans with the owner.
- `tasks/<id>/task.json`: a task, its phase and the agent session of each role
  that runs or ran last on it (its agent and process, nothing more: the
  harness keeps no metrics, durations or token counts).
- `tasks/<id>/spec.md`: what the task is to do, written by the lead.
- `settings.json`: the settings of the whole harness: `done_days`, how many days a done task still shows in the
  Control panel and the cockpits (`null`: all of them; without the file `DONE_DAYS`).
- `notes/<id>.json`: a note the owner sticks on the board of Notes, with a
  title, a body and a color; sent to a lead, it goes `draft` -> `waiting`
  -> `delivered` -> `resolved`.

A task goes `spec` -> `working` -> `review` -> `done`. Writes are atomic
(a temporary file renamed over the old one) and serialized by a lock on the
state folder, so the windows, the agents and the owner can all use it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

PHASES = ("spec", "working", "review", "done")

# What may follow each phase. `working` also goes back to `spec` when the
# spec was wrong; `review` goes back to `working` with what to fix.
NEXT = {
    "spec": {"working", "done"},
    "working": {"review", "spec", "done"},
    "review": {"working", "done"},
    "done": set(),
}

ROLES = ("lead", "worker", "reviewer")

ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
MAX_TITLE = 200
MAX_NOTE = 2000
MAX_BODY = 20000

# A note of the owner for a lead: `draft` until it is sent, `waiting` until its lead has it, `delivered` while the
# lead works on it, `resolved` when the lead is done with it.
NOTE_STATES = ("draft", "waiting", "delivered", "resolved")
NOTE_COLORS = ("yellow", "pink", "blue", "green", "purple", "orange")
NOTE_ID = re.compile(r"^note-[0-9a-f]{8}$")

DONE_DAYS = 30
MAX_DONE_DAYS = 3650
DAY_MS = 24 * 60 * 60 * 1000


class HarnessError(Exception):
    """A request the harness refuses, with what to do instead."""


def state_dir() -> Path:
    """`$HARNESS_STATE`, else `$XDG_STATE_HOME/panesmith-harness`, else `~/.local/state/panesmith-harness`."""
    if os.environ.get("HARNESS_STATE"):
        return Path(os.environ["HARNESS_STATE"])
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "panesmith-harness"


def now() -> int:
    """Milliseconds since 1970."""
    return int(time.time() * 1000)


def slug(text: str) -> str:
    """A readable id from a title: lower case, words joined by dashes, at most 32 characters."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words)[:32].strip("-") or "task"


def check_title(title: str) -> str:
    title = " ".join(title.split())
    if not title or len(title) > MAX_TITLE:
        raise HarnessError(f"a title has 1 to {MAX_TITLE} characters")
    return title


def check_note(note: str | None) -> str | None:
    if note is None:
        return None
    note = note.strip()
    if len(note) > MAX_NOTE:
        raise HarnessError(f"a note has at most {MAX_NOTE} characters")
    return note or None


def check_done_days(days):
    """A window of done tasks: whole days from 1 to `MAX_DONE_DAYS`, or `None` for all of them."""
    if days is None:
        return None
    if type(days) is not int or not 1 <= days <= MAX_DONE_DAYS:
        raise HarnessError(f"done tasks show for 1 to {MAX_DONE_DAYS} days, or all of them")
    return days


def done_time(task: dict) -> int:
    """When the task was done: its `done_at`, else (done before the harness recorded it) its `updated`."""
    for key in ("done_at", "updated"):
        value = task.get(key)
        if type(value) is int:
            return value
    return 0


def shown_tasks(tasks: list, days, at: int | None = None) -> list:
    """The tasks the windows show: every task not done, and the done ones done within the last `days` days (all of
    them when `days` is `None`)."""
    if days is None:
        return list(tasks)
    since = (now() if at is None else at) - days * DAY_MS
    return [task for task in tasks if task.get("phase") != "done" or done_time(task) >= since]


def check_text(text: str | None, what: str, limit: int = MAX_BODY) -> str:
    """A text of a note (its body, extra description or result): at most `limit` characters, the ends trimmed."""
    if text is None:
        return ""
    if not isinstance(text, str):
        raise HarnessError(f"{what} is a text")
    text = text.strip()
    if len(text) > limit:
        raise HarnessError(f"{what} has at most {limit} characters")
    return text


def check_color(color: str | None) -> str:
    if color is None:
        return NOTE_COLORS[0]
    if color not in NOTE_COLORS:
        raise HarnessError(f"a note's color is one of {', '.join(NOTE_COLORS)}")
    return color


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as error:
        raise HarnessError(f"{path} cannot be read: {error}") from error
    if not isinstance(data, dict):
        raise HarnessError(f"{path} is not a JSON object")
    return data


class Store:
    """The leads and tasks under `root` (default `state_dir()`)."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else state_dir()

    # -- locking -----------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def locked(self):
        """Holds the lock of the state while the block reads and writes."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".lock", "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    # -- leads -------------------------------------------------------------------------------------------------------

    def lead_path(self, lead: str) -> Path:
        if not ID.match(lead):
            raise HarnessError(f"no lead {lead!r}: an id is lower case letters, digits and dashes")
        return self.root / "leads" / f"{lead}.json"

    def lead(self, lead: str) -> dict:
        try:
            return read_json(self.lead_path(lead))
        except FileNotFoundError:
            raise HarnessError(f"no lead {lead} (harness lead list shows them)") from None

    def leads(self) -> list[dict]:
        found = []
        for path in sorted((self.root / "leads").glob("*.json")):
            try:
                found.append(read_json(path))
            except HarnessError:
                continue
        return sorted(found, key=lambda lead: lead.get("created", 0))

    def new_lead(self, name: str, folder: str | None = None) -> dict:
        name = check_title(name)
        with self.locked():
            lead = {
                "id": f"lead-{secrets.token_hex(3)}",
                "name": name,
                "dir": str(Path(folder).expanduser().resolve()) if folder else None,
                "created": now(),
                "layout": None,
                "session": None,
            }
            write_json(self.lead_path(lead["id"]), lead)
        return lead

    def remove_lead(self, lead: str, tasks: str = "keep") -> dict:
        """Removes lead `lead`. Its tasks stay without a lead (`keep`) or go with it (`delete`: the folder of each task
        in the state, never its worktree or branch). `delete` is refused while a task of the lead is in `working` or
        `review`, where a worker or a reviewer may run, and then nothing changes."""
        if tasks not in ("keep", "delete"):
            raise HarnessError("the tasks of a removed lead are kept (keep) or deleted (delete)")
        with self.locked():
            self.lead(lead)
            own = [task for task in self.tasks() if task.get("lead") == lead]
            if tasks == "delete":
                busy = [task["id"] for task in own if task.get("phase") in ("working", "review")]
                if busy:
                    raise HarnessError(
                        f"lead {lead} has tasks a worker or reviewer may work on ({', '.join(busy)}): "
                        "keep its tasks, or remove it when they are done"
                    )
            # Its notes that are not resolved go back to the board, sent to no one.
            for note in self.notes():
                if note.get("lead") == lead and note.get("state") != "resolved":
                    note.update({"state": "draft", "lead": None, "extra": None, "sent": None, "result": None,
                                 "updated": now()})
                    write_json(self.note_path(note["id"]), note)
            for task in own:
                if tasks == "delete":
                    shutil.rmtree(self.task_dir(task["id"]))
                else:
                    task["lead"] = None
                    task["updated"] = now()
                    write_json(self.task_dir(task["id"]) / "task.json", task)
            self.lead_path(lead).unlink()
        return {"lead": lead, "tasks": tasks, "kept": [] if tasks == "delete" else [t["id"] for t in own],
                "deleted": [t["id"] for t in own] if tasks == "delete" else []}

    # -- tasks -------------------------------------------------------------------------------------------------------

    def task_dir(self, task: str) -> Path:
        if not ID.match(task):
            raise HarnessError(f"no task {task!r}: an id is lower case letters, digits and dashes")
        return self.root / "tasks" / task

    def task(self, task: str) -> dict:
        try:
            return read_json(self.task_dir(task) / "task.json")
        except FileNotFoundError:
            raise HarnessError(f"no task {task} (harness task list shows them)") from None

    def tasks(self) -> list[dict]:
        found = []
        for path in sorted((self.root / "tasks").glob("*/task.json")):
            try:
                found.append(read_json(path))
            except HarnessError:
                continue
        return sorted(found, key=lambda task: task.get("created", 0))

    def new_task(self, title: str, lead: str | None = None, repo: str | None = None, base: str | None = None) -> dict:
        title = check_title(title)
        if lead is not None:
            self.lead(lead)
        if repo is not None and not Path(repo).expanduser().is_dir():
            raise HarnessError(f"{repo} is no folder")
        with self.locked():
            stem = slug(title)
            task_id = stem
            number = 2
            while self.task_dir(task_id).exists():
                task_id = f"{stem}-{number}"
                number += 1
            task = {
                "id": task_id,
                "title": title,
                "lead": lead,
                "phase": "spec",
                "repo": str(Path(repo).expanduser().resolve()) if repo else None,
                "base": base,
                "branch": None,
                "worktree": None,
                "note": None,
                "needs_owner": False,
                "created": now(),
                "updated": now(),
                "sessions": {},
            }
            write_json(self.task_dir(task_id) / "task.json", task)
            spec = self.task_dir(task_id) / "spec.md"
            if not spec.exists():
                spec.write_text(f"# {title}\n\n", encoding="utf-8")
        return task

    def update_task(self, task: str, change) -> dict:
        """Changes task `task` with `change(task)` under the lock and saves it."""
        with self.locked():
            record = self.task(task)
            change(record)
            record["updated"] = now()
            write_json(self.task_dir(task) / "task.json", record)
        return record

    def set_phase(self, task: str, phase: str, note: str | None = None) -> dict:
        if phase not in PHASES:
            raise HarnessError(f"a phase is one of {', '.join(PHASES)}")
        note = check_note(note)

        def change(record: dict) -> None:
            current = record.get("phase")
            if phase != current and phase not in NEXT.get(current, set()):
                allowed = ", ".join(sorted(NEXT.get(current, set()))) or "none"
                raise HarnessError(f"task {task} is in {current}; it goes on to {allowed}")
            if phase == "done" and current != "done":
                record["done_at"] = now()
            record["phase"] = phase
            record["note"] = note
            record["needs_owner"] = False

        return self.update_task(task, change)

    def ask_owner(self, task: str, note: str) -> dict:
        """The task waits for the owner, with what to decide."""
        note = check_note(note)
        if not note:
            raise HarnessError("say what the owner is to decide")

        def change(record: dict) -> None:
            record["needs_owner"] = True
            record["note"] = note

        return self.update_task(task, change)

    def set_lead_layout(self, lead: str, layout: str | None) -> dict:
        """The Panesmith layout the lead works in, by its uid."""
        with self.locked():
            record = self.lead(lead)
            record["layout"] = layout
            write_json(self.lead_path(lead), record)
        return record

    def set_session(self, kind: str, ref: str, role: str, session: dict) -> None:
        """The session of `role` that now runs on lead or task `ref`; it replaces the one before."""
        if kind == "lead":
            with self.locked():
                record = self.lead(ref)
                record["session"] = session
                write_json(self.lead_path(ref), record)
        else:
            self.update_task(ref, lambda record: record.setdefault("sessions", {}).__setitem__(role, session))

    # -- settings ----------------------------------------------------------------------------------------------------

    def settings(self) -> dict:
        """The settings of the harness: `done_days`, `DONE_DAYS` when unset or when the file or its value is not one the
        harness writes (the windows go on showing)."""
        try:
            data = read_json(self.root / "settings.json")
        except (FileNotFoundError, HarnessError):
            data = {}
        days = data.get("done_days", DONE_DAYS)
        try:
            days = check_done_days(days)
        except HarnessError:
            days = DONE_DAYS
        return {"done_days": days}

    def set_done_days(self, days) -> dict:
        """How many days a done task still shows (1 to `MAX_DONE_DAYS`), or `None` for all of them."""
        days = check_done_days(days)
        with self.locked():
            path = self.root / "settings.json"
            try:
                data = read_json(path)
            except (FileNotFoundError, HarnessError):
                data = {}
            data["done_days"] = days
            write_json(path, data)
        return self.settings()

    def shown_tasks(self) -> list[dict]:
        """The tasks the windows show (`shown_tasks` with the window of the settings)."""
        return shown_tasks(self.tasks(), self.settings()["done_days"])

    # -- notes -------------------------------------------------------------------------------------------------------

    def note_path(self, note: str) -> Path:
        if not isinstance(note, str) or not NOTE_ID.match(note):
            raise HarnessError(f"no note {note!r}: an id is note- and 8 hex digits")
        return self.root / "notes" / f"{note}.json"

    def note(self, note: str) -> dict:
        try:
            return read_json(self.note_path(note))
        except FileNotFoundError:
            raise HarnessError(f"no note {note} (harness note list shows them)") from None

    def notes(self, lead: str | None = None) -> list[dict]:
        """The notes, the oldest first; with `lead`, only those sent to it."""
        found = []
        for path in sorted((self.root / "notes").glob("note-*.json")):
            try:
                note = read_json(path)
            except HarnessError:
                continue
            if lead is None or note.get("lead") == lead:
                found.append(note)
        return sorted(found, key=lambda note: (note.get("created", 0), note.get("id", "")))

    def new_note(self, title: str, body: str | None = None, color: str | None = None) -> dict:
        title = check_title(title)
        body = check_text(body, "a note's body")
        color = check_color(color)
        with self.locked():
            note_id = f"note-{secrets.token_hex(4)}"
            while self.note_path(note_id).exists():
                note_id = f"note-{secrets.token_hex(4)}"
            stamp = now()
            note = {"id": note_id, "title": title, "body": body, "color": color, "state": "draft",
                    "lead": None, "extra": None, "sent": None, "result": None, "created": stamp, "updated": stamp}
            write_json(self.note_path(note_id), note)
        return note

    def change_note(self, note: str, change) -> dict:
        """Changes note `note` with `change(note)` under the lock and saves it."""
        with self.locked():
            record = self.note(note)
            change(record)
            record["updated"] = now()
            write_json(self.note_path(note), record)
        return record

    def update_note(self, note: str, title: str | None = None, body: str | None = None,
                    color: str | None = None) -> dict:
        """A new title, body or color; what is `None` stays."""
        fields = {}
        if title is not None:
            fields["title"] = check_title(title)
        if body is not None:
            fields["body"] = check_text(body, "a note's body")
        if color is not None:
            fields["color"] = check_color(color)
        return self.change_note(note, lambda record: record.update(fields))

    def remove_note(self, note: str) -> None:
        with self.locked():
            self.note(note)
            self.note_path(note).unlink()

    def send_note(self, note: str, lead: str, extra: str | None = None) -> dict:
        """Sends note `note` to lead `lead`, with an extra description: it waits until the lead has it. A note sent
        before goes to `lead` instead, anew."""
        extra = check_text(extra, "the extra description") or None
        self.lead(lead)

        def change(record: dict) -> None:
            record.update({"state": "waiting", "lead": lead, "extra": extra, "sent": now(), "result": None})

        return self.change_note(note, change)

    def deliver_notes(self, lead: str) -> list[dict]:
        """The notes that wait for lead `lead`, from now `delivered`."""
        self.lead(lead)
        delivered = []
        with self.locked():
            for note in self.notes(lead):
                if note.get("state") == "waiting":
                    note["state"] = "delivered"
                    note["updated"] = now()
                    write_json(self.note_path(note["id"]), note)
                    delivered.append(note)
        return delivered

    def resolve_note(self, note: str, result: str | None = None) -> dict:
        """The lead is done with note `note`, with what came of it."""
        result = check_text(result, "a note's result", MAX_NOTE) or None

        def change(record: dict) -> None:
            if not record.get("lead") or record.get("state") == "draft":
                raise HarnessError(f"note {note} was sent to no lead")
            record["state"] = "resolved"
            record["result"] = result

        return self.change_note(note, change)

    def status(self) -> dict:
        """Everything the windows show."""
        return {"leads": self.leads(), "tasks": self.tasks(), "phases": list(PHASES)}
'''

SOURCES['harness.sessions'] = r'''"""The agent sessions of the harness, as the cockpit shows them: read only, from what the agent writes.

`harness run` replaces itself with the agent, so the process the harness recorded for a role is the agent's. For
Claude Code its registry, `~/.claude/sessions/<pid>.json`, gives the session of that process; the files of the
session give its subagents and workflows:

- the transcript `~/.claude/projects/<project>/<session>.jsonl`;
- its subagents `<project>/<session>/subagents/agent-<id>.jsonl` with `agent-<id>.meta.json` (`agentType`,
  `description`, `parentAgentId`, `finished`);
- its workflow runs: agents in `<project>/<session>/subagents/workflows/<run>/` with a `journal.jsonl`, and the record
  of a finished run in `<project>/<session>/workflows/<run>.json` (`status`, `workflowName`).

A subagent runs while the session works, its meta has no `finished: true` and its transcript changed in the last
`ACTIVE_S` seconds. A workflow runs while the session lives and the run has no record; its agent runs while the run
runs and its journal has `started` and no `result` for it. Nothing is counted: no tokens, no durations.
"""

from __future__ import annotations

import glob
import json
import os
import subprocess
import time
from pathlib import Path

ACTIVE_S = 120  # a subagent whose transcript did not change for longer has ended
STATES = {"busy": "working", "working": "working", "idle": "idle", "shell": "idle"}


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def read_json(path):
    """The object in a JSON file, or `None` when it is missing, unreadable or no object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_jsonl(path):
    """The objects of a JSON Lines file; unreadable lines (a line being written) are skipped."""
    found = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    found.append(item)
    except OSError:
        pass
    return found


def alive(pid):
    """Process `pid` runs."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def parents():
    """`{pid: parent pid}` of every process, from `ps` (Linux and macOS)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in out.decode("ascii", "replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = int(fields[1])
    return table


def under(pid, ancestor, table):
    """`pid` is `ancestor` or runs under it."""
    seen = set()
    while pid and pid not in seen:
        if pid == ancestor:
            return True
        seen.add(pid)
        pid = table.get(pid)
    return False


def registry():
    """Claude Code's registry of live sessions: `{pid: entry}`."""
    found = {}
    for path in sorted(glob.glob(str(claude_dir() / "sessions" / "*.json"))):
        entry = read_json(path)
        if entry and isinstance(entry.get("sessionId"), str) and type(entry.get("pid")) is int and alive(entry["pid"]):
            found[entry["pid"]] = entry
    return found


def session_state(entry):
    """`(state, waiting)` of a live session: `working`, `waiting` (for the user, e.g. a permission) or `idle`."""
    waiting = entry.get("waitingFor")
    if isinstance(waiting, str) and waiting:
        return "waiting", waiting
    return STATES.get(entry.get("status"), "idle"), None


def transcript(session):
    """The transcript of a session, or `None` before Claude Code wrote it."""
    found = sorted(glob.glob(str(claude_dir() / "projects" / "*" / f"{glob.escape(session)}.jsonl")))
    return Path(found[0]) if found else None


def transcript_of(short):
    """The transcript of the session whose id starts with `short`."""
    found = sorted(glob.glob(str(claude_dir() / "projects" / "*" / f"{glob.escape(short)}*.jsonl")))
    return Path(found[0]) if found else None


def agent_id(path):
    return path.stem.removeprefix("agent-")


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


class Sessions:
    """The sessions the harness recorded, with their state and agents. It remembers the last session of each
    recorded process, so a session that ended still shows, `ended`."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.known = {}  # pid -> the last session seen for it: {"id", "name", "cwd"}

    def background(self, recorded, live):
        """A background session `{"role", "agent", "session": short id}`: live while the registry has it, else
        working while its transcript changes, else ended."""
        short = recorded.get("session")
        if not isinstance(short, str) or not short:
            return None
        entry = next((e for e in live.values() if e["sessionId"].startswith(short)), None)
        path = transcript_of(short)
        if entry is not None:
            state, waiting = session_state(entry)
            session_id = entry["sessionId"]
        else:
            session_id = path.stem if path is not None else short
            changed = mtime(path) if path is not None else None
            state = "working" if changed is not None and self.clock() - changed < ACTIVE_S else "ended"
            waiting = None
        return {"id": session_id, "name": None, "cwd": None, "role": recorded.get("role"), "pid": None,
                "short": short, "background": True, "state": state, "waiting": waiting,
                "agents": self.agents(session_id, state)}

    def session(self, recorded, live):
        """The session of a recorded role: `{"role", "agent", "pid"}` in a terminal, or `{"role", "agent",
        "session"}` in the background; `None` when none was seen for it yet."""
        if not isinstance(recorded, dict) or recorded.get("agent") != "claude":
            return None
        if recorded.get("background"):
            return self.background(recorded, live)
        pid = recorded.get("pid")
        entry = live.get(pid)
        if entry is not None:
            state, waiting = session_state(entry)
            seen = {"id": entry["sessionId"], "name": entry.get("name") if isinstance(entry.get("name"), str) else None,
                    "cwd": entry.get("cwd") if isinstance(entry.get("cwd"), str) else None}
            self.known[pid] = seen
        elif pid in self.known:
            seen, state, waiting = self.known[pid], "ended", None
        else:
            return None
        return {**seen, "role": recorded.get("role"), "pid": pid, "state": state, "waiting": waiting,
                "agents": self.agents(seen["id"], state)}

    def agents(self, session, state):
        path = transcript(session)
        if path is None:
            return []
        folder = path.with_suffix("")
        return self.subagents(session, folder, state == "working") + self.workflows(session, folder, state != "ended")

    def subagents(self, session, folder, working):
        known = {agent_id(path) for path in (folder / "subagents").glob("agent-*.jsonl")}
        nodes = []
        for path in sorted((folder / "subagents").glob("agent-*.jsonl"), key=lambda p: (mtime(p) or 0, p.name)):
            meta = read_json(path.with_suffix(".meta.json")) or {}
            parent = meta.get("parentAgentId")
            age = self.clock() - (mtime(path) or 0)
            running = working and meta.get("finished") is not True and age < ACTIVE_S
            nodes.append({"id": agent_id(path), "kind": "subagent", "type": meta.get("agentType"),
                          "label": meta.get("description") or meta.get("agentType") or agent_id(path),
                          "parent": parent if parent in known else session, "state": "running" if running else "ended"})
        return nodes

    def workflows(self, session, folder, live):
        runs = {}
        for run in (folder / "subagents" / "workflows").glob("*/"):
            runs.setdefault(run.name, None)
        for record in (folder / "workflows").glob("*.json"):
            runs[record.stem] = read_json(record)
        nodes = []
        for run, record in sorted(runs.items(), key=lambda item: mtime(folder / "subagents" / "workflows" / item[0]) or 0):
            journal = read_jsonl(folder / "subagents" / "workflows" / run / "journal.jsonl")
            name = (record or {}).get("workflowName") or next(
                (str(item.get("phase")).removeprefix("▸ ") for item in journal
                 if item.get("type") == "started" and item.get("phase")), None)
            if record is not None:
                state = (record.get("result") or {}).get("status") if isinstance(record.get("result"), dict) else None
                state = state or record.get("status") or "done"
            else:
                state = "running" if live else "incomplete"
            nodes.append({"id": f"run:{run}", "kind": "workflow", "type": None, "label": name or run,
                          "parent": session, "state": state})
            started = {item.get("agentId") for item in journal if item.get("type") == "started"}
            finished = {item.get("agentId") for item in journal if item.get("type") == "result"}
            for path in sorted((folder / "subagents" / "workflows" / run).glob("agent-*.jsonl")):
                meta = read_json(path.with_suffix(".meta.json")) or {}
                identifier = agent_id(path)
                running = (state == "running" and meta.get("finished") is not True
                           and identifier in started and identifier not in finished)
                nodes.append({"id": identifier, "kind": "subagent", "type": meta.get("agentType"),
                              "label": meta.get("description") or meta.get("agentType") or identifier,
                              "parent": f"run:{run}", "state": "running" if running else "ended"})
        return nodes

    def forget(self, pids):
        """Forgets the processes not in `pids`, so the memory does not grow."""
        self.known = {pid: seen for pid, seen in self.known.items() if pid in pids}
'''

SOURCES['panel.main'] = r'''"""The backend of the control panel of the harness: the tasks of all leads by phase, and the actions on them.

Every `TICK_S` seconds the backend asks Panesmith for the terminals; with the answer it reads the leads and tasks of
the harness's state and the agent session of each recorded role, and sends `state` when it changed.

From the window:
- `state`: answers `state`;
- `new_lead` (`name`, `dir`): a new lead and its layout: a terminal that runs `harness run lead <lead>` and its
  cockpit (`lead-cockpit`); the layout shows;
- `open_lead` (`lead`): shows the lead's layout, or opens it anew when it is gone;
- `remove_lead` (`lead`, `tasks`: `keep` or `delete`): removes the lead (`Store.remove_lead`); its layout stays;
- the workers and reviewers work in the background and start by themselves when their task moves on
  (`harness.background`): the owner talks only to the lead;
- `show` (`task`, `role`): shows the terminal the role's session runs in;
- `set_done_days` (`days`: 1 to 3650, or `null` for all): how long a done task still shows, here and in the cockpits
  (`Store.set_done_days`).

To the window: `state` (`leads`, each with `tasks` and `open`: how many tasks it has and how many of them are not done,
all of them, also the done ones outside the window; `tasks`: the tasks not done and the done ones within the window, a done one with its
`done_at`; `settings`: `done_days`; `error`), `result` (`action`, `ok`, `error`), `error` (`error`).

Panesmith hears `{"panesmith": {"id", "op", ...}}` (`terminals`, `layouts`, `open-layout`, `show-layout`, `run`,
`show`) and answers `{"panesmith": {"id", "ok", ...}}` on stdin. One action runs at a time: a flow is a generator
whose every `yield` is a request to Panesmith and whose `return` is the error or `None`.
"""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time

from harness import sessions as sessions_lib
from harness.store import HarnessError, Store, done_time, shown_tasks

TICK_S = 2.0
TIMEOUT_S = 30.0
MAX_MESSAGE = 1_000_000
ROLES = ("worker", "reviewer")
LEAD_NAME = re.compile(r"^\S.{0,23}$")
TERMINAL = re.compile(r"[^a-z0-9-]+")


def terminal_name(role, task):
    """A terminal's name: lower case letters, digits and dashes."""
    return TERMINAL.sub("-", f"{role}-{task}".lower()).strip("-")[:40]


def lead_tiles(lead):
    """The layout of a lead: its terminal on the left (a bit over a third), its cockpit on the right."""
    # Named by the lead's id: Panesmith keeps the names of terminals unique, so the terminals of two leads differ.
    terminal = {"terminal": {"name": lead["id"], "dir": lead.get("dir"), "run": "lead", "args": {"lead": lead["id"]}}}
    cockpit = {"window": {"app": "lead-cockpit", "params": {"lead": lead["id"]}, "title": f"{lead['name']} · cockpit"}}
    if not lead.get("dir"):
        del terminal["terminal"]["dir"]
    return {"row": [{"share": 0.36, **terminal}, {"share": 0.64, **cockpit}]}


class Panel:
    def __init__(self, send, store=None, sessions=None, clock=time.monotonic):
        self.send = send
        self.store = store or Store()
        self.sessions = sessions or sessions_lib.Sessions()
        self.clock = clock
        self.requests = 0
        self.asked = None  # the id of the `terminals` request that waits for its answer
        self.terminals = []
        self.operation = None  # {"flow", "action", "request", "deadline"}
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

    def build(self):
        live = sessions_lib.registry()
        table = sessions_lib.parents()
        shells = [(item.get("id"), item.get("shell")) for item in self.terminals if type(item.get("shell")) is int]

        def terminal_of(pid):
            return next((terminal for terminal, shell in shells if sessions_lib.under(pid, shell, table)), None)

        status = self.store.status()
        settings = self.store.settings()
        names = {lead["id"]: lead["name"] for lead in status["leads"]}
        pids = set()
        tasks = []
        for task in shown_tasks(status["tasks"], settings["done_days"]):
            recorded = task.get("sessions") if isinstance(task.get("sessions"), dict) else {}
            roles = {}
            for role in ROLES:
                session = self.sessions.session(recorded.get(role), live)
                if isinstance(recorded.get(role), dict):
                    pids.add(recorded[role].get("pid"))
                if session is not None:
                    roles[role] = {"state": session["state"], "waiting": session["waiting"],
                                   "background": session.get("background") is True,
                                   "terminal": terminal_of(session["pid"]) if session["state"] != "ended" else None}
            tasks.append({key: task.get(key) for key in ("id", "title", "phase", "note", "needs_owner", "lead", "branch")}
                         | {"lead_name": names.get(task.get("lead")), "roles": roles,
                            "done_at": done_time(task) if task.get("phase") == "done" else None})
        self.sessions.forget(pids)
        # The counts of every task of a lead, the hidden done ones too: removing a lead with `tasks: delete` deletes them.
        counts = {}
        for task in status["tasks"]:
            count = counts.setdefault(task.get("lead"), {"tasks": 0, "open": 0})
            count["tasks"] += 1
            count["open"] += task.get("phase") != "done"
        leads = [{key: lead.get(key) for key in ("id", "name", "dir", "layout")}
                 | counts.get(lead["id"], {"tasks": 0, "open": 0}) for lead in status["leads"]]
        return {"type": "state", "leads": leads, "tasks": tasks, "settings": settings, "error": None}

    def send_state(self, force=False):
        try:
            message = self.build()
        except HarnessError as failure:
            message = {"type": "state", "leads": [], "tasks": [], "settings": None, "error": str(failure)}
        if not force and message == self.last:
            return
        self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self.send({"type": "error", "error": "The tasks are too many to show."})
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
        elif kind == "new_lead":
            self.start_operation(kind, self.new_lead_flow(message.get("name"), message.get("dir")))
        elif kind == "open_lead":
            self.start_operation(kind, self.open_lead_flow(message.get("lead")))
        elif kind == "remove_lead":
            self.start_operation(kind, self.remove_lead_flow(message.get("lead"), message.get("tasks", "keep")))
        elif kind == "show":
            self.start_operation(kind, self.show_flow(message.get("task"), message.get("role")))
        elif kind == "set_done_days":
            self.set_done_days(message)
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
        if operation is None or body.get("id") != operation["request"]:
            return
        self.advance(body)

    def set_done_days(self, message):
        """How long a done task still shows: saved at once (it asks Panesmith nothing), then the new `state`."""
        error = None
        if "days" not in message:
            error = "days is a number of days, or null for all"
        else:
            try:
                self.store.set_done_days(message["days"])
            except HarnessError as failure:
                error = str(failure)
        self.send({"type": "result", "action": "set_done_days", "ok": error is None, "error": error})
        self.send_state(force=True)

    # -- actions -----------------------------------------------------------------------------------------------------

    def start_operation(self, action, flow):
        if self.operation is not None:
            flow.close()
            self.send({"type": "result", "action": action, "ok": False, "error": "another action is still running"})
            return
        self.operation = {"flow": flow, "action": action, "request": None, "deadline": None}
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
        self.send({"type": "result", "action": operation["action"], "ok": error is None, "error": error})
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

    def open_layout(self, lead):
        opened = yield {"op": "open-layout", "name": lead["name"], "tiles": lead_tiles(lead), "show": True}
        if not opened.get("ok"):
            return self.refusal(opened)
        if isinstance(opened.get("layout"), str):
            self.store.set_lead_layout(lead["id"], opened["layout"])
        return None

    def new_lead_flow(self, name, folder):
        if not isinstance(name, str) or not LEAD_NAME.match(name.strip()):
            return "a lead's name has 1 to 24 characters"
        if folder is not None and not isinstance(folder, str):
            return "the folder is a path"
        lead = self.store.new_lead(name.strip(), folder or None)
        return (yield from self.open_layout(lead))

    def open_lead_flow(self, lead_id):
        if not isinstance(lead_id, str):
            return "lead is the id of a lead"
        lead = self.store.lead(lead_id)
        if lead.get("layout"):
            listing = yield {"op": "layouts"}
            if not listing.get("ok"):
                return self.refusal(listing)
            if any(isinstance(item, dict) and item.get("uid") == lead["layout"] for item in listing.get("layouts") or []):
                shown = yield {"op": "show-layout", "layout": lead["layout"]}
                return None if shown.get("ok") else self.refusal(shown)
        return (yield from self.open_layout(lead))

    def remove_lead_flow(self, lead_id, tasks):
        if not isinstance(lead_id, str):
            return "lead is the id of a lead"
        if tasks not in ("keep", "delete"):
            return "the tasks of a removed lead are kept (keep) or deleted (delete)"
        self.store.remove_lead(lead_id, tasks)
        return None
        yield  # a flow, though it asks Panesmith nothing

    def show_flow(self, task_id, role):
        if role not in ROLES or not isinstance(task_id, str):
            return "show a worker or a reviewer of a task"
        task = next((item for item in (self.last or {}).get("tasks", []) if item.get("id") == task_id), None)
        terminal = ((task or {}).get("roles", {}).get(role) or {}).get("terminal")
        if terminal is None:
            return f"the {role} of {task_id} runs in no terminal"
        shown = yield {"op": "show", "terminal": terminal}
        return None if shown.get("ok") else self.refusal(shown)


def main(argv, script):
    send_lock = threading.Lock()

    def send(message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with send_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    panel = Panel(send)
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
                    panel.handle(json.loads(line))
                except ValueError:
                    send({"type": "error", "error": "invalid window message"})
            if time.monotonic() >= next_tick:
                panel.tick()
                next_tick = time.monotonic() + TICK_S
    except BrokenPipeError:
        return 0
'''


def load():
    for name, source in SOURCES.items():
        package_name, _, module_name = name.partition(".")
        package = sys.modules.get(package_name)
        if package is None:
            package = types.ModuleType(package_name)
            package.__path__ = []
            sys.modules[package_name] = package
        module = types.ModuleType(name)
        module.__file__ = __file__
        sys.modules[name] = module
        setattr(package, module_name, module)
        exec(compile(source, name.replace(".", "/") + ".py", "exec"), module.__dict__)


if __name__ == "__main__":
    load()
    sys.exit(sys.modules['panel.main'].main(sys.argv, __file__))
