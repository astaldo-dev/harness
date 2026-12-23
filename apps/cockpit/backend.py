#!/usr/bin/env python3
"""The backend of the cockpit window of the Panesmith harness.

Written by dev/bundle.py from src/cockpit, harness/; change it there. Each module below is loaded as a module of its own."""

import sys
import types

SOURCES = {}
ROLES = {}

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
- `waits/<lead>.lock`: locked (shared) while `harness note wait` waits for the
  notes of the lead, so the lead's Stop hook knows whether it runs.
- `running/<lead or task>.<role>.lock`: locked (shared) by the harness while it runs a role of an agent it stays the parent of
  (Codex CLI), so the windows know whether that session still runs.

A lead has its `agent` (`claude`, `codex`; without one the default, `harness.agents.default_name`); its tasks run in
the same agent. A task has `start`, the role to start on it, while one who may not start it (a role of an agent that
runs in a sandbox) asked for it: whoever of the harness runs outside starts it (`harness.background.serve`).

A task goes `spec` -> `working` -> `delivery` -> `done`. In `delivery` its reviewer checks the change: it sends the
task back to `working` with what to fix, or approves it (`approved`), and then the task waits for the owner, who
closes it (`done`) or asks for another iteration (`working` again, the same worktree and branch). A done task is
opened again only by `reopen`. Each turn of the worker is an iteration (`iteration`, from 1); `note_from` says who
sent the task back to `working` with its note (`reviewer` or `owner`), `request` what that iteration is to do. A
task saved in `review`, the old name of `delivery`, reads as `delivery`.

Each time the reviewer sends the task back is a round (`rounds`: the `iteration` it checked, the `note` of what to fix,
its `verdict` and `why`). The worker has at most `MAX_ITERATIONS` iterations in a series (`series`: how many it had),
which the lead or the owner starts by sending the task to `working` (also `reopen`). When the reviewer sends it back
after the last of them, or says that the work goes in circles (`circles`), the task is `stopped`: it stays in
`delivery`, not approved, and waits for its lead.

Writes are atomic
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

PHASES = ("spec", "working", "delivery", "done")

# What may follow each phase. `working` also goes back to `spec` when the
# spec was wrong; `delivery` goes back to `working` with what to fix or what
# the owner wants more. A done task goes on only by `Store.reopen`.
NEXT = {
    "spec": {"working", "done"},
    "working": {"delivery", "spec", "done"},
    "delivery": {"working", "done"},
    "done": set(),
}

# The old names of phases: a task saved in one reads as the new one.
OLD_PHASES = {"review": "delivery"}
# Who sends a task back to `working` with a note.
NOTE_FROM = ("reviewer", "owner")

# How many iterations a worker has in one series before the task waits for its lead.
MAX_ITERATIONS = 5
# What a reviewer says of the work when it sends the task back: it comes closer to the spec, or goes in circles.
VERDICTS = ("converges", "circles")

ROLES = ("lead", "worker", "reviewer")

ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
MAX_TITLE = 200
# A lead names its layout in Panesmith, and a layout's name has at most this many characters.
MAX_LEAD_NAME = 24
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


def check_lead_name(name: str) -> str:
    name = " ".join(name.split())
    if not name or len(name) > MAX_LEAD_NAME:
        raise HarnessError(f"a lead's name has 1 to {MAX_LEAD_NAME} characters")
    return name


def check_note(note: str | None) -> str | None:
    if note is None:
        return None
    note = note.strip()
    if len(note) > MAX_NOTE:
        raise HarnessError(f"a note has at most {MAX_NOTE} characters")
    return note or None


def iteration_of(task: dict) -> int:
    """The iteration of the task's worker: 1 for a task saved before the harness counted them."""
    value = task.get("iteration")
    return value if type(value) is int and value > 0 else 1


def series_of(task: dict) -> int:
    """How many iterations the worker had in this series: 1 for a task saved before the harness counted them."""
    value = task.get("series")
    return value if type(value) is int and value > 0 else 1


def rounds_of(task: dict) -> list:
    """Each time the reviewer sent the task back, the oldest first: none for a task saved before the harness kept
    them."""
    rounds = task.get("rounds")
    return [item for item in rounds if isinstance(item, dict)] if isinstance(rounds, list) else []


def stopped(task: dict) -> bool:
    """Whether the reviewer sent the task back and its worker did not start: it waits in `delivery` for its lead."""
    rounds = rounds_of(task)
    return (task.get("phase") == "delivery" and task.get("needs_owner") is True and task.get("approved") is not True
            and bool(rounds) and rounds[-1].get("iteration") == iteration_of(task))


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


def phase_name(phase):
    """A phase by its name now: `review` is `delivery`."""
    return OLD_PHASES.get(phase, phase)


def read_task(path: Path) -> dict:
    """A task as the harness has it now: one saved in an old phase is in its new one (saved so on the next write)."""
    task = read_json(path)
    if task.get("phase") in OLD_PHASES:
        task["phase"] = OLD_PHASES[task["phase"]]
    return task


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

    def new_lead(self, name: str, folder: str | None = None, agent: str | None = None) -> dict:
        """A new lead; `agent` is the agent it and its tasks run in (`None`: the default one)."""
        name = check_lead_name(name)
        if agent is not None and not ID.match(agent):
            raise HarnessError(f"no agent {agent!r}")
        with self.locked():
            lead = {
                "id": f"lead-{secrets.token_hex(3)}",
                "name": name,
                "dir": str(Path(folder).expanduser().resolve()) if folder else None,
                "agent": agent,
                "created": now(),
                "layout": None,
                "session": None,
            }
            write_json(self.lead_path(lead["id"]), lead)
        return lead

    def remove_lead(self, lead: str, tasks: str = "keep") -> dict:
        """Removes lead `lead`. Its tasks stay without a lead (`keep`) or go with it (`delete`: the folder of each task
        in the state and its snapshot, never its worktree or branch). `delete` is refused while a task of the lead is in `working` or
        `delivery`, where a worker or a reviewer may run, and then nothing changes."""
        if tasks not in ("keep", "delete"):
            raise HarnessError("the tasks of a removed lead are kept (keep) or deleted (delete)")
        with self.locked():
            self.lead(lead)
            own = [task for task in self.tasks() if task.get("lead") == lead]
            if tasks == "delete":
                busy = [task["id"] for task in own if task.get("phase") in ("working", "delivery")]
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
                    # What the task kept of a folder that is no repository (`harness.tasks.take_snapshot`).
                    shutil.rmtree(self.root / "snapshots" / task["id"], ignore_errors=True)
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
            return read_task(self.task_dir(task) / "task.json")
        except FileNotFoundError:
            raise HarnessError(f"no task {task} (harness task list shows them)") from None

    def tasks(self) -> list[dict]:
        found = []
        for path in sorted((self.root / "tasks").glob("*/task.json")):
            try:
                found.append(read_task(path))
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

    def set_phase(self, task: str, phase: str, note: str | None = None, note_from: str | None = None,
                  verdict: str | None = None, why: str | None = None) -> dict:
        """Moves task `task` to `phase` with `note`. Into `working` it is an iteration: the first one from `spec`, a
        new one from `delivery`, sent back by `note_from` (`reviewer` or `owner`, the owner when not said) with `note`,
        what that iteration is to do. Any move takes the approval of the reviewer and the question for the owner.

        What the reviewer sends back is kept (`rounds`) with its `verdict` (one of `VERDICTS`) and `why`. After the last
        iteration of the series, or with `circles`, the task does not move: it is `stopped`."""
        phase = phase_name(phase)
        if phase not in PHASES:
            raise HarnessError(f"a phase is one of {', '.join(PHASES)}")
        if note_from is not None and note_from not in NOTE_FROM:
            raise HarnessError(f"a note is from one of {', '.join(NOTE_FROM)}")
        if verdict is not None and verdict not in VERDICTS:
            raise HarnessError(f"a verdict is one of {', '.join(VERDICTS)}")
        note = check_note(note)
        why = check_text(why, "why", MAX_NOTE) or None

        def change(record: dict) -> None:
            current = record.get("phase")
            if current == "done" and phase != "done":
                raise HarnessError(f"task {task} is done; harness task reopen {task} --note \"<what to do>\" opens it "
                                   "again")
            record.pop("start", None)  # a role asked for in the phase before is not started any more
            if phase != current and phase not in NEXT.get(current, set()):
                allowed = ", ".join(sorted(NEXT.get(current, set()))) or "none"
                raise HarnessError(f"task {task} is in {current}; it goes on to {allowed}")
            if phase == "working" and current == "delivery" and note_from == "reviewer":
                if stopped(record):
                    raise HarnessError(f"task {task} was sent back already and waits for its lead")
                record["rounds"] = [*rounds_of(record), {"iteration": iteration_of(record), "note": note,
                                                         "verdict": verdict, "why": why}]
                last = series_of(record) >= MAX_ITERATIONS
                if last or verdict == "circles":
                    said = ["The work goes in circles."] if verdict == "circles" else []
                    if last:
                        said.append(f"The worker reached the limit of {MAX_ITERATIONS} iterations.")
                    if why:
                        said.append(f"Why: {why}")
                    if note:
                        said.append(f"Still to fix: {note}")
                    record.update({"note": "\n".join(said), "needs_owner": True, "approved": False})
                    return
                record["series"] = series_of(record) + 1
            elif phase == "working" and current != "working" and note_from != "reviewer":
                record["series"] = 1
            if phase == "done" and current != "done":
                record["done_at"] = now()
            if phase == "working":
                if current == "delivery":
                    record["iteration"] = iteration_of(record) + 1
                    record["request"] = note
                    record["note_from"] = note_from or "owner"
                elif not record.get("iteration"):
                    record["iteration"] = 1
                if current == "working" and note:
                    # An answer to the worker's question.
                    record["note_from"] = note_from or "owner"
            record["phase"] = phase
            record["note"] = note
            record["needs_owner"] = False
            record["approved"] = False
            record.pop("reopened", None)

        return self.update_task(task, change)

    def approve(self, task: str, note: str | None = None) -> dict:
        """The reviewer found the change of task `task` (in `delivery`) right: it waits for the owner, who closes it or
        asks for another iteration. `note`: what the reviewer checked."""
        note = check_note(note)
        text = f"Reviewed: {note} Done, or another iteration?" if note else "Reviewed. Done, or another iteration?"
        if len(text) > MAX_NOTE:
            raise HarnessError(f"a note has at most {MAX_NOTE - len('Reviewed:  Done, or another iteration?')} characters")

        def change(record: dict) -> None:
            if record.get("phase") != "delivery":
                raise HarnessError(f"task {task} is in {record.get('phase')}; only a task in delivery is approved")
            record["approved"] = True
            record["needs_owner"] = True
            record["note"] = text

        return self.update_task(task, change)

    def reopen(self, task: str, note: str, base: str | None = None) -> dict:
        """Done task `task` goes back to `working` as a new iteration, with what the owner wants (`note`); `base`, when
        given, is its new base."""
        note = check_note(note)
        if not note:
            raise HarnessError("say what the reopened task is to do: --note")

        def change(record: dict) -> None:
            if record.get("phase") != "done":
                raise HarnessError(f"task {task} is in {record.get('phase')}; only a done task is reopened")
            record["phase"] = "working"
            record["iteration"] = iteration_of(record) + 1
            record["series"] = 1
            record["note"] = note
            record["request"] = note
            record["note_from"] = "owner"
            record["needs_owner"] = False
            record["approved"] = False
            record["reopened"] = True
            record.pop("done_at", None)
            if base is not None:
                record["base"] = base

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

    def update_session(self, kind: str, ref: str, role: str, change: dict) -> None:
        """Adds `change` to the session of `role` on lead or task `ref`, when it has one."""
        if kind == "lead":
            with self.locked():
                record = self.lead(ref)
                if isinstance(record.get("session"), dict):
                    record["session"].update(change)
                    write_json(self.lead_path(ref), record)
        else:
            def merge(record: dict) -> None:
                session = (record.get("sessions") or {}).get(role)
                if isinstance(session, dict):
                    session.update(change)

            self.update_task(ref, merge)

    def running_path(self, ref: str, role: str) -> Path:
        if not ID.match(ref) or role not in ROLES:
            raise HarnessError(f"no session of {role!r} on {ref!r}")
        return self.root / "running" / f"{ref}.{role}.lock"

    @contextlib.contextmanager
    def running(self, ref: str, role: str):
        """Holds, while the block runs, the mark that the session of `role` on lead or task `ref` runs (a shared lock
        on `running/<ref>.<role>.lock`, which ends with the process however it ends); the path of the mark."""
        path = self.running_path(ref, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            yield path

    # -- starting a role for one who may not ----------------------------------------------------------------------------

    def ask_start(self, task: str, role: str) -> dict:
        """Asks for `role` to be started on task `task` by whoever of the harness runs outside a sandbox."""
        return self.update_task(task, lambda record: record.__setitem__("start", role))

    def claim_starts(self) -> list[tuple[str, str]]:
        """The roles asked to be started, each `(task, role)`, taken: no one else gets them."""
        claimed = []
        with self.locked():
            for path in sorted((self.root / "tasks").glob("*/task.json")):
                try:
                    record = read_task(path)
                except HarnessError:
                    continue
                role = record.pop("start", None)
                if role is None:
                    continue
                write_json(path, record)
                if role in ROLES and isinstance(record.get("id"), str):
                    claimed.append((record["id"], role))
        return claimed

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

    def waiting_notes(self, lead: str) -> list[dict]:
        """The notes that wait for lead `lead`, read only: they stay `waiting`."""
        self.lead(lead)
        return [note for note in self.notes(lead) if note.get("state") == "waiting"]

    def wait_path(self, lead: str) -> Path:
        self.lead(lead)
        return self.root / "waits" / f"{lead}.lock"

    @contextlib.contextmanager
    def waiting_for_notes(self, lead: str):
        """Holds, while the block runs, the mark that someone waits for the notes of lead `lead` (`harness note
        wait`): a shared lock on `waits/<lead>.lock`, which ends with the process however it ends."""
        path = self.wait_path(lead)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            yield

    def someone_waits(self, lead: str) -> bool:
        """Whether a process waits for the notes of lead `lead` now (it holds the mark of `waiting_for_notes`)."""
        path = self.wait_path(lead)
        if not path.exists():
            return False
        with open(path, "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False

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

A role in Codex CLI the harness runs itself, as the parent of the agent: its recorded session has the mark the harness
holds while it runs (`mark`, a file locked for as long as that process lives), and what the hooks of the plugin noted
of it: its id (`session`) and whether it works (`turn`). In a terminal it is `working` or `idle` by `turn` (`idle`
without the hooks, which the owner trusts in Codex first); in the background it works until it ends.

Codex CLI keeps each thread of a session as a rollout, `<codex>/sessions/<year>/<month>/<day>/rollout-<time>-<thread>
.jsonl`: the session's own thread and one per subagent it or its subagents spawned. The first line of a rollout,
`session_meta`, names its thread (`id`), its session (`session_id`, the thread the session started as), the thread
that spawned it (`parent_thread_id`) and what it was spawned as (`agent_path`, e.g. `/root/checks/inner`, and
`agent_role`); its `event_msg` lines `task_started`, `task_complete` and `turn_aborted` say whether it works. A
subagent runs while its session runs and its last such line is `task_started` (Codex CLI 0.177.4).
"""

from __future__ import annotations

import bisect
import fcntl
import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path

ACTIVE_S = 120  # a subagent whose transcript did not change for longer has ended
FRESH_S = 1.0  # how long the index of the transcripts goes without looking at the folders again
RACY_NS = 2_000_000_000  # a folder changed this recently is listed again: its time may not show a change just after
HEAD_BYTES = 4096  # where the first line of a rollout names its session, before the long texts it carries
SESSION_OF = re.compile(rb'"session_id"\s*:\s*"([^"]*)"')
TURNS = {"task_started": True, "task_complete": False, "turn_aborted": False}  # the event of a turn -> it works
# `shell`: the turn ended and commands the session runs in the background go on; it goes on by itself once they end.
STATES = {"busy": "working", "working": "working", "idle": "idle", "shell": "working"}


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def codex_dir():
    return Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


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


def held(mark):
    """Whether a process holds the mark at path `mark` (`Store.running`): the session it stands for runs."""
    if not isinstance(mark, str) or not mark:
        return False
    try:
        handle = open(mark, "r+")
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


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


class Shells:
    """Which of the terminals (`[{"id", "shell"}]`, as Panesmith tells them) a process runs in. It asks `ps` for the
    processes once, and only when it is asked of a process while a terminal has a shell."""

    def __init__(self, terminals):
        self.shells = [(item.get("id"), item.get("shell")) for item in terminals if type(item.get("shell")) is int]
        self.table = None

    def terminal_of(self, pid):
        if not self.shells or type(pid) is not int:
            return None
        if self.table is None:
            self.table = parents()
        return next((terminal for terminal, shell in self.shells if under(pid, shell, self.table)), None)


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


def session_state(entry, role):
    """`(state, waiting)` of a live session of `role`: `working`, `waiting` (for the user, e.g. a permission) or `idle`.
    A lead always has `harness note wait` in the background, so in `shell` it is `idle`: it waits for the owner."""
    waiting = entry.get("waitingFor")
    if isinstance(waiting, str) and waiting:
        return "waiting", waiting
    status = entry.get("status")
    if role == "lead" and status == "shell":
        return "idle", None
    return STATES.get(status, "idle"), None


class Transcripts:
    """Where Claude Code keeps the transcript of each session, `<claude>/projects/<project>/<session>.jsonl`, as an
    index. Looking one up by listing the projects costs as much as all the sessions the user ever had, and the windows
    look up every session of their tasks every few seconds; the index lists a project again only when its folder
    changed (a transcript came or went), and looks at the folders at most once in `FRESH_S` seconds, unless asked for
    a `fresh` answer. A folder whose time is within `RACY_NS` of now is listed anyway: the clock of a file system is
    coarse, and a transcript written just after the folder was listed may leave its time as it was."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.root = None
        self.checked = None  # when the folders were last looked at
        self.projects = {}  # project folder -> (its mtime_ns, {session id: transcript})
        self.ids = []  # every (session id, transcript), sorted

    def refresh(self, fresh=False):
        root = claude_dir() / "projects"
        now = self.clock()
        if not fresh and root == self.root and self.checked is not None and now - self.checked < FRESH_S:
            return
        racy = time.time_ns() - RACY_NS
        projects = {}
        try:
            entries = list(os.scandir(root))
        except OSError:
            entries = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                stamp = entry.stat().st_mtime_ns
            except OSError:
                continue
            known = self.projects.get(entry.path) if root == self.root else None
            kept = known is not None and known[0] == stamp and stamp < racy
            projects[entry.path] = known if kept else (stamp, self.listed(entry.path))
        if root != self.root or projects != self.projects:
            self.ids = sorted((session, path) for folder in projects.values() for session, path in folder[1].items())
        self.root, self.checked, self.projects = root, now, projects

    @staticmethod
    def listed(folder):
        found = {}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl"):
                        found[entry.name[:-len(".jsonl")]] = Path(entry.path)
        except OSError:
            pass
        return found

    def starting(self, prefix, fresh=False):
        """The transcripts of the sessions whose id starts with `prefix`."""
        self.refresh(fresh)
        found = []
        for index in range(bisect.bisect_left(self.ids, (prefix,)), len(self.ids)):
            session, path = self.ids[index]
            if not session.startswith(prefix):
                break
            found.append((session, path))
        return found

    def of(self, session, fresh=False):
        found = sorted(path for name, path in self.starting(session, fresh) if name == session)
        return found[0] if found else None

    def of_short(self, short):
        found = sorted(path for _, path in self.starting(short))
        return found[0] if found else None


TRANSCRIPTS = Transcripts()


def transcript(session, fresh=False):
    """The transcript of a session, or `None` before Claude Code wrote it; `fresh`, as the folders are now."""
    return TRANSCRIPTS.of(session, fresh) if session else None


def transcript_of(short):
    """The transcript of the session whose id starts with `short`."""
    return TRANSCRIPTS.of_short(short) if short else None


def agent_id(path):
    return path.stem.removeprefix("agent-")


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


class Threads:
    """The subagents of the sessions of Codex CLI, from the rollouts it keeps. It reads the first line of a rollout
    once and of its turns only what was added since it last looked."""

    def __init__(self):
        self.roots = {}  # session -> its own rollout
        self.heads = {}  # rollout -> what its first line says of its thread
        self.turns = {}  # rollout -> (how far it was read, whether its thread works)
        self.listed = set()  # the rollouts looked at since `forget`

    def root(self, session, recorded):
        """The rollout of the session's own thread: the transcript its hook named, else the one named after it."""
        if session not in self.roots:
            found = [recorded] if isinstance(recorded, str) and os.path.isfile(recorded) else sorted(glob.glob(
                str(codex_dir() / "sessions" / "*" / "*" / "*" / f"rollout-*-{glob.escape(session)}.jsonl")))
            if not found:
                return None
            self.roots[session] = Path(found[0])
        return self.roots[session]

    @staticmethod
    def since(root):
        """The rollouts of the day of `root` and of the days after it: a session spawns subagents after it started."""
        days = root.parent.parent.parent.parent
        first = root.parent.relative_to(days).parts
        found = []
        for day in sorted(days.glob("*/*/*")):
            if day.relative_to(days).parts >= first:
                found += sorted(day.glob("rollout-*.jsonl"))
        return found

    def head(self, path, session):
        """What the rollout at `path` says of its thread when it is one of `session`, else `None`."""
        head = self.heads.get(path)
        if head is None or (head.get("session") == session and "id" not in head):  # not read, or only whose it is
            try:
                with open(path, "rb") as handle:
                    start = handle.read(HEAD_BYTES)
                    named = SESSION_OF.search(start)
                    if named and named.group(1).decode("utf-8", "replace") != session:
                        head = {"session": named.group(1).decode("utf-8", "replace")}
                    else:
                        line = start[:start.index(b"\n") + 1] if b"\n" in start else start + handle.readline()
                        if not line.endswith(b"\n"):
                            return None  # its first line is being written
                        head = self.read_head(line)
            except OSError:
                return None
            self.heads[path] = head
        return head if head.get("session") == session and head.get("id") else None

    @staticmethod
    def read_head(line):
        try:
            item = json.loads(line)
        except ValueError:
            return {}
        meta = item.get("payload") if isinstance(item, dict) and item.get("type") == "session_meta" else None
        if not isinstance(meta, dict):
            return {}
        source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
        spawn = source.get("subagent") if isinstance(source.get("subagent"), dict) else {}
        spawn = spawn.get("thread_spawn") if isinstance(spawn.get("thread_spawn"), dict) else {}

        def text(key):
            return next((value for value in (meta.get(key), spawn.get(key)) if isinstance(value, str) and value), None)

        name = text("agent_path")
        return {"session": text("session_id"), "id": text("id"), "parent": text("parent_thread_id"),
                "name": name.rstrip("/").rsplit("/", 1)[-1] if name else None,
                "nickname": text("agent_nickname"), "role": text("agent_role")}

    def works(self, path):
        """Whether the thread of the rollout at `path` is in a turn: by the last event of its turns."""
        offset, works = self.turns.get(path, (0, False))
        try:
            with open(path, "rb") as handle:
                if os.fstat(handle.fileno()).st_size < offset:
                    offset, works = 0, False
                handle.seek(offset)
                for line in handle:
                    if not line.endswith(b"\n"):
                        break  # a line being written
                    offset += len(line)
                    if b"event_msg" not in line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    event = item.get("payload") if isinstance(item, dict) and item.get("type") == "event_msg" else None
                    if isinstance(event, dict) and event.get("type") in TURNS:
                        works = TURNS[event["type"]]
        except OSError:
            return False
        self.turns[path] = (offset, works)
        return works

    def agents(self, session, recorded, live):
        """The subagents of `session`, oldest first; one runs while the session does (`live`) and it is in a turn."""
        root = self.root(session, recorded)
        if root is None:
            return []
        rollouts = self.since(root)
        self.listed.update(rollouts)
        found = [(head, path) for path in rollouts for head in [self.head(path, session)]
                 if head and head["id"] != session]
        known = {head["id"] for head, _ in found}
        return [{"id": head["id"], "kind": "subagent", "type": head["role"],
                 "label": head["name"] or head["nickname"] or head["id"],
                 "parent": head["parent"] if head["parent"] in known else session,
                 "state": "running" if live and self.works(path) else "ended"}
                for head, path in found]

    def forget(self, sessions):
        """Forgets the sessions not in `sessions` and the rollouts not looked at since it was last called."""
        self.roots = {session: root for session, root in self.roots.items() if session in sessions}
        self.heads = {path: head for path, head in self.heads.items() if path in self.listed}
        self.turns = {path: turn for path, turn in self.turns.items() if path in self.listed}
        self.listed = set()


class Sessions:
    """The sessions the harness recorded, with their state and agents. It remembers the last session of each
    recorded process, so a session that ended still shows, `ended`."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.known = {}  # pid -> the last session seen for it: {"id", "name", "cwd"}
        self.ran = set()  # the pids of the supervised sessions seen running
        self.threads = Threads()
        self.shown = set()  # the sessions of Codex CLI shown since `forget`

    def background(self, recorded, live, agents=True):
        """A background session `{"role", "agent", "session": short id}`: live while the registry has it, else
        working while its transcript changes, else ended."""
        short = recorded.get("session")
        if not isinstance(short, str) or not short:
            return None
        entry = next((e for e in live.values() if e["sessionId"].startswith(short)), None)
        path = transcript_of(short)
        if entry is not None:
            state, waiting = session_state(entry, recorded.get("role"))
            session_id = entry["sessionId"]
        else:
            session_id = path.stem if path is not None else short
            changed = mtime(path) if path is not None else None
            state = "working" if changed is not None and self.clock() - changed < ACTIVE_S else "ended"
            waiting = None
        return {"id": session_id, "name": None, "cwd": None, "role": recorded.get("role"), "pid": None,
                "short": short, "background": True, "state": state, "waiting": waiting,
                "agents": self.agents(session_id, state) if agents else []}

    def session(self, recorded, live, agents=True):
        """The session of a recorded role: `{"role", "agent", "pid"}` in a terminal, or `{"role", "agent",
        "session"}` in the background; `None` when none was seen for it yet. Its subagents and workflows only with
        `agents` (the cockpit shows them; the panel and Notes do not, and need not read them)."""
        if not isinstance(recorded, dict):
            return None
        if recorded.get("agent") == "codex":
            return self.supervised(recorded, agents)
        if recorded.get("agent") != "claude":
            return None
        if recorded.get("background"):
            return self.background(recorded, live, agents)
        pid = recorded.get("pid")
        entry = live.get(pid)
        if entry is not None:
            state, waiting = session_state(entry, recorded.get("role"))
            seen = {"id": entry["sessionId"], "name": entry.get("name") if isinstance(entry.get("name"), str) else None,
                    "cwd": entry.get("cwd") if isinstance(entry.get("cwd"), str) else None}
            self.known[pid] = seen
        elif pid in self.known:
            seen, state, waiting = self.known[pid], "ended", None
        else:
            return None
        return {**seen, "role": recorded.get("role"), "pid": pid, "state": state, "waiting": waiting,
                "agents": self.agents(seen["id"], state) if agents else []}

    def supervised(self, recorded, agents=True):
        """The session of a role the harness runs itself (Codex CLI): `{"role", "agent", "pid", "mark"}` and what its
        hooks noted. In the background it shows from its start, `working` until it ends; in a terminal while it runs,
        and `ended` after for one seen running. Its subagents are the threads Codex keeps of its session (`Threads`)."""
        pid = recorded.get("pid")
        session = recorded.get("session") if isinstance(recorded.get("session"), str) and recorded.get("session") else None
        running = held(recorded.get("mark"))
        seen = {"id": session or f"codex-{pid}", "name": None, "cwd": None, "role": recorded.get("role"),
                "waiting": None, "agents": []}
        if session is not None and agents:
            self.shown.add(session)
            seen["agents"] = self.threads.agents(session, recorded.get("transcript"), running)
        if recorded.get("background"):
            if session is None:
                return None
            return {**seen, "pid": None, "short": session[:8], "background": True,
                    "state": "working" if running else "ended"}
        if running:
            self.ran.add(pid)
            state = "working" if recorded.get("turn") == "working" else "idle"
        elif pid in self.ran:
            state = "ended"
        else:
            return None
        return {**seen, "pid": pid, "state": state}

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
        self.ran &= set(pids)
        self.threads.forget(self.shown)
        self.shown = set()
'''

SOURCES['harness.agents'] = r'''"""Agents the roles run in, and how the harness starts them.

A role (`roles/<role>.md`) is plain Markdown with a short front matter, the
same for every agent. An adapter turns the roles into what its agent reads
and says how to start a role:

- `plugin_files(version)` is the plugin of the harness in the agent's form,
  which `dev/agents.py` writes into `agents/<agent>/`. Panesmith adds it to
  the agents the user connected, with each agent's own command
  (`agents` in `panesmith-harness.json`).
- `command(role, prompt, roots)` is the command line that starts the role
  in a terminal; `roots` are the folders it writes besides its own (the
  state of the harness, the repository of a task's worktree).
- `resume(role, session, prompt, roots)` is the one that goes on in a
  session the agent keeps: a lead started again takes up its conversation
  (`session_to_resume`), it does not begin a new one.
- `attach(session)` shows a background session in a terminal.

Claude Code keeps its background sessions itself (`claude --bg`), so the
harness starts one and goes: `background`, `started`. Codex CLI has none:
the harness stays the parent of a role in Codex (`supervised`), in a
terminal and in the background (`exec`, `harness.background`), and starts
for it what its sandbox does not let it start.

A lead has its agent, and its tasks run in the same one (`of_lead`,
`of_task`).

The harness itself never asks an agent anything; it starts it in a terminal
of Panesmith, where the owner sees and talks to it.
"""

from __future__ import annotations

import json
import os
import hashlib
import re
import shutil
import uuid
from pathlib import Path

from . import sessions
from .store import ROLES, HarnessError

HERE = Path(__file__).resolve().parent.parent
ROLES_DIR = HERE / "roles"
# The roles as texts, where no `roles/` is beside the code: the backend of an app (`dev/bundle.py` fills it).
ROLE_TEXTS: dict[str, str] = {}

# The name of the plugin and of its marketplace, in every agent.
MARKETPLACE = "panesmith-harness"
PLUGIN = "harness"

# What a role of a supervised agent has in its environment: its role, and the agent it runs inside (what it may not
# start itself, the harness outside starts for it).
ROLE_ENV = "HARNESS_ROLE"
INSIDE_ENV = "HARNESS_INSIDE"

# What the id of an agent's session looks like, before it goes on a command line: never an option.
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def read_role(role: str) -> tuple[dict, str]:
    """The front matter (`key: value` lines between `---`) and the body of role `role`."""
    if role not in ROLES:
        raise HarnessError(f"a role is one of {', '.join(ROLES)}")
    text = ROLE_TEXTS.get(role)
    if text is None:
        text = (ROLES_DIR / f"{role}.md").read_text(encoding="utf-8")
    meta: dict = {}
    body = text
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.splitlines():
            key, _, value = line.partition(":")
            if key.strip():
                meta[key.strip()] = value.strip()
    return meta, body.lstrip("\n")


def fingerprint(files: dict[str, str]) -> str:
    """A short hash of files (path to text): it changes when any of them does."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + files[name].encode() + b"\0")
    return digest.hexdigest()[:12]


def as_json(data: dict) -> str:
    return json.dumps(data, indent=2) + "\n"


class Agent:
    """What every adapter has."""

    name = ""
    program = ""
    title = ""
    # The id of the agent in Panesmith (`agents` of panesmith-harness.json, the settings).
    panesmith = ""
    # The harness stays the parent of a role (the agent keeps no background sessions and runs in a sandbox).
    supervised = False
    # A worker of the agent commits its work itself; else the harness does when the task is handed over.
    commits = True
    # A lead of the agent keeps `harness note wait` running in the background, which wakes it when a note comes.
    waits_for_notes = False
    # How the notes of the owner reach a lead of the agent, said in its first message.
    notes = ""

    def wake(self, session: str, text: str) -> list[str] | None:
        """The command that gives `text` to session `session` from outside, which starts a turn of one that sits
        idle; `None` when the agent has none."""
        return None

    def new_session(self) -> str | None:
        """The id a new session in a terminal is started with, where the agent lets the harness choose it; `None`
        where the agent names its sessions itself (its hooks tell the harness)."""
        return None

    def keeps(self, recorded: dict, session: str) -> bool:
        """Whether the agent still has session `session`, recorded as `recorded`, to go on in."""
        return False

    def resume(self, role: str, session: str, prompt: str | None, roots=()) -> list[str]:
        """Goes on in session `session` as role `role` in this terminal, with `prompt` as its next message."""
        raise NotImplementedError

    def plugin_files(self, version: str) -> dict[str, str]:
        raise NotImplementedError

    def write_files(self, target: Path, version: str) -> list[Path]:
        """Writes the marketplace with the plugin of the harness into `target`, as it is now; the files written."""
        if target.exists():
            shutil.rmtree(target)
        written = []
        for name, text in self.plugin_files(version).items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
        return written


class Claude(Agent):
    """Claude Code: the roles become the agents of a plugin in a local marketplace."""

    name = "claude"
    program = "claude"
    title = "Claude Code"
    panesmith = "claude-code"
    waits_for_notes = True
    notes = ('Notes of the owner reach you through `harness note wait "$HARNESS_LEAD"`: run it now in the background '
             "(Bash with run_in_background), and again each time a note came. It ends when a note comes for you and "
             "prints it; that wakes you up.")

    def plugin_dir(self, target: Path) -> Path:
        return target / "plugins" / PLUGIN

    def stop_hook(self) -> str:
        """The command of the plugin's Stop hook: outside a lead (no `HARNESS_LEAD`, or a worker or reviewer with
        `HARNESS_TASK`) it ends at once; in a lead the `harness` command of Panesmith's terminals says whether the
        lead may stop (`harness note check-stop`). It never fails: the plugin is the user's, so the hook runs in every
        session of Claude Code."""
        return (
            '[ -n "${HARNESS_LEAD:-}" ] && [ -z "${HARNESS_TASK:-}" ] && command -v harness >/dev/null 2>&1'
            " && harness note check-stop 2>/dev/null; exit 0"
        )

    def plugin_files(self, version: str) -> dict[str, str]:
        """The files of the marketplace with the plugin, by their path under the target. The plugin's version is
        `version` and a fingerprint of everything else in it, so a changed role is a new version Claude Code takes."""
        plugin = f"plugins/{PLUGIN}"
        files = {
            ".claude-plugin/marketplace.json": as_json(
                {
                    "name": MARKETPLACE,
                    "owner": {"name": "Panesmith harness"},
                    "description": "The roles of the Panesmith harness.",
                    "plugins": [{"name": PLUGIN, "source": f"./{plugin}"}],
                }
            ),
            f"{plugin}/hooks/hooks.json": as_json(
                {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": self.stop_hook(), "timeout": 10}]}]}}
            ),
        }
        for role in ROLES:
            meta, body = read_role(role)
            lines = ["---", f"name: {role}", f"description: {meta.get('description', role)}"]
            # A role that only reads gets no tools that write.
            if meta.get("writes") == "no":
                lines.append("disallowedTools: Edit, Write, NotebookEdit")
            lines.append("---")
            files[f"{plugin}/agents/{role}.md"] = "\n".join(lines) + "\n\n" + body
        files[f"{plugin}/.claude-plugin/plugin.json"] = as_json(
            {
                "name": PLUGIN,
                "version": f"{version}+{fingerprint(files)}",
                "description": "Lead, worker and reviewer of the Panesmith harness.",
            }
        )
        return files

    # `claude --bg` says `backgrounded · <short id> · <name>`.
    BACKGROUNDED = re.compile(r"backgrounded\W+([0-9a-f]{8})\b")

    def background(self, role: str, prompt: str, name: str) -> list[str]:
        """Starts role `role` as a background session named `name` that works on its own: the owner attaches to it
        (`attach`) when they want to see or talk to it."""
        return [self.program, "--bg", "--name", name, "--agent", f"{PLUGIN}:{role}",
                "--permission-mode", "auto", prompt]

    def started(self, output: str) -> str | None:
        """The short id of the background session `background` started, from what it printed."""
        found = self.BACKGROUNDED.search(output)
        return found.group(1) if found else None

    def attach(self, session: str) -> list[str]:
        """Shows background session `session` in this terminal."""
        return [self.program, "attach", session]

    def command(self, role: str, prompt: str | None, roots=(), session: str | None = None) -> list[str]:
        """Starts role `role` as the main session, with `prompt` as the first message; as session `session` (a
        UUID, `new_session`) when one is given."""
        line = [self.program, "--agent", f"{PLUGIN}:{role}"]
        if session:
            line += ["--session-id", session]
        if prompt:
            line.append(prompt)
        return line

    def new_session(self) -> str | None:
        return str(uuid.uuid4())

    def keeps(self, recorded: dict, session: str) -> bool:
        """Claude Code keeps a session as its transcript, written once the session has something to say."""
        return sessions.transcript(session, fresh=True) is not None

    def resume(self, role: str, session: str, prompt: str | None, roots=()) -> list[str]:
        """Goes on in session `session`, which keeps its id. The role is named again: its text is read when the
        agent starts, so a resumed session gets the role as it is now."""
        line = [self.program, "--agent", f"{PLUGIN}:{role}", "--resume", session]
        if prompt:
            line.append(prompt)
        return line


class Codex(Agent):
    """Codex CLI: a session gets its role as developer instructions when the harness starts it; the plugin brings
    the hooks that tell the harness of the session (which one it is, whether it works) and hold a lead for its notes.

    Codex has no way to start a session as a named agent and keeps no background sessions, so the harness reads the
    role itself and stays the parent of the session: `command` in a terminal, `exec` in the background, whose events
    (JSON lines) the harness keeps (`harness.background`). A role in the background works in Codex's sandbox with
    the task's folder, `roots` and nothing else to write to, and asks nobody. The sandbox keeps git's own folder
    read-only whatever is added to it, so a worker does not commit: the harness outside commits its work when the
    task is handed over (`harness.tasks.commit_work`).
    """

    name = "codex"
    program = "codex"
    title = "Codex CLI"
    panesmith = "codex"
    supervised = True
    # Codex keeps git's folder read-only in its sandbox, also the one of a worktree: a commit there fails.
    commits = False
    notes = ('Notes of the owner reach you when you end a turn or sit idle: the harness tells you then to run '
             '`harness note inbox "$HARNESS_LEAD"`. Do not run `harness note wait`: it would hold your turn.')

    # The events of the plugin's hooks and what `harness hook` is run with for each.
    HOOKS = {"SessionStart": "session-start", "UserPromptSubmit": "prompt", "Stop": "stop"}

    def hook(self, event: str) -> str:
        """The command of a hook of the plugin: outside a role the harness started (no `HARNESS_ROLE`), or without the
        `harness` command of Panesmith's terminals, it says nothing; in a role `harness hook <event>` notes what the
        session does, and the Stop hook says whether a lead may stop. It never fails: the plugin is the user's, so the
        hooks run in every session of Codex. The Stop hook always answers with JSON, `{}` when it has nothing to
        say."""
        guard = '[ -n "${HARNESS_ROLE:-}" ] && command -v harness >/dev/null 2>&1'
        if event == "stop":
            return (f'out=; {guard} && out=$(harness hook stop 2>/dev/null); '
                    "[ -n \"$out\" ] || out='{}'; printf '%s\\n' \"$out\"; exit 0")
        return f"{guard} && harness hook {event} >/dev/null 2>&1; exit 0"

    def plugin_files(self, version: str) -> dict[str, str]:
        """The files of the marketplace with the plugin, by their path under the target. The plugin's version is
        `version` and a fingerprint of everything else in it."""
        plugin = f"plugins/{PLUGIN}"
        files = {
            ".agents/plugins/marketplace.json": as_json(
                {
                    "name": MARKETPLACE,
                    "plugins": [{"name": PLUGIN, "source": {"source": "local", "path": f"./{plugin}"}}],
                }
            ),
            f"{plugin}/hooks/hooks.json": as_json(
                {"hooks": {event: [{"hooks": [{"type": "command", "command": self.hook(name), "timeout": 10}]}]
                           for event, name in self.HOOKS.items()}}
            ),
        }
        files[f"{plugin}/.codex-plugin/plugin.json"] = as_json(
            {
                "name": PLUGIN,
                "version": f"{version}+{fingerprint(files)}",
                "description": "The hooks of the Panesmith harness: its sessions and the notes of a lead.",
            }
        )
        return files

    def instructions(self, role: str) -> str:
        """The role as developer instructions of a session."""
        _, body = read_role(role)
        return body

    def settings(self, role: str, roots) -> list[str]:
        """The arguments every session of `role` gets: the folders it writes besides its own, and its role. A value
        of `-c` is TOML, and a JSON string is one of its strings."""
        line = []
        for root in roots:
            line += ["--add-dir", str(root)]
        text = json.dumps(self.instructions(role), ensure_ascii=False).replace("\x7f", "\\u007f")
        return [*line, "-c", f"developer_instructions={text}"]

    def command(self, role: str, prompt: str | None, roots=(), session: str | None = None) -> list[str]:
        """Starts role `role` in this terminal, with `prompt` as the first message. It writes in its folder and
        `roots` (Codex refuses more folders to a session that only reads, which is what it gives a folder it does
        not trust yet, and the commands of the harness write its state); what it asks before, is the owner's own
        setting of Codex. Codex names the session itself."""
        line = [self.program, "--sandbox", "workspace-write", *self.settings(role, roots)]
        if prompt:
            line.append(prompt)
        return line

    def keeps(self, recorded: dict, session: str) -> bool:
        """Codex keeps a session as the rollout of its thread."""
        return sessions.Threads().root(session, recorded.get("transcript")) is not None

    def resume(self, role: str, session: str, prompt: str | None, roots=()) -> list[str]:
        """Goes on in session `session` (`codex resume`), with the sandbox and the role a new one gets."""
        line = [self.program, "resume", "--sandbox", "workspace-write", *self.settings(role, roots), session]
        if prompt:
            line.append(prompt)
        return line

    def exec(self, role: str, prompt: str, roots=()) -> list[str]:
        """Runs role `role` to the end of its turn without a terminal, its events as JSON lines on its output: it
        writes in its folder and `roots` and asks nobody."""
        return [self.program, "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
                "-c", 'approval_policy="never"', *self.settings(role, roots), prompt]

    def started(self, event: dict) -> str | None:
        """The id of the session `exec` started, from an event of its output."""
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            return event["thread_id"] or None
        return None

    def wake(self, session: str, text: str) -> list[str]:
        """`codex queue` leaves the message for the session; the session in its terminal takes it when it is idle and
        starts a turn with it (Codex CLI 0.177.4)."""
        return [self.program, "queue", "--thread", session, "--message", text]

    def attach(self, session: str) -> list[str]:
        """Opens session `session`, which ended its turn, in this terminal."""
        return [self.program, "resume", session]


ADAPTERS = {"claude": Claude(), "codex": Codex()}


def adapter(name: str):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise HarnessError(f"no agent {name!r}; the harness knows {', '.join(ADAPTERS)}") from None


def default_name() -> str:
    """The agent of a lead that has none: `$HARNESS_AGENT`, else `claude`."""
    return os.environ.get("HARNESS_AGENT") or "claude"


def of_lead(lead: dict | None):
    """The agent lead `lead` runs in."""
    return adapter((lead or {}).get("agent") or default_name())


def session_to_resume(lead: dict | None) -> str | None:
    """The session of its agent that lead `lead` goes on in when it is started again: the one recorded for it in
    the agent it runs in, while that agent still keeps it. Else `None`: the lead starts a new session."""
    recorded = (lead or {}).get("session")
    agent = of_lead(lead)
    if not isinstance(recorded, dict) or recorded.get("agent") != agent.name:
        return None
    session = recorded.get("session")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    return session if agent.keeps(recorded, session) else None


def of_task(store, task: dict):
    """The agent the roles of `task` run in: its lead's."""
    lead = None
    if task.get("lead"):
        try:
            lead = store.lead(task["lead"])
        except HarnessError:
            lead = None
    return of_lead(lead)


def inside() -> str | None:
    """The supervised agent this process runs inside (a command a role ran in its sandbox), else `None`."""
    return os.environ.get(INSIDE_ENV) or None
'''

SOURCES['cockpit.files'] = r'''"""Files of the cockpit: the lead's folder, the worktrees of its open tasks and the folders the user added.

The Files part of the window shows a tree for every root, opens files in it and saves them. Roots are the folders
the lead and its open tasks work in (`session:<path>`, from the cockpit: `set_sessions`) and the folders the
user added (`added:<path>`). An added root with the same real path as a session root is not listed twice. Added
roots, the width of the tree and the ratio of the splitter are kept in `files.json` in the window's folder; only
`Files` reads and writes it. Changes on disk come from inotify on Linux and from a look every second elsewhere.
`Files` runs one child process, the search (the backend with `--search`), which runs `git rev-parse` and
`git ls-files` with fixed arguments, without a shell.

`Files.serve` runs in a thread of its own: `select` over the watcher and a self-pipe that `post` writes to when a
message of the window or new roots come. `search` starts a thread that waits for the search process (daemon). The
whole search (git, reading files, `re`) runs in the child: it gets JSON `roots`, `query`, `case`, `regex` on stdin
and answers JSON `results`, `truncated`, `error` on stdout. A slow regex only holds the child; a new `search` kills
it (`SIGKILL` of its process group), as do the end of the `Files` thread and `SEARCH_KILL_S`. `send` is called from
the `Files` thread, the search thread and the main thread, so it is under a lock.

Protocol: one JSON message per line. `root` is a root's `id`, `path` a relative POSIX path in it (`""` is the root).
`version` is the SHA-256 of the file's bytes on disk.

From the window:
- `roots`: forgets open files and watched folders, answers `roots`;
- `list` (`root`, `path`): answers `listing` and starts watching the folder;
- `unwatch` (`root`, `path`): stops watching the folder;
- `open` (`root`, `path`, optionally `line`, an integer from 1): answers `file` (with `line` when it came) and
  starts watching the file;
- `close` (`root`, `path`): stops watching the file;
- `save` (`root`, `path`, `text`, `base`): `base` is the version the editor started from (`null` when the file was
  not on disk); saves only a file opened with `open`;
- `add_root` (`path`): an absolute folder from the window's dialog; answers `add_root` (`status`
  `added`|`exists`|`error`, with `error`) and with `added` also `roots`;
- `remove_root` (`root`): removes an added root, answers `roots`;
- `search` (`id`: an integer, `query`: 1 to 200 characters, `case`: bool, `regex`: bool): searches every root,
  answers `search_result`. A new `search` cancels the running one, whose result is never sent;
- `tree_width` (`width`: `null` or an integer from 160 to 4000): keeps the width of the tree, `null` removes it;
  no answer when valid;
- `split` (`split`: `null` or a number from 0.15 to 0.85): keeps the ratio of the splitter, `null` removes it; no
  answer when valid.

To the window:
- `roots` (`roots`: a list of `id`, `label`, `path`, `removable`, `missing`; `tree_width`: the kept width in px or
  `null`; `split`: the kept ratio or `null`);
- `listing` (`root`, `path`, `entries`: a list of `name`, `kind` `dir`|`file`|`other`, `link`, `size`;
  `truncated`; `error` when it failed);
- `file` and `changed` (`root`, `path`, `text`, `version`, `eol` `lf`|`crlf`, `bom`; or `error`
  `too_large`|`binary`|`not_utf8`|`missing`|`not_file`|an error text, and `size`);
- `search_result` (`id`, `results`: a list of `root`, `path`, `lines`; `truncated`; `error` when the search
  failed). `lines` is a list of `line` (from 1), `col` and `end` (start and end of the first match in the line,
  UTF-16 from 0), `text` (a snippet of at most 200 characters, cut marked with `…`) and `ranges` (a list of
  `[start, end]` of the matches in `text`, UTF-16). A line without a match of nonzero length is no result;
- `deleted` (`root`, `path`);
- `saved` (`root`, `path`, `version`), `conflict` (`root`, `path`, `version`, `null` when the file is gone),
  `save_error` (`root`, `path`, `error`);
- `add_root` (`status` `added`|`exists`|`error`, with `error`);
- `files_error` (`error`): an error of a message, of saving or watching; errors of `search` go in `search_result`.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import posixpath
import queue
import re
import secrets
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_FILE = 512 * 1024
MAX_MESSAGE = 1_000_000
MAX_ENTRIES = 5000
HIDDEN = ".git"
DEBOUNCE_S = 0.2
POLL_S = 1.0  # how often the polling watcher looks
BOM = b"\xef\xbb\xbf"
TREE_WIDTH_MIN = 160
TREE_WIDTH_MAX = 4000
SPLIT_MIN = 0.15
SPLIT_MAX = 0.85
MESSAGE_TYPES = ("roots", "list", "unwatch", "open", "close", "save", "add_root", "remove_root", "tree_width", "split",
                 "search")
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
QUERY_MAX = 200
SEARCH_MAX_FILE = 1_000_000
SEARCH_BINARY_PROBE = 8192
SEARCH_MAX_FILES = 50_000
SEARCH_TIME_S = 10  # the limit in the child: files and git
SEARCH_KILL_S = 15  # a child that runs longer (a stuck regex) is killed
SEARCH_MAX_MATCHES = 500
SEARCH_MAX_LINE = 10_000
SNIPPET_MAX = 200
GIT_PROBE_TIMEOUT_S = 5
GIT_LIST_TIMEOUT_S = 10
KEEP = object()  # `update_settings`: leave the value as it is in the file

IN_MODIFY, IN_ATTRIB, IN_CLOSE_WRITE = 0x2, 0x4, 0x8
IN_MOVED_FROM, IN_MOVED_TO, IN_CREATE, IN_DELETE = 0x40, 0x80, 0x100, 0x200
IN_DELETE_SELF, IN_MOVE_SELF, IN_Q_OVERFLOW, IN_IGNORED = 0x400, 0x800, 0x4000, 0x8000
WATCH_MASK = (IN_CREATE | IN_DELETE | IN_MOVED_FROM | IN_MOVED_TO | IN_CLOSE_WRITE | IN_MODIFY | IN_ATTRIB
              | IN_DELETE_SELF | IN_MOVE_SELF)
EVENT_HEADER = struct.Struct("iIII")


class FilesError(Exception):
    """An error the window shows the user."""


class Inotify:
    """Watches folders through `libc` (Linux). A watch of the same inode gives the same `wd`, so it counts
    references."""

    def __init__(self):
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        self.refs = {}  # wd -> number of references

    def add(self, path):
        wd = self.libc.inotify_add_watch(self.fd, os.fsencode(path), WATCH_MASK)
        if wd < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(path))
        self.refs[wd] = self.refs.get(wd, 0) + 1
        return wd

    def remove(self, wd):
        """Lowers the count of references; the last removes the watch. An unknown `wd` is ignored."""
        count = self.refs.get(wd)
        if count is None:
            return
        if count > 1:
            self.refs[wd] = count - 1
            return
        del self.refs[wd]
        self.libc.inotify_rm_watch(self.fd, wd)

    def read(self):
        """A list of `(wd, mask, name)` from the kernel's queue; `IN_IGNORED` forgets the watch. An overflow of the
        queue has `wd` -1."""
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return []
        events = []
        offset = 0
        while offset + EVENT_HEADER.size <= len(data):
            wd, mask, _cookie, length = EVENT_HEADER.unpack_from(data, offset)
            offset += EVENT_HEADER.size
            name = data[offset:offset + length].split(b"\0", 1)[0]
            offset += length
            events.append((wd, mask, os.fsdecode(name)))
            if mask & IN_IGNORED:
                self.refs.pop(wd, None)
        return events

    def poll_timeout(self):
        return None

    def close(self):
        os.close(self.fd)


def folder_snapshot(path):
    """What changes in a folder when anything in it changes: its entries with their kind, size and modification
    time. A folder that is gone raises `OSError`."""
    found = []
    with os.scandir(path) as scan:
        for entry in scan:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            found.append((entry.name, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns))
    return sorted(found)


class PollWatcher:
    """Watches folders by looking at them every `POLL_S` seconds (macOS and others without inotify). It has the
    interface of `Inotify`: `add` gives a `wd` per folder (references counted), `read` the folders that changed."""

    fd = None

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.refs = {}  # wd -> number of references
        self.paths = {}  # wd -> path
        self.wds = {}  # path -> wd
        self.snapshots = {}  # wd -> the last snapshot
        self.next_wd = 1
        self.next_look = clock() + POLL_S

    def add(self, path):
        path = os.path.realpath(path)
        snapshot = folder_snapshot(path)
        wd = self.wds.get(path)
        if wd is None:
            wd = self.next_wd
            self.next_wd += 1
            self.wds[path], self.paths[wd], self.snapshots[wd] = wd, path, snapshot
        self.refs[wd] = self.refs.get(wd, 0) + 1
        return wd

    def remove(self, wd):
        count = self.refs.get(wd)
        if count is None:
            return
        if count > 1:
            self.refs[wd] = count - 1
            return
        del self.refs[wd]
        path = self.paths.pop(wd)
        self.wds.pop(path, None)
        self.snapshots.pop(wd, None)

    def read(self):
        """`(wd, mask, "")` of every folder that changed since the last look; a folder that is gone loses its watch,
        as inotify does."""
        if self.clock() < self.next_look:
            return []
        self.next_look = self.clock() + POLL_S
        events = []
        for wd, path in list(self.paths.items()):
            try:
                snapshot = folder_snapshot(path)
            except OSError:
                events.append((wd, IN_DELETE_SELF | IN_IGNORED, ""))
                self.refs.pop(wd, None)
                self.paths.pop(wd, None)
                self.wds.pop(path, None)
                self.snapshots.pop(wd, None)
                continue
            if snapshot != self.snapshots.get(wd):
                self.snapshots[wd] = snapshot
                events.append((wd, IN_MODIFY, ""))
        return events

    def poll_timeout(self):
        return max(0.0, self.next_look - self.clock())

    def close(self):
        pass


def make_watcher():
    """Inotify on Linux, otherwise the polling watcher."""
    if sys.platform.startswith("linux"):
        return Inotify()
    return PollWatcher()


def make_pipe():
    """A non-blocking self-pipe that is not inherited (`os.pipe2` is Linux only)."""
    read, write = os.pipe()
    for descriptor in (read, write):
        os.set_blocking(descriptor, False)
        os.set_inheritable(descriptor, False)
    return read, write


def valid_tree_width(width):
    """`bool` is an `int`, so the type is compared exactly; `300.0` is refused."""
    return type(width) is int and TREE_WIDTH_MIN <= width <= TREE_WIDTH_MAX


def valid_split(value):
    """The ratio of the splitter: a number (not a `bool`) from `SPLIT_MIN` to `SPLIT_MAX`."""
    return type(value) in (int, float) and SPLIT_MIN <= value <= SPLIT_MAX


def sha256_file(path):
    """The SHA-256 of a file on disk; `None` when it is gone."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except FileNotFoundError:
        return None
    return digest.hexdigest()


def atomic_write(target, data, mode):
    """Writes `data` through a temporary file in the target's folder and `os.replace`; on an error the temporary
    file goes."""
    directory, name = os.path.split(target)
    temp = os.path.join(directory, f".{name}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def read_text(path):
    """A file for the window: `{text, version, eol, bom}`, or `{error, size}`."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {"error": "missing", "size": None}
    except IsADirectoryError:
        return {"error": "not_file", "size": None}
    except OSError as error:
        return {"error": error.strerror or str(error), "size": None}
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return {"error": "not_file", "size": None}
            data = handle.read(MAX_FILE + 1)
    except IsADirectoryError:
        return {"error": "not_file", "size": None}
    except OSError as error:
        return {"error": error.strerror or str(error), "size": None}
    if len(data) > MAX_FILE:
        return {"error": "too_large", "size": info.st_size}
    if b"\0" in data:
        return {"error": "binary", "size": info.st_size}
    version = hashlib.sha256(data).hexdigest()
    bom = data.startswith(BOM)
    body = data[len(BOM):] if bom else data
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": "not_utf8", "size": info.st_size}
    crlf = body.count(b"\r\n")
    eol = "crlf" if crlf > body.count(b"\n") - crlf else "lf"
    return {"text": text.replace("\r\n", "\n"), "version": version, "eol": eol, "bom": bom}


def encode_text(text, eol, bom):
    """The bytes to write: `\\n` back to `\\r\\n` with `crlf`, a BOM with `bom`."""
    if eol == "crlf":
        text = text.replace("\n", "\r\n")
    return (BOM if bom else b"") + text.encode("utf-8")


def signature(result):
    """What changed between two reads: the version, or the reason and size of a file that cannot be opened."""
    return result["version"] if "error" not in result else (result["error"], result["size"])


def name_is_utf8(name):
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def list_directory(path):
    """`(entries, truncated)` of a folder; `kind` by the target of a symlink, a broken symlink is `other`."""
    found = []
    with os.scandir(path) as scan:
        for entry in scan:
            if entry.name == HIDDEN:
                continue
            try:
                kind = "dir" if entry.is_dir() else "file" if entry.is_file() else "other"
            except OSError:
                kind = "other"
            if kind != "other" and not name_is_utf8(entry.name):
                kind = "other"  # the window can neither open it nor send it back
            found.append((kind != "dir", entry.name.casefold(), entry, kind))
    found.sort(key=lambda item: item[:2])
    entries = []
    for _group, _key, entry, kind in found[:MAX_ENTRIES]:
        size = None
        if kind == "file":
            try:
                size = entry.stat().st_size
            except OSError:
                kind = "other"
        name = entry.name.encode("utf-8", "replace").decode("utf-8")
        entries.append({"name": name, "kind": kind, "link": entry.is_symlink(), "size": size})
    return entries, len(found) > MAX_ENTRIES


def git_files(root_path, env):
    """The paths of files under `root_path` from `git ls-files -co --exclude-standard` (sorted, without entries
    ending in `/` and names that are not UTF-8), or `None` when `root_path` is in no work tree or git failed. A
    failure of git writes one line to stderr."""
    def run(args, timeout):
        return subprocess.run(["git", *args], cwd=root_path, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)

    def failed(reason):
        print(f"error: search: git in {root_path}: {reason}", file=sys.stderr)

    def last_line(result):
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else f"exit {result.returncode}"
    try:
        probe = run(["rev-parse", "--is-inside-work-tree"], GIT_PROBE_TIMEOUT_S)
        if probe.returncode != 0 and b"not a git repository" in probe.stderr:
            return None
        if probe.returncode != 0:
            failed(last_line(probe))
            return None
        if probe.stdout.strip() != b"true":
            return None
        listing = run(["-c", "core.fsmonitor=false", "ls-files", "-z", "-co", "--exclude-standard"],
                      GIT_LIST_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
        failed(error)
        return None
    if listing.returncode != 0:
        failed(last_line(listing))
        return None
    names = (os.fsdecode(item) for item in listing.stdout.split(b"\0") if item and not item.endswith(b"/"))
    return sorted(name for name in names if name_is_utf8(name))


def walk_files(root_path):
    """Relative paths of the files under `root_path`, without the `.git` folder and without following symlinks of
    folders."""
    for directory, dirs, names in os.walk(root_path, followlinks=False):
        dirs[:] = sorted(item for item in dirs if item != HIDDEN)
        for name in sorted(names):
            path = os.path.relpath(os.path.join(directory, name), root_path)
            if name_is_utf8(path):
                yield path.replace(os.sep, "/")


def search_text(full):
    """The text of a file to search (without a BOM; `\\r\\n` and a lone `\\r` are `\\n`, as the editor splits
    lines), or `None` when the file is skipped: no regular file (a symlink is not followed), over
    `SEARCH_MAX_FILE`, a `\\0` in its first 8 KiB, or not UTF-8."""
    try:
        descriptor = os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(SEARCH_MAX_FILE + 1)
    except OSError:
        return None
    if len(data) > SEARCH_MAX_FILE or b"\0" in data[:SEARCH_BINARY_PROBE]:
        return None
    if data.startswith(BOM):
        data = data[len(BOM):]
    try:
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


def utf16_offsets(text):
    """`offsets[i]` is the number of UTF-16 units before character `i`; the last is the length of `text`."""
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xFFFF else 1))
    return offsets


def line_match(line, pattern):
    """The match of a line for a search result, or `None` when it has no match of nonzero length: `{col, end, text,
    ranges}` (positions in UTF-16 units, `text` a snippet of at most `SNIPPET_MAX` characters around the first
    match)."""
    matches = [(item.start(), item.end()) for item in pattern.finditer(line) if item.end() > item.start()]
    if not matches:
        return None
    first_start, first_end = matches[0]
    start, end = 0, len(line)
    if len(line) > SNIPPET_MAX:
        window = SNIPPET_MAX - 2  # room for `…` on both sides
        start = max(0, first_start - max(0, window - (first_end - first_start)) // 2)
        end = min(len(line), start + window)
        start = max(0, end - window)
    prefix, suffix = "…" if start > 0 else "", "…" if end < len(line) else ""
    text = prefix + line[start:end] + suffix
    local = utf16_offsets(text)
    shift = len(prefix)
    ranges = []
    for begin, finish in matches:
        begin, finish = max(begin, start), min(finish, end)
        if finish > begin:
            ranges.append([local[begin - start + shift], local[finish - start + shift]])
    whole = utf16_offsets(line[:first_end])
    return {"col": whole[first_start], "end": whole[first_end], "text": text, "ranges": ranges}


def kill_group(process):
    """`SIGKILL` of the whole process group of the search (the child and its `git`)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass


class SearchLimit(Exception):
    """The search reached its limit of files or time; the result is incomplete."""


def search_candidates(roots, env, expired):
    """`(root, path, full path)` of the regular files of every root in the order of the roots; the same file
    (realpath) comes only under its first root. Raises `SearchLimit` before each root (and before git) when
    `expired()`."""
    seen = set()
    for root, root_path in roots:
        if expired():
            raise SearchLimit
        names = git_files(root_path, env)
        for name in walk_files(root_path) if names is None else names:
            full = os.path.join(root_path, name)
            try:
                if not stat.S_ISREG(os.lstat(full).st_mode):
                    continue
            except OSError:
                continue
            real = os.path.realpath(full)
            if real not in seen:
                seen.add(real)
                yield root, name, full


def search_files(request, env, clock=time.monotonic):
    """The search in the child: `{results, truncated, error}` for `request` (`roots`: a list of `[id, path]`,
    `query`, `case`, `regex`). At the limit of files or time it gives what it found, with `truncated`."""
    try:
        pattern = re.compile(request["query"] if request["regex"] else re.escape(request["query"]),
                             0 if request["case"] else re.IGNORECASE)
    except (re.error, ValueError, RecursionError, OverflowError) as error:
        return {"results": [], "truncated": False, "error": f"Invalid regular expression: {error}"}
    deadline = clock() + SEARCH_TIME_S
    results, matches, visited, truncated = [], 0, 0, False
    try:
        for root, path, full in search_candidates(request["roots"], env, lambda: clock() > deadline):
            if visited >= SEARCH_MAX_FILES or clock() > deadline:
                raise SearchLimit
            visited += 1
            text = search_text(full)
            if text is None:
                continue
            lines = []
            for number, line in enumerate(text.split("\n"), 1):
                if len(line) > SEARCH_MAX_LINE:
                    continue
                found = line_match(line, pattern)
                if found is None:
                    continue
                if matches >= SEARCH_MAX_MATCHES:
                    truncated = True
                    break
                matches += 1
                lines.append({"line": number, **found})
            if lines:
                results.append({"root": root, "path": path, "lines": lines})
            if truncated:
                break
    except SearchLimit:
        truncated = True
    return {"results": results, "truncated": truncated, "error": None}


def search_main(argv):
    """The search child: a JSON request on stdin, the result as JSON on stdout."""
    if argv != ["--search"]:
        print("usage: backend.py --search (JSON request on stdin)", file=sys.stderr)
        return 2
    signal.alarm(SEARCH_KILL_S + 5)  # a safety net when the backend goes without killing the child
    json.dump(search_files(json.load(sys.stdin), os.environ), sys.stdout)
    return 0


def same_real(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


class Files:
    def __init__(self, store, send, search_command, clock=time.monotonic, env=None, watcher=None):
        self.store = Path(store)  # `files.json` in the window's folder
        self.send = send
        self.search_command = search_command  # the command line of the search child
        self.clock = clock
        self.env = {"HOME": os.path.expanduser("~"), "PATH": DEFAULT_PATH, **(env or {}),
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}  # git of the search
        self.search_lock = threading.Lock()
        self.search_generation = 0  # every `search` raises it; an older search sends nothing
        self.search_process = None  # the running search child
        self.sessions = []  # the folders of the sessions in the layout, in their order
        self.kinds = {}  # what a session's folder is: "task" (a task's folder) or "worktree" (a task's worktree)
        self.added = []  # absolute paths of the added roots
        self.tree_width = None  # the kept width of the tree in px; `None` is the default
        self.split = None  # the kept ratio of the splitter; `None` is the default
        self.startup_errors = []
        self.dirs = {}  # (root, path) -> {"wds", "last"}
        self.opened = {}  # (root, path) -> {"wds", "sig", "version", "eol", "bom"}
        self.pending = set()  # wds with an event since the last pass
        self.pending_since = None
        self.watcher = watcher if watcher is not None else make_watcher()
        self.inbox = queue.Queue()
        self.wake_read, self.wake_write = make_pipe()

    # --- start and roots ---

    def error(self, text):
        print(f"error: {text}", file=sys.stderr)
        self.send({"type": "files_error", "error": text})

    def start(self):
        """Reads the kept settings; the window shows their errors at `roots`."""
        self.load_settings()

    def read_settings(self):
        """`(added roots, tree width, ratio, errors of the roots, other errors)` from the kept settings. An invalid
        part gives an empty list or `None`; a missing file has no errors. An unreadable file, invalid JSON or JSON
        that is no object gives one error of the roots."""
        path = self.store
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], None, None, [], []
        except (OSError, ValueError) as error:
            return [], None, None, [f"cannot read {path}: {error}"], []
        if not isinstance(data, dict):
            return [], None, None, [f"{path} must contain {{\"roots\": [absolute paths]}}"], []
        root_errors, other_errors = [], []
        roots = data.get("roots")
        if not isinstance(roots, list) or not all(isinstance(item, str) and os.path.isabs(item) for item in roots):
            roots = []
            root_errors.append(f"{path} must contain {{\"roots\": [absolute paths]}}")
        width = data.get("tree_width")
        if width is not None and not valid_tree_width(width):
            width = None
            other_errors.append(f"{path}: tree_width must be an integer from {TREE_WIDTH_MIN} to {TREE_WIDTH_MAX}")
        split = data.get("split")
        if split is not None and not valid_split(split):
            split = None
            other_errors.append(f"{path}: split must be a number from {SPLIT_MIN} to {SPLIT_MAX}")
        return list(dict.fromkeys(roots)), width, split, root_errors, other_errors

    def load_settings(self):
        self.added, self.tree_width, self.split, root_errors, other_errors = self.read_settings()
        self.startup_errors.extend(root_errors + other_errors)

    def update_settings(self, change=None, width=KEEP, split=KEEP):
        """Changes the kept settings under a lock of their folder: reads them again, calls `change(roots)` and
        writes the whole object (roots, and the width and ratio when set). `change` returns `None` when nothing is
        to be written; without `change` the roots stay. `width` and `split` are a new value (`None` removes it) or
        `KEEP`. A file with invalid roots is not written (they would be lost). A change of only the width or ratio
        does not change `self.added`."""
        directory = self.store.parent
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            fresh, fresh_width, fresh_split, root_errors, _ = self.read_settings()
            if root_errors:
                raise FilesError(f"{root_errors[0]}; changes cannot be saved")
            roots = fresh if change is None else change(fresh)
            new_width = fresh_width if width is KEEP else width
            new_split = fresh_split if split is KEEP else split
            if roots is None:
                self.added, self.tree_width, self.split = fresh, fresh_width, fresh_split
                return None
            self.save_settings(roots, new_width, new_split)
            if change is not None:
                self.added = roots
            self.tree_width, self.split = new_width, new_split
            return roots
        finally:
            os.close(descriptor)

    def save_settings(self, roots, width, split):
        data = {"roots": roots}
        if width is not None:
            data["tree_width"] = width
        if split is not None:
            data["split"] = split
        atomic_write(str(self.store), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), 0o644)

    def roots(self):
        """The roots: the folders of the sessions, then the added ones; a folder (realpath) only once."""
        roots, seen = [], set()
        for source, paths, removable in (("session", self.sessions, False), ("added", self.added, True)):
            for path in paths:
                real = os.path.realpath(path)
                if real in seen:
                    continue
                seen.add(real)
                roots.append({"id": f"{source}:{path}", "label": os.path.basename(path.rstrip("/")) or path,
                              "path": path, "removable": removable})
        # Two folders of one name say what they are: a task's folder `task`, its worktree `worktree`, another
        # folder its parent folder.
        names = [root["label"] for root in roots]
        for root in roots:
            root["missing"] = not os.path.isdir(root["path"])
            if names.count(root["label"]) > 1:
                kind = self.kinds.get(root["path"]) if root["id"].startswith("session:") else None
                suffix = kind or os.path.basename(os.path.dirname(root["path"].rstrip("/")))
                if suffix:
                    root["label"] = f"{root['label']} · {suffix}"
        return roots

    def send_roots(self):
        self.send({"type": "roots", "roots": self.roots(), "tree_width": self.tree_width, "split": self.split})

    def set_sessions(self, paths, kinds=None):
        """The folders of the sessions in the layout; `kinds` says of some what they are (`{path: "task" or
        "worktree"}`). Open files and watches of roots that stay are kept; a root that went or changed its path is
        forgotten. Sends `roots` when they changed."""
        paths = [path for path in dict.fromkeys(paths) if isinstance(path, str) and os.path.isabs(path)]
        kinds = {path: kind for path, kind in (kinds or {}).items() if path in paths and kind in ("task", "worktree")}
        if paths == self.sessions and kinds == self.kinds:
            return
        old = {item["id"]: item["path"] for item in self.roots()}
        self.sessions = paths
        self.kinds = kinds
        new = {item["id"]: item["path"] for item in self.roots()}
        for root in old:
            if new.get(root) != old[root]:
                self.forget(root)
        self.send_roots()

    def resolve(self, message):
        """`(root id, path, full path)` of a window's message; the untrusted input is checked here."""
        root, path = message.get("root"), message.get("path")
        if not isinstance(root, str) or not isinstance(path, str):
            raise FilesError("invalid window message: root and path must be strings")
        known = {item["id"]: item["path"] for item in self.roots()}
        if root not in known:
            raise FilesError(f"unknown root {root}")
        if "\0" in path or path.startswith("/") or ".." in posixpath.normpath(path).split("/"):
            raise FilesError(f"invalid path {path!r}")
        return root, path, os.path.join(known[root], path)

    # --- watching ---

    def watch(self, paths):
        wds = []
        try:
            for path in paths:
                wds.append(self.watcher.add(path))
        except OSError as error:
            for wd in wds:
                self.watcher.remove(wd)
            raise FilesError(f"watching {error.filename}: {error.strerror}") from error
        return wds

    def watch_ancestors(self, paths):
        """A watch of each of `paths`, and of the nearest existing ancestor of a folder that does not exist."""
        wds = []
        try:
            for path in paths:
                while True:
                    try:
                        wds.append(self.watcher.add(path))
                        break
                    except OSError as error:
                        parent = os.path.dirname(path)
                        if error.errno != errno.ENOENT or parent == path:
                            raise
                        path = parent
        except OSError as error:
            for wd in wds:
                self.watcher.remove(wd)
            raise FilesError(f"watching {error.filename}: {error.strerror}") from error
        return wds

    def rewatch(self, state, paths):
        """The watch of a deleted folder goes. When the folder is there again, watches `paths` again.

        While it is not, the state watches its nearest ancestor (`degraded`); an event of the ancestor tries again.
        """
        if state["wds"] and not state.get("degraded") and all(wd in self.watcher.refs for wd in state["wds"]):
            return
        self.unwatch(state["wds"])
        state["wds"] = []
        state["degraded"] = False
        try:
            state["wds"] = self.watch(paths)
        except FilesError as error:
            if getattr(error.__cause__, "errno", None) != errno.ENOENT:
                raise
            state["wds"] = self.watch_ancestors(paths)
            state["degraded"] = True

    def rewatch_quietly(self, state, paths):
        try:
            self.rewatch(state, paths)
        except FilesError as error:
            self.error(str(error))

    def full_path(self, root, path):
        known = {item["id"]: item["path"] for item in self.roots()}
        return os.path.join(known[root], path) if root in known else None

    def unwatch(self, wds):
        for wd in wds:
            self.watcher.remove(wd)

    def forget(self, root=None):
        """Forgets open files and watched folders (all, or those of `root`)."""
        for table in (self.dirs, self.opened):
            for key in [key for key in table if root is None or key[0] == root]:
                self.unwatch(table.pop(key)["wds"])
        if root is None:
            self.pending.clear()
            self.pending_since = None

    def on_events(self):
        events = self.watcher.read()
        if not events:
            return
        self.pending.update(wd for wd, _mask, _name in events)
        if any(mask & IN_Q_OVERFLOW for _wd, mask, _name in events):
            # The kernel dropped events: everything watched is read again.
            print("error: inotify queue overflowed, watched paths are read again", file=sys.stderr)
            for table in (self.dirs, self.opened):
                for state in table.values():
                    self.pending.update(state["wds"])
        if self.pending_since is None:
            self.pending_since = self.clock()

    def timeout(self):
        """Seconds to the next pass after events, or to the next look of the polling watcher; `None` when nothing
        waits."""
        waits = [self.watcher.poll_timeout()]
        if self.pending_since is not None:
            waits.append(max(0.0, self.pending_since + DEBOUNCE_S - self.clock()))
        waits = [wait for wait in waits if wait is not None]
        return min(waits) if waits else None

    def flush(self):
        """200 ms after the first event, lists the touched folders again and reads the touched files."""
        if self.pending_since is None or self.clock() < self.pending_since + DEBOUNCE_S:
            return
        dirty, self.pending, self.pending_since = self.pending, set(), None
        for key, state in list(self.dirs.items()):
            if dirty.intersection(state["wds"]):
                full = self.full_path(*key)
                if full is not None:
                    self.rewatch_quietly(state, [full])
                self.send_listing(*key, force=False)
        for key, state in list(self.opened.items()):
            if dirty.intersection(state["wds"]):
                full = self.full_path(*key)
                if full is not None:
                    self.rewatch_quietly(state, self.file_watch_paths(full))
                self.refresh_file(*key)

    # --- folders ---

    def build_listing(self, root, path):
        known = {item["id"]: item["path"] for item in self.roots()}
        message = {"type": "listing", "root": root, "path": path, "entries": [], "truncated": False}
        try:
            message["entries"], message["truncated"] = list_directory(os.path.join(known[root], path))
        except (KeyError, OSError) as error:
            message["error"] = getattr(error, "strerror", None) or "root does not exist"
        return message

    def send_listing(self, root, path, force):
        """Sends a listing when it is new or differs from the last one sent; returns it."""
        message = self.build_listing(root, path)
        marker = json.dumps(message, sort_keys=True)
        state = self.dirs.get((root, path))
        if force or state is None or state["last"] != marker:
            if state is not None:
                state["last"] = marker
            self.send(message)
        return message

    def handle_list(self, message):
        root, path, full = self.resolve(message)
        listing = self.send_listing(root, path, force=True)
        if "error" in listing:
            return
        state = self.dirs.get((root, path))
        if state is not None:
            self.rewatch(state, [full])
            return
        wds = self.watch([full])
        self.dirs[(root, path)] = {"wds": wds, "last": json.dumps(listing, sort_keys=True)}
        self.send_listing(root, path, force=False)  # a change between the listing and the watch

    def handle_unwatch(self, message):
        root, path, _full = self.resolve(message)
        state = self.dirs.pop((root, path), None)
        if state:
            self.unwatch(state["wds"])

    # --- files ---

    def file_message(self, kind, root, path, result):
        message = {"type": kind, "root": root, "path": path, **result}
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            size = len(encode_text(result["text"], result["eol"], result["bom"]))
            message = {"type": kind, "root": root, "path": path, "error": "too_large", "size": size}
        return message

    @staticmethod
    def file_watch_paths(full):
        parents = [os.path.dirname(full)]
        real = os.path.dirname(os.path.realpath(full))
        if real != parents[0]:
            parents.append(real)
        return parents

    def handle_open(self, message):
        root, path, full = self.resolve(message)
        line = message.get("line")
        if "line" in message and (type(line) is not int or line < 1):
            raise FilesError("invalid window message: line must be an integer from 1")
        result = read_text(full)
        state = self.opened.get((root, path))
        watch_error = None
        if state is None:
            state = self.opened[(root, path)] = {"wds": []}
        try:
            self.rewatch(state, self.file_watch_paths(full))
        except FilesError as error:
            watch_error = error
        self.store_file_state(state, result)
        reply = self.file_message("file", root, path, result)
        if line is not None:
            reply["line"] = line
        self.send(reply)
        if watch_error:
            raise watch_error

    def store_file_state(self, state, result):
        state["sig"] = signature(result)
        state["version"] = result.get("version")
        # A deleted or unreadable file keeps the shape the window opened it in; saving writes it so.
        state["eol"] = result.get("eol", state.get("eol", "lf"))
        state["bom"] = result.get("bom", state.get("bom", False))

    def handle_close(self, message):
        root, path, _full = self.resolve(message)
        state = self.opened.pop((root, path), None)
        if state:
            self.unwatch(state["wds"])

    def refresh_file(self, root, path):
        state = self.opened[(root, path)]
        known = {item["id"]: item["path"] for item in self.roots()}
        if root not in known:
            return
        result = read_text(os.path.join(known[root], path))
        if signature(result) == state["sig"]:
            return
        self.store_file_state(state, result)
        if result.get("error") == "missing":
            self.send({"type": "deleted", "root": root, "path": path})
        else:
            self.send(self.file_message("changed", root, path, result))

    def handle_save(self, message):
        root, path, full = self.resolve(message)
        text, base = message.get("text"), message.get("base")
        if not isinstance(text, str) or not (base is None or isinstance(base, str)):
            raise FilesError("invalid window message: text must be a string and base a string or null")
        state = self.opened.get((root, path))
        if state is None:
            raise FilesError(f"file {path} is not open")
        target = os.path.realpath(full)
        try:
            disk = sha256_file(target)
        except OSError as error:
            self.send({"type": "save_error", "root": root, "path": path, "error": error.strerror or str(error)})
            return
        if disk != base:
            self.send({"type": "conflict", "root": root, "path": path, "version": disk})
            return
        try:
            data = encode_text(text, state["eol"], state["bom"])
            try:
                mode = stat.S_IMODE(os.stat(target).st_mode)
            except FileNotFoundError:
                mode = 0o644
            atomic_write(target, data, mode)
        except (OSError, UnicodeError) as error:
            self.send({"type": "save_error", "root": root, "path": path,
                       "error": getattr(error, "strerror", None) or str(error)})
            return
        version = hashlib.sha256(data).hexdigest()
        state["sig"] = state["version"] = version
        self.send({"type": "saved", "root": root, "path": path, "version": version})

    # --- search ---

    def cancel_search(self):
        """Cancels a running search: raises the generation and kills the child. Returns the new generation."""
        with self.search_lock:
            self.search_generation += 1
            process = self.search_process
            if process is not None and process.poll() is None:
                kill_group(process)
            return self.search_generation

    def send_search_result(self, generation, search_id, results=(), truncated=False, error=None):
        """Sends a result when no new `search` came since `generation`; the check and `send` are under one lock."""
        message = {"type": "search_result", "id": search_id, "results": list(results), "truncated": truncated,
                   "error": error}
        results = message["results"]

        def fits(count):
            return len(json.dumps({**message, "results": results[:count]}, ensure_ascii=False)
                       .encode("utf-8")) <= MAX_MESSAGE
        if not fits(len(results)):  # the message must stay under `MAX_MESSAGE`: the last files go
            low, high = 0, len(results) - 1
            while low < high:
                middle = (low + high + 1) // 2
                low, high = (middle, high) if fits(middle) else (low, middle - 1)
            message["results"], message["truncated"] = results[:low], True
        with self.search_lock:
            if generation == self.search_generation:
                self.send(message)

    def handle_search(self, message):
        """Checks the input and starts the search thread; the `Files` thread does not wait. Each message cancels the
        one before."""
        generation = self.cancel_search()
        search_id, query = message.get("id"), message.get("query")
        reply_id = search_id if type(search_id) is int else None
        flags = (message.get("case"), message.get("regex"))
        if type(search_id) is not int or not isinstance(query, str) or not 1 <= len(query) <= QUERY_MAX \
                or not all(type(flag) is bool for flag in flags):
            self.send_search_result(generation, reply_id, error="invalid window message: search needs an integer id, "
                                    f"a query of 1 to {QUERY_MAX} characters, and boolean case and regex")
            return
        request = {"roots": [[item["id"], item["path"]] for item in self.roots() if not item["missing"]],
                   "query": query, "case": flags[0], "regex": flags[1]}
        threading.Thread(target=self.run_search, args=(generation, search_id, request), daemon=True).start()

    def run_search(self, generation, search_id, request):
        """The search thread: starts the child, waits for its result and sends it while `generation` is current."""
        try:
            with self.search_lock:
                if generation != self.search_generation:
                    return
                process = self.search_process = subprocess.Popen(
                    self.search_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=self.env, start_new_session=True)
            try:
                stdout, stderr = process.communicate(json.dumps(request).encode(), timeout=SEARCH_KILL_S)
            except subprocess.TimeoutExpired:
                kill_group(process)
                stdout, stderr = process.communicate()
                sys.stderr.write(stderr.decode("utf-8", "replace"))
                self.send_search_result(generation, search_id, truncated=True,
                                        error=f"Search stopped after {SEARCH_KILL_S:g} s.")
                return
            finally:
                with self.search_lock:
                    if self.search_process is process:
                        self.search_process = None
            messages = stderr.decode("utf-8", "replace").strip().splitlines()
            sys.stderr.write("".join(f"{line}\n" for line in messages))
            try:
                reply = json.loads(stdout)
                if process.returncode != 0 or not isinstance(reply, dict) or not isinstance(reply["results"], list):
                    raise ValueError
            except (ValueError, KeyError):
                raise RuntimeError(messages[-1] if messages else f"search process exited with {process.returncode}")
            self.send_search_result(generation, search_id, reply["results"], bool(reply.get("truncated")),
                                    reply.get("error"))
        except Exception as error:
            self.send_search_result(generation, search_id, error=f"Search failed: {error}")

    # --- roots of the window ---

    def handle_roots(self, _message):
        self.forget()
        self.send_roots()
        for text in self.startup_errors:
            self.error(text)

    def handle_remove_root(self, message):
        root = message.get("root")
        match = [item for item in self.roots() if item["id"] == root]
        if not isinstance(root, str) or not match or not match[0]["removable"]:
            raise FilesError(f"root {root!r} cannot be removed")
        self.update_settings(lambda fresh: [path for path in fresh if f"added:{path}" != root])
        self.forget(root)
        self.send_roots()

    def handle_add_root(self, message):
        """Checks the path from the window (Panesmith's dialog does not) and adds it as a root."""
        def report(status, error=None):
            reply = {"type": "add_root", "status": status}
            if error:
                reply["error"] = error
                print(f"error: {error}", file=sys.stderr)
            self.send(reply)

        path = message.get("path")
        if not isinstance(path, str) or "\0" in path:
            return report("error", "invalid window message: path must be a string without \\0")
        if not os.path.isabs(path):
            return report("error", f"path {path!r} is not absolute")
        if not os.path.isdir(path):
            return report("error", f"{path} is not an existing folder")
        path = os.path.normpath(path)
        real = os.path.realpath(path)
        if any(os.path.realpath(root["path"]) == real for root in self.roots()):
            return report("exists")
        try:
            saved = self.update_settings(
                lambda fresh: None if any(os.path.realpath(item) == real for item in fresh) else [*fresh, path])
        except OSError as error:
            return report("error", f"cannot write {self.store}: {error.strerror or error}")
        except FilesError as error:
            return report("error", str(error))
        if saved is None:
            return report("exists")
        report("added")
        self.send_roots()

    def handle_tree_width(self, message):
        """Keeps the width of the tree from the window: checks first, then writes."""
        width = message.get("width", KEEP)
        if width is KEEP or (width is not None and not valid_tree_width(width)):
            raise FilesError(
                f"invalid window message: width must be null or an integer from {TREE_WIDTH_MIN} to {TREE_WIDTH_MAX}")
        try:
            self.update_settings(width=width)
        except OSError as error:
            raise FilesError(f"cannot write {self.store}: {error.strerror or error}") from error

    def handle_split(self, message):
        """Keeps the ratio of the splitter from the window: checks first, then writes."""
        split = message.get("split", KEEP)
        if split is KEEP or (split is not None and not valid_split(split)):
            raise FilesError(f"invalid window message: split must be null or a number from {SPLIT_MIN} to {SPLIT_MAX}")
        try:
            self.update_settings(split=split)
        except OSError as error:
            raise FilesError(f"cannot write {self.store}: {error.strerror or error}") from error

    # --- messages of the window ---

    def handle(self, message):
        handlers = {
            "roots": self.handle_roots, "list": self.handle_list, "unwatch": self.handle_unwatch,
            "open": self.handle_open, "close": self.handle_close, "save": self.handle_save,
            "add_root": self.handle_add_root, "remove_root": self.handle_remove_root,
            "tree_width": self.handle_tree_width, "split": self.handle_split, "search": self.handle_search,
        }
        kind = message.get("type") if isinstance(message, dict) else None
        handler = handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            self.error("invalid window message")
            return
        try:
            handler(message)
        except FilesError as error:
            self.error(str(error))
        except OSError as error:
            self.error(f"{error.filename or kind}: {error.strerror or error}")
        except UnicodeError:
            self.error("invalid window message: path is not valid text")

    # --- the thread ---

    def post(self, item):
        """From another thread: `("message", a window's message)`, `("sessions", [folders])` or
        `("sessions", [folders], {folder: kind})` (see `set_sessions`), or `None` (the end of the thread)."""
        self.inbox.put(item)
        try:
            os.write(self.wake_write, b"\0")
        except BlockingIOError:
            pass  # the pipe is full, the thread is awake already

    def dispatch(self, item):
        if item[0] == "message":
            self.handle(item[1])
        elif item[0] == "sessions":
            self.set_sessions(item[1], item[2] if len(item) > 2 else None)

    def serve(self):
        """The loop of the `Files` thread: `select` over the watcher and the pipe of `post`; ends at `None`."""
        while True:
            watched = [self.watcher.fd] if self.watcher.fd is not None else []
            ready, _, _ = select.select([self.wake_read, *watched], [], [], self.timeout())
            try:  # one error does not end the thread
                if self.watcher.fd is None or self.watcher.fd in ready:
                    self.on_events()
                if self.wake_read in ready:
                    try:
                        while os.read(self.wake_read, 4096):
                            pass
                    except BlockingIOError:
                        pass
                    while True:
                        try:
                            item = self.inbox.get_nowait()
                        except queue.Empty:
                            break
                        if item is None:
                            self.cancel_search()
                            return
                        self.dispatch(item)
                self.flush()
            except Exception as error:
                self.error(f"internal error: {error!r}")

    def close(self):
        self.cancel_search()
        self.watcher.close()
        for descriptor in (self.wake_read, self.wake_write):
            os.close(descriptor)
'''

SOURCES['cockpit.git'] = r'''"""Git of the cockpit: the repositories of the lead and of its open tasks, as tabs.

The Git part shows repositories as tabs: the graph of commits, branches, worktrees, stashes, WIP, a commit's details
and a file's diff. Reading runs `run_git` without a shell, only with subcommands of `READ_ONLY` (limit
`GIT_TIMEOUT_S`). Local actions of the window read only with `READ_ONLY` too and write only with `WRITE`: `checkout`,
`stash push`, `stash apply`, the check `check-ref-format` of a name and `branch -d|-D` (limit `WRITE_TIMEOUT_S`).
Network commands are `fetch --all --prune`, `push`, deleting a remote branch (`push
--force-with-lease=<ref>:<sha> <remote> --delete`) and a fast-forward pull only (the tab's current branch `pull
--ff-only --no-rebase <remote> <merge>`, another branch `fetch <remote> <merge>:refs/heads/<branch>`): they run
directly, without a terminal, in a thread of their own (`act_net`) and a process group of their own; the limit and
the end of `serve` end the whole group. `branch`, `fetch`, `push`, `pull` and `config --get core.sshCommand` pass only
in the shapes of `SHAPES`; another shape, `reset`, `stash pop` and `stash drop` `run_git` never runs.
Tabs come from the roots of the Files part (`session:` and `added:`) and from the repositories opened with “+”. The
opened repositories, the active tab, the ratio of the splitter and the layout of the window are kept in `git.json`
in the window's folder (`{"repos": [paths], "active"?: path, "split"?: number, "layout"?: {"refs": int, "graph":
int, "side": bool}}`); only `Git` reads and writes it.

`Git.serve` runs in a thread of its own: it waits for messages of `post` and watches the active tab (`tick`, every
`WATCH_S` and `STATUS_S`). It sends `git_state` only when it differs from the last one sent for that tab. `send` is
called from the `Git` thread and the main thread, so it is under a lock.

Protocol: one JSON message per line. `repo` is a tab's `id` (the toplevel path of the repository), `ref` the SHA of a
commit or stash, or `WIP`. `time` is Unix time in seconds.

From the window:
- `git_tabs`: answers `git_tabs`;
- `git_open` (`repo`, `limit`): `limit` is 300 to 1500, a multiple of 300; keeps the active tab, answers `git_state`;
- `git_commit` (`repo`, `ref`): answers `git_commit`;
- `git_diff` (`repo`, `ref`, `path`): `path` is in the list of files the backend computes for `ref`; answers
  `git_diff`;
- `git_add_repo` (`path`): an absolute folder in a git work tree; answers `git_add_repo` and with `added` also
  `git_tabs`;
- `git_close_repo` (`repo`): only an `opened` tab; answers `git_tabs`;
- `git_split` (`split`: `null` or a number from 0.15 to 0.85): keeps the ratio of the splitter; no answer when valid;
- `git_layout` (`refs`: an integer from 60 to 400, `graph`: an integer from 40 to 600, `side`: `bool`, `true` is a
  folded left bar): keeps the layout of the graph; no answer when valid;
- actions, each answers `git_action`: `git_checkout` (`repo`, `kind` `local`|`remote`, `name`), `git_stash_checkout`
  (the same fields), `git_stash` (`repo`), `git_apply_stash` (`repo`, `sha`), `git_fetch` (`repo`), `git_push`
  (`repo`, `name`, `mode` `push`|`upstream`|`lease`, `confirmed`), `git_pull` (`repo`, `name`), `git_delete_branch`
  (`repo`, `kind` `local`|`remote`, `name`, `force`, `confirmed`). A message whose `repo` is no string is a
  `git_error`. An action is refused while another runs. Checkout, stash, apply and a local delete run in the same
  thread; when they wrote, a full `git_state` follows. Fetch, push, pull and deleting a remote branch run in a
  thread of their own; `git_action` comes after they end, then a full `git_state` of the tab while it is open. A
  delete refuses a protected branch and a branch checked out in a worktree. A pull checks only its input (an unknown
  branch, a branch without an upstream on a remote); git decides the rest and the window shows its error.

To the window:
- `git_tabs` (`tabs`: a list of `id`, `label`, `path`, `source` `session`|`added`|`opened`, `closable`; `active`,
  `split`, `layout` (`{refs, graph, side}`): the kept values or `null`; `ready`: `false` until `Git` got the first
  roots);
- `git_state` (`repo`, `limit`, `more`, `head` `{sha, branch}`, `wip`, `worktrees`, `local`, `remote`, `tags`,
  `stashes`, `commits`); `tags` is a list of `{name, sha}` of the tags whose `sha` (the commit the tag points to) is
  in `commits`; `head.sha` is `null` in a repository without a commit and `head.branch` with a detached HEAD; an item
  of `local` has `push_remote` (the remote of a push, or `null`) and `push_mode` (the allowed modes: `push`,
  `upstream`, `lease`); `pull` is `true` when the branch has an upstream on a remote (not a local branch) that is not
  `gone`; then `pull_remote` and `pull_merge` (e.g. `refs/heads/main`) are the remote and merge ref of the upstream,
  else `null`;
- `git_commit` (`repo`, `ref`, `kind` `commit`|`stash`|`wip`, `sha`, `subject`, `body`, `author`, `email`, `date`,
  `parents`, `path`, `files`, `truncated`); `files` is a list of `path`, `old_path`, `status`
  `A`|`M`|`D`|`R`|`T`|`U`|`?`, `added`, `deleted`, `binary`; for `wip` `subject`, `body`, `author`, `email` and `date`
  are `null` and `path` is the worktree;
- `git_diff` (`repo`, `ref`, `path`, `old_path`, `status`, `binary`, `text` from its first `@@` line, `truncated`);
- `git_add_repo` (`status` `added`|`exists`|`error`, with `error`);
- `git_action` (`repo`, `action`, `ok`, `message`, `command`, `offer`): `offer` is `stash_checkout`, `force_delete` or
  `null`; the `message` of a network action is its last `MAX_ERROR_LINES` lines of git's output at most;
- `git_error` (`error`, optionally `repo`): an error of Git; only an error with `repo` goes away with the next
  successful `git_state` of that tab.

From the main thread (`post`): `("message", a window's message)` and `("roots", [...])`; `None` ends the thread. The
thread of a network action sends its result to itself through `post` (`("done", ...)`).
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

MESSAGE_TYPES = ("git_tabs", "git_open", "git_commit", "git_diff", "git_add_repo", "git_close_repo", "git_split",
                 "git_layout", "git_checkout", "git_stash_checkout", "git_stash", "git_apply_stash", "git_fetch", "git_push",
                 "git_pull", "git_delete_branch")
READ_ONLY = ("rev-parse", "log", "for-each-ref", "worktree list", "stash list", "status", "show", "diff", "diff-tree",
             "cat-file", "remote", "config")
WRITE = ("checkout", "stash push", "stash apply", "check-ref-format", "branch", "fetch", "push", "pull")
NETWORK = ("fetch", "push", "pull")
NETWORK_ENV = ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
DEFAULT_LIMIT = 300
MAX_LIMIT = 1500
MAX_FILES = 2000
MAX_DIFF = 512 * 1024
MAX_MESSAGE = 1_000_000
MAX_BODY = 100_000
GIT_TIMEOUT_S = 10.0
WRITE_TIMEOUT_S = 120.0
MAX_ERROR_LINES = 20
WATCH_S = 1.0
STATUS_S = 3.0
SPLIT_MIN = 0.15
SPLIT_MAX = 0.85
REFS_MIN, REFS_MAX = 60, 400
GRAPH_MIN, GRAPH_MAX = 40, 600
EMPTY_TREE = {40: "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
              64: "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b426cc0ca6cad8b3"}
SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
HEAD_REF = re.compile(r"refs/heads/[^\s:?*\[\\^~\x00-\x1f\x7f]+")
LEASE_DELETE = re.compile(rf"--force-with-lease=(?P<ref>{HEAD_REF.pattern}):(?:[0-9a-f]{{40}}|[0-9a-f]{{64}})")
PROTECTED = re.compile(r"main|master|release/.*", re.DOTALL)
ZERO = re.compile(r"0+")
SEP = "\x1f"
NOT_A_REPO = ("not a git repository", "must be run in a work tree")
LOG_FORMAT = SEP.join(["%H", "%P", "%an", "%at", "%s"])
STATUS_LETTERS = {"A": "A", "M": "M", "D": "D", "R": "R", "T": "T", "U": "U"}


class GitError(Exception):
    """An error the window shows the user; `repo` is the tab it is about."""

    def __init__(self, text, repo=None):
        super().__init__(text)
        self.repo = repo


def valid_split(value):
    """The ratio of the splitter: a number (not a `bool`) from `SPLIT_MIN` to `SPLIT_MAX`."""
    return type(value) in (int, float) and math.isfinite(value) and SPLIT_MIN <= value <= SPLIT_MAX


def valid_layout(value):
    """The layout of the window: `refs` and `graph` are `int` (not `bool`) within the column limits, `side` a `bool`."""
    return (isinstance(value, dict) and set(value) == {"refs", "graph", "side"}
            and type(value["refs"]) is int and REFS_MIN <= value["refs"] <= REFS_MAX
            and type(value["graph"]) is int and GRAPH_MIN <= value["graph"] <= GRAPH_MAX
            and type(value["side"]) is bool)


def tags_of(tags, commits):
    """The tags whose `sha` is among `commits`."""
    shas = {commit["sha"] for commit in commits}
    return [tag for tag in tags if tag["sha"] in shas]


def valid_limit(value):
    return type(value) is int and DEFAULT_LIMIT <= value <= MAX_LIMIT and value % DEFAULT_LIMIT == 0


def same_path(first, second):
    return os.path.realpath(first) == os.path.realpath(second)


def atomic_write(target, data):
    """Writes `data` through a temporary file in the target's folder and `os.replace`; on an error it goes."""
    directory, name = os.path.split(target)
    descriptor, temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def size_of(message):
    return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))


def text_of(data):
    return data.decode("utf-8", "replace")


def parse_status(data):
    """`{oid, head, entries}` from `git status --porcelain=v2 --branch -z`; `entries` is a list of `(kind, XY, path)`,
    kind `1`, `2` (rename), `u` (conflict) or `?`. Ignored files are left out."""
    records = text_of(data).split("\0")
    result = {"oid": None, "head": None, "entries": []}
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if record.startswith("# branch.oid "):
            oid = record[len("# branch.oid "):]
            result["oid"] = None if oid == "(initial)" else oid
        elif record.startswith("# branch.head "):
            head = record[len("# branch.head "):]
            result["head"] = None if head == "(detached)" else head
        elif record.startswith("1 "):
            fields = record.split(" ", 8)
            result["entries"].append(("1", fields[1], fields[8]))
        elif record.startswith("2 "):
            fields = record.split(" ", 9)
            result["entries"].append(("2", fields[1], fields[9]))
            index += 1  # the original path
        elif record.startswith("u "):
            fields = record.split(" ", 10)
            result["entries"].append(("u", fields[1], fields[10]))
        elif record.startswith("? "):
            result["entries"].append(("?", "??", record[2:]))
    return result


def parse_worktrees(text):
    """A list of `{path, sha, branch, main}` from `git worktree list --porcelain` without `prunable` and `bare`."""
    found = []
    for index, block in enumerate(text.strip().split("\n\n")):
        item = {"path": None, "sha": None, "branch": None, "main": index == 0, "skip": False}
        for line in block.split("\n"):
            key, _, value = line.partition(" ")
            if key == "worktree":
                item["path"] = value
            elif key == "HEAD" and not ZERO.fullmatch(value):
                item["sha"] = value
            elif key == "branch":
                item["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
            elif key in ("prunable", "bare"):
                item["skip"] = True
        if item["path"] and not item["skip"]:
            found.append({name: item[name] for name in ("path", "sha", "branch", "main")})
    return found


def parse_track(track):
    """`(ahead, behind, gone)` from `%(upstream:track)`: `[ahead 1, behind 2]`, `[gone]` or empty."""
    ahead = re.search(r"ahead (\d+)", track)
    behind = re.search(r"behind (\d+)", track)
    return int(ahead.group(1)) if ahead else 0, int(behind.group(1)) if behind else 0, "gone" in track


def parse_changes(data):
    """A list of `{path, old_path, status, added, deleted, binary}` from `git diff --raw --numstat -z -M`. The `--raw`
    records come first (starting with `:`), then `--numstat` (`added<TAB>deleted<TAB>path`; for a rename the path is
    empty and the old and new follow)."""
    tokens = text_of(data).split("\0")
    files, numstat, index = [], [], 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.startswith(":"):
            status = token.split(" ")[-1][:1]
            old = None
            if status in ("R", "C"):
                old, path = tokens[index], tokens[index + 1]
                index += 2
            else:
                path = tokens[index]
                index += 1
            files.append({"path": path, "old_path": old if status == "R" else None,
                          "status": STATUS_LETTERS.get(status, "M"), "added": None, "deleted": None, "binary": False})
        elif token:
            added, deleted, path = token.split("\t", 2)
            if path == "":
                path = tokens[index + 1]
                index += 2
            numstat.append((path, added, deleted))
    counts = {path: (added, deleted) for path, added, deleted in numstat}
    for item in files:
        added, deleted = counts.get(item["path"], (None, None))
        if added == "-":
            item["binary"] = True
        elif added is not None:
            item["added"], item["deleted"] = int(added), int(deleted)
    return files


def diff_text(data):
    """The diff from its first `@@` line (without headers); empty when there is no hunk."""
    text = text_of(data)
    if text.startswith("@@ "):
        return text
    at = text.find("\n@@ ")
    return text[at + 1:] if at >= 0 else ""


def cut_text(text, limit):
    """`(text, cut)`: at most `limit` bytes of UTF-8, cut at the end of a line."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    cut = data[:limit].decode("utf-8", "ignore")
    newline = cut.rfind("\n")
    return (cut[:newline + 1] if newline >= 0 else cut), True


def is_protected(name):
    """A protected branch: `main`, `master` or `release/*`; a push to it needs a confirmation, it cannot be deleted."""
    return PROTECTED.fullmatch(name) is not None


def valid_remote(value):
    """A remote for a network command: a nonempty string, not starting with `-`, without `\\0`."""
    return isinstance(value, str) and value != "" and not value.startswith("-") and "\0" not in value


def head_ref_pair(value):
    """`refs/heads/N:refs/heads/N` (the same `N` on both sides)."""
    source, colon, target = value.partition(":")
    return colon == ":" and source == target and HEAD_REF.fullmatch(source) is not None


def push_shape(args):
    """Four shapes of a push: `<remote> <refspec>`, `-u <remote> <refspec>`, `--force-with-lease --force-if-includes
    <remote> <refspec>` and `--force-with-lease=refs/heads/N:<sha> <remote> --delete refs/heads/N` (same `N`, hex `sha`)."""
    rest = args[1:]
    if len(rest) == 2:
        return valid_remote(rest[0]) and head_ref_pair(rest[1])
    if len(rest) == 3 and rest[0] == "-u":
        return valid_remote(rest[1]) and head_ref_pair(rest[2])
    if len(rest) == 4 and rest[2] == "--delete":
        lease = LEASE_DELETE.fullmatch(rest[0])
        return lease is not None and lease["ref"] == rest[3] and valid_remote(rest[1])
    if len(rest) == 4 and rest[:2] == ["--force-with-lease", "--force-if-includes"]:
        return valid_remote(rest[2]) and head_ref_pair(rest[3])
    return False


def pull_shape(args):
    """The shape of a pull: `--ff-only --no-rebase <remote> refs/heads/N` (the current branch)."""
    return (len(args) == 5 and args[1:3] == ["--ff-only", "--no-rebase"] and valid_remote(args[3])
            and HEAD_REF.fullmatch(args[4]) is not None)


def fetch_shape(args):
    """Shapes of a fetch: `--all --prune` and `<remote> refs/heads/M:refs/heads/N` (moving a branch not checked out)."""
    if args == ["fetch", "--all", "--prune"]:
        return True
    if len(args) != 3 or not valid_remote(args[1]):
        return False
    source, colon, target = args[2].partition(":")
    return colon == ":" and HEAD_REF.fullmatch(source) is not None and HEAD_REF.fullmatch(target) is not None


# Subcommands that allow only these shapes; `remote` only without arguments.
SHAPES = {
    "remote": lambda args: len(args) == 1,
    "config": lambda args: args == ["config", "--get", "core.sshCommand"],
    "branch": lambda args: len(args) == 4 and args[1] in ("-d", "-D") and args[2] == "--end-of-options" and args[3] != "",
    "fetch": fetch_shape,
    "push": push_shape,
    "pull": pull_shape,
}


def tail_text(message, output):
    """The last `MAX_ERROR_LINES` lines at most of stderr and stdout (a network command writes mostly to stderr)."""
    lines = [line for line in (message + "\n" + text_of(output)).splitlines() if line.strip()]
    return "\n".join(lines[-MAX_ERROR_LINES:])


def error_text(message, output=b""):
    """The text of a git error for the toast: stderr, else stdout; at most `MAX_ERROR_LINES` lines."""
    text = message.strip() or text_of(output).strip()
    lines = text.splitlines()
    return "\n".join(lines[:MAX_ERROR_LINES]) if lines else "git failed without a message"


def tab_labels(paths):
    """A tab is named by the last part of its path; when names clash, `<parent>/<name>`."""
    names = [os.path.basename(path.rstrip("/")) or path for path in paths]
    labels = []
    for path, name in zip(paths, names):
        if names.count(name) > 1:
            parent = os.path.basename(os.path.dirname(path.rstrip("/")))
            name = f"{parent}/{name}" if parent else name
        labels.append(name)
    return labels


class Git:
    def __init__(self, store, send, env=None, clock=time.monotonic):
        self.store = Path(store)  # `git.json` in the window's folder
        self.send = send
        self.clock = clock
        self.env = {"HOME": os.path.expanduser("~"), "PATH": DEFAULT_PATH, **(env or {}),
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_PAGER": "cat", "LC_ALL": "C"}
        self.timeout = GIT_TIMEOUT_S
        self.write_timeout = WRITE_TIMEOUT_S
        self.watch_s = WATCH_S
        self.status_s = STATUS_S
        self.roots = None  # `[{id, path, missing}]` from `Files`; `None` until the first message
        self.repos, self.active, self.split, self.layout = [], None, None, None  # the kept settings
        self.startup_errors = []
        self.tabs = []
        self.last_tabs = None  # the last `git_tabs` sent
        self.watched = None  # the state of the watched (active) tab
        self.limits = {}  # tab `id` -> its last `limit`
        self.last_sent = {}  # tab `id` -> the last `git_state` sent
        self.errors = {}  # tab `id` -> the last error text of watching
        self.root_errors = {}  # root path -> the last error text finding its toplevel
        self.toplevels = {}  # root path -> the toplevel of the last successful try
        self.operation = False  # `True` while a network action runs
        self.wrote = False  # `True` when an action wrote (then `git_state` follows)
        self.inbox = queue.Queue()
        self.net_lock = threading.Lock()  # guards `net_process` and `closing`
        self.net_process = None  # the running network git
        self.closing = False  # `True` after `serve` ended: no network git starts any more

    # --- running git ---

    def run_git(self, args, cwd, limit=None, ok=(0,), result=False):
        """`(stdout as bytes, cut)`. Runs `git <args>` without a shell in `cwd`; the subcommand must be in `READ_ONLY`
        or `WRITE` and its shape in `SHAPES`. `limit` is the most bytes of stdout (then the process ends), `ok` the exit
        codes of success. A write has the limit `write_timeout`. A network command (`NETWORK`) runs in a process group
        of its own and its limit ends the whole group. With `result` it returns `(code, stdout, stderr)` and raises no
        error for a bad code."""
        sub = args[0]
        if sub in ("worktree", "stash"):
            sub = f"{sub} {args[1]}"
        if sub not in READ_ONLY and sub not in WRITE or sub in SHAPES and not SHAPES[sub](args):
            raise GitError(f"git {' '.join(args) if sub in SHAPES else sub} is not allowed")
        timeout = self.write_timeout if sub in WRITE else self.timeout
        if not os.path.isdir(cwd):
            raise GitError(f"{cwd} does not exist")
        network = sub in NETWORK
        env = self.network_env(cwd) if network else self.env
        command = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args]
        timed_out = threading.Event()
        with tempfile.TemporaryFile() as errors:
            try:
                with self.net_lock:
                    if network and self.closing:
                        raise GitError("The backend is stopping.")
                    process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=errors, start_new_session=network)
                    if network:
                        self.net_process = process
            except FileNotFoundError as error:
                raise GitError("git is not installed or is not in PATH") from error
            except OSError as error:
                raise GitError(f"cannot start git: {error.strerror or error}") from error

            def expire():
                timed_out.set()
                try:
                    if network:
                        os.killpg(process.pid, signal.SIGKILL)  # git and `ssh`, helpers and hooks
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass

            timer = threading.Timer(timeout, expire)
            timer.start()
            try:
                data = process.stdout.read() if limit is None else process.stdout.read(limit + 1)
                cut = limit is not None and len(data) > limit
                if cut:
                    process.kill()
                    data = data[:limit]
                code = process.wait()
            finally:
                timer.cancel()
                process.stdout.close()
                with self.net_lock:
                    if self.net_process is process:
                        self.net_process = None
            if timed_out.is_set():
                raise GitError(f"git {sub} did not finish within {timeout:g} s")
            errors.seek(0)
            message = text_of(errors.read()).strip()
        if result:
            return code, data, message
        if code not in ok and not cut:
            raise GitError(f"git {sub} failed: {message.splitlines()[0] if message else f'exit code {code}'}")
        return data, cut

    def stop_net(self):
        """The end of the backend: ends the process group of a running network git and allows no other."""
        with self.net_lock:
            self.closing = True
            if self.net_process is not None:
                try:
                    os.killpg(self.net_process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def network_env(self, cwd):
        """The environment of a network command: `self.env` with `NETWORK_ENV` from the backend's environment;
        `GIT_SSH_COMMAND` with `BatchMode` only when the environment has none and the repository no `core.sshCommand`."""
        env = dict(self.env)
        for name in NETWORK_ENV:
            if name in os.environ:
                env[name] = os.environ[name]
        if "GIT_SSH_COMMAND" in os.environ:
            env["GIT_SSH_COMMAND"] = os.environ["GIT_SSH_COMMAND"]
        elif not self.git_text(cwd, "config", "--get", "core.sshCommand", ok=(0, 1)).strip():
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
        return env

    def git(self, cwd, *args, **options):
        return self.run_git(list(args), cwd, **options)[0]

    def git_text(self, cwd, *args, **options):
        return text_of(self.git(cwd, *args, **options))

    # --- kept settings ---

    def read_store(self):
        """`(repos, active, split, layout)` from the kept settings; a missing file gives defaults, an invalid one a `GitError`."""
        path = self.store
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], None, None, None
        except (OSError, ValueError) as error:
            raise GitError(f"cannot read {path}: {error}; fix or delete the file") from error
        repos, active, split, layout = data.get("repos") if isinstance(data, dict) else None, None, None, None
        if isinstance(data, dict):
            active, split, layout = data.get("active"), data.get("split"), data.get("layout")
        valid = (isinstance(repos, list) and all(isinstance(item, str) and os.path.isabs(item) for item in repos)
                 and (active is None or (isinstance(active, str) and os.path.isabs(active)))
                 and (split is None or valid_split(split)) and (layout is None or valid_layout(layout)))
        if not valid:
            raise GitError(f"{path} must contain {{\"repos\": [absolute paths], \"active\"?: absolute path, "
                           f"\"split\"?: number from {SPLIT_MIN} to {SPLIT_MAX}, \"layout\"?: {{\"refs\": integer from {REFS_MIN} to "
                           f"{REFS_MAX}, \"graph\": integer from {GRAPH_MIN} to {GRAPH_MAX}, \"side\": boolean}}}}; "
                           "fix or delete the file")
        return list(dict.fromkeys(repos)), active, split, layout

    def start(self):
        try:
            self.repos, self.active, self.split, self.layout = self.read_store()
        except GitError as error:
            self.startup_errors.append(str(error))

    def update_store(self, change):
        """Under a lock of the settings' folder reads them again, calls `change(repos, active, split, layout)` (which
        returns the new four, or `None` for no write) and writes the whole object atomically."""
        directory = self.store.parent
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            fresh = self.read_store()
            changed = change(*fresh)
            if changed is None:
                self.repos, self.active, self.split, self.layout = fresh
                return False
            repos, active, split, layout = changed
            data = {"repos": repos}
            if active is not None:
                data["active"] = active
            if split is not None:
                data["split"] = split
            if layout is not None:
                data["layout"] = layout
            try:
                atomic_write(str(self.store), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            except OSError as error:
                raise GitError(f"cannot write {self.store}: {error.strerror or error}") from error
            self.repos, self.active, self.split, self.layout = repos, active, split, layout
            return True
        finally:
            os.close(descriptor)

    # --- tabs ---

    def error(self, text, repo=None):
        print(f"error: git: {text}", file=sys.stderr)
        message = {"type": "git_error", "error": text}
        if repo is not None:
            message["repo"] = repo
        self.send(message)

    def toplevel(self, path):
        """The toplevel of the repository `path` is in; `None` when it is in none. A linked worktree is its main
        worktree's: one repository is one tab, its worktrees are in it. A main worktree that is bare or gone keeps the
        linked worktree's toplevel."""
        try:
            lines = self.git_text(path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir",
                                  "--git-common-dir").splitlines()
        except GitError as error:
            if any(text in str(error) for text in NOT_A_REPO):
                return None
            raise
        if len(lines) < 3 or not lines[0].strip():
            return None
        top, gitdir, common = lines[0].strip(), lines[1].strip(), lines[2].strip()
        top = os.path.realpath(top)
        if os.path.realpath(gitdir) == os.path.realpath(common):
            return top
        main = [item for item in parse_worktrees(self.git_text(path, "worktree", "list", "--porcelain")) if item["main"]]
        if main and os.path.isdir(main[0]["path"]):
            return os.path.realpath(main[0]["path"])
        return top

    def compute_tabs(self):
        """Tabs in this order: the session roots, the added roots, the repositories opened with “+”; the same toplevel
        is one tab with the `source` of its first source. A linked worktree's toplevel is its repository's (`toplevel`):
        a repository is one tab, however many of its worktrees are roots."""
        sources = []
        for prefix, source in (("session:", "session"), ("added:", "added")):
            for root in self.roots or []:
                if root["id"].startswith(prefix) and not root["missing"]:
                    sources.append((root["path"], source))
        sources.extend((path, "opened") for path in self.repos)
        found = {}
        for path, source in sources:
            if not os.path.isdir(path):
                continue
            try:
                top = self.toplevel(path)
            except GitError as error:
                # A git error (not “no repository”) does not hide the tab: the toplevel of the last success stays.
                top = self.toplevels.get(path)
                if self.root_errors.get(path) != str(error):
                    self.root_errors[path] = str(error)
                    self.error(f"{path}: {error}")
            else:
                self.root_errors.pop(path, None)
                self.toplevels[path] = top
            if top is not None and top not in found:
                found[top] = source
        labels = tab_labels(list(found))
        return [{"id": top, "label": label, "path": top, "source": source, "closable": source == "opened"}
                for (top, source), label in zip(found.items(), labels)]

    def effective_active(self):
        ids = [tab["id"] for tab in self.tabs]
        if self.active in ids:
            return self.active
        return ids[0] if ids else None

    def tabs_message(self):
        return {"type": "git_tabs", "tabs": self.tabs, "active": self.effective_active(), "split": self.split,
                "layout": self.layout, "ready": self.roots is not None}

    def send_tabs(self, force=False):
        message = self.tabs_message()
        if force or message != self.last_tabs:
            self.last_tabs = message
            self.send(message)

    def tab(self, repo):
        for tab in self.tabs:
            if tab["id"] == repo:
                return tab
        raise GitError(f"unknown repository {repo!r}")

    def refresh_tabs(self):
        """Computes the tabs again after the sources changed. A watched tab that went is replaced by the first: sends
        `git_tabs` and the `git_state` of the new one."""
        self.tabs = self.compute_tabs()
        previous = self.watched["repo"] if self.watched else None
        ids = [tab["id"] for tab in self.tabs]
        for repo in [repo for repo in self.last_sent if repo not in ids]:
            self.last_sent.pop(repo, None)
            self.errors.pop(repo, None)
        self.send_tabs()
        if previous is not None and previous not in ids:
            self.watched = None
            replacement = self.effective_active()
            if replacement is not None:
                try:
                    self.open_repo(replacement, self.limits.get(replacement, DEFAULT_LIMIT), save=False)
                except GitError as error:
                    self.error(str(error), replacement)

    def set_roots(self, roots):
        self.roots = roots
        self.refresh_tabs()

    # --- the state of a tab ---

    def read_status(self, cwd):
        return parse_status(self.git(cwd, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"))

    def list_worktrees(self, tab):
        return parse_worktrees(self.git_text(tab["path"], "worktree", "list", "--porcelain"))

    def list_refs(self, tab):
        fmt = SEP.join(["%(refname)", "%(objectname)", "%(upstream)", "%(upstream:track)", "%(upstream:remotename)",
                        "%(upstream:remoteref)", "%(*objectname)"])
        out = self.git_text(tab["path"], "for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes", "refs/tags")
        local, remote, tags, upstream_remotes = [], [], [], []
        for line in out.splitlines():
            ref, sha, upstream, track, upstream_remote, upstream_ref, target = line.split(SEP)
            if ref.startswith("refs/heads/"):
                ahead, behind, gone = parse_track(track)
                for prefix in ("refs/remotes/", "refs/heads/"):
                    if upstream.startswith(prefix):
                        upstream = upstream[len(prefix):]
                        break
                local.append({"name": ref[len("refs/heads/"):], "sha": sha, "upstream": upstream or None,
                              "ahead": ahead, "behind": behind, "gone": gone})
                upstream_remotes.append((upstream_remote, upstream_ref))
            elif ref.startswith("refs/remotes/"):
                name = ref[len("refs/remotes/"):]
                if name.endswith("/HEAD"):
                    continue
                remote.append({"name": name, "sha": sha, "remote": name.split("/", 1)[0]})
            elif ref.startswith("refs/tags/"):
                tags.append({"name": ref[len("refs/tags/"):], "sha": target or sha})
        remotes = sorted(self.git_text(tab["path"], "remote").split())
        for item, (upstream_remote, upstream_ref) in zip(local, upstream_remotes):
            item["push_remote"], item["push_mode"] = self.push_facts(item, upstream_remote, remotes)
            item["pull"], item["pull_remote"], item["pull_merge"] = self.pull_facts(item, upstream_remote, upstream_ref)
        return local, remote, tags

    @staticmethod
    def push_facts(item, upstream_remote, remotes):
        """`(remote, modes)` of a push of branch `item` to `<remote>/<name>`. The remote is the upstream's, else `origin`,
        else the only remote; an upstream that is a local branch (`upstream_remote` `.`) counts as no remote and no `-u`.
        Modes: `upstream` (`-u`, the branch has no upstream), `push`, `lease` (upstream `<remote>/<name>`, the branch
        diverged and is not protected)."""
        if upstream_remote and upstream_remote != ".":
            remote = upstream_remote
        elif "origin" in remotes:
            remote = "origin"
        else:
            remote = remotes[0] if len(remotes) == 1 else None
        if remote is None:
            return None, []
        if not item["upstream"]:
            return remote, ["upstream"]
        modes = ["push"]
        if (upstream_remote == remote and item["upstream"] == f"{remote}/{item['name']}" and item["ahead"]
                and item["behind"] and not is_protected(item["name"])):
            modes.append("lease")
        return remote, modes

    @staticmethod
    def pull_facts(item, upstream_remote, upstream_ref):
        """`(pull, remote, merge)`: a pull of the branch from its upstream `<remote> <merge>`. A branch without an
        upstream, with a `gone` upstream or a local upstream (`upstream_remote` `.`) has no pull."""
        if (item["upstream"] and not item["gone"] and valid_remote(upstream_remote) and upstream_remote != "."
                and HEAD_REF.fullmatch(upstream_ref) is not None):
            return True, upstream_remote, upstream_ref
        return False, None, None

    def list_stashes(self, tab):
        fmt = SEP.join(["%H", "%P", "%gd", "%gs", "%ct"])
        stashes = []
        for line in self.git_text(tab["path"], "stash", "list", f"--format={fmt}").splitlines():
            sha, parents, ref, message, seconds = line.split(SEP)
            stashes.append({"ref": ref, "sha": sha, "base": parents.split(" ")[0] if parents else None,
                            "message": message, "time": int(seconds)})
        return stashes

    def list_commits(self, tab, head, worktrees, limit):
        revisions = ["HEAD"] if head["sha"] else []
        revisions += [item["sha"] for item in worktrees if item["sha"] and item["sha"] != head["sha"]]
        out = self.git(tab["path"], "log", "--date-order", "--no-show-signature", f"-n{limit + 1}", "-z",
                       f"--format={LOG_FORMAT}", "--branches", "--remotes", "--end-of-options", *revisions, "--")
        commits = []
        for record in text_of(out).split("\0"):
            if not record:
                continue
            sha, parents, author, seconds, subject = record.split(SEP, 4)
            commits.append({"sha": sha, "parents": parents.split(" ") if parents else [], "author": author[:100],
                            "time": int(seconds), "subject": subject[:300]})
        return commits[:limit], len(commits) > limit

    def build_state(self, tab, limit, full=True, status=None):
        """The full `git_state` of a tab. `full` is `False` for a change of `wip`: the `changes` of the other worktrees
        stay from the last message. `changes` is `None` when `git status` of that worktree failed."""
        repo = tab["id"]
        status = status or self.read_status(tab["path"])
        wip = len(status["entries"])
        head = {"sha": status["oid"], "branch": status["head"]}
        previous = {item["path"]: item["changes"] for item in (self.last_sent.get(repo) or {}).get("worktrees", [])}
        worktrees = []
        for item in self.list_worktrees(tab):
            current = same_path(item["path"], tab["path"])
            if current:
                changes = wip
            elif full or item["path"] not in previous:
                try:
                    changes = len(self.read_status(item["path"])["entries"])
                except GitError as error:
                    print(f"error: git: {error}", file=sys.stderr)
                    changes = None
            else:
                changes = previous[item["path"]]
            worktrees.append({**item, "current": current, "changes": changes})
        local, remote, tags = self.list_refs(tab)
        commits, more = self.list_commits(tab, head, worktrees, limit)
        return {"type": "git_state", "repo": repo, "limit": limit, "more": more, "head": head, "wip": wip,
                "worktrees": worktrees, "local": local, "remote": remote, "tags": tags_of(tags, commits),
                "stashes": self.list_stashes(tab), "commits": commits}

    def fit_state(self, state):
        """Shortens `commits` when the message is over the window's limit, and keeps only `tags` with a SHA among them."""
        while size_of(state) > MAX_MESSAGE and state["commits"]:
            state["commits"] = state["commits"][:len(state["commits"]) // 2]
            state["more"] = True
        state["tags"] = tags_of(state["tags"], state["commits"])
        return state

    def watch_paths(self, tab):
        gitdir, common = self.git_text(tab["path"], "rev-parse", "--absolute-git-dir", "--git-common-dir").splitlines()
        return gitdir, os.path.normpath(os.path.join(tab["path"], common))

    @staticmethod
    def fingerprint(paths):
        """A fingerprint of the files whose change changes the state of a tab; runs no git."""
        gitdir, common = paths
        parts = []

        def add(path):
            try:
                info = os.stat(path)
            except OSError:
                parts.append((path, None, None))
            else:
                parts.append((path, info.st_mtime_ns, info.st_size))

        for path in (os.path.join(gitdir, "HEAD"), os.path.join(gitdir, "index"), os.path.join(common, "packed-refs"),
                     os.path.join(common, "worktrees")):
            add(path)
        for directory, names, files in os.walk(os.path.join(common, "refs")):
            names.sort()
            for name in sorted(files):
                add(os.path.join(directory, name))
        return parts

    def open_repo(self, repo, limit, save=True):
        """`git_open`: the active tab, a full `git_state`; from now on only it is watched."""
        tab = self.tab(repo)
        self.limits[repo] = limit
        paths = self.watch_paths(tab)
        fingerprint = self.fingerprint(paths)
        status = self.read_status(tab["path"])
        state = self.fit_state(self.build_state(tab, limit, status=status))
        self.watched = {"repo": repo, "paths": paths, "fingerprint": fingerprint, "wip": state["wip"],
                        "status_at": self.clock(), "retry_at": 0.0}
        self.errors.pop(repo, None)
        self.last_sent[repo] = state
        self.send(state)
        if save and self.active != repo:
            self.update_store(lambda repos, active, split, layout: (repos, repo, split, layout))

    # --- detail a diff ---

    def commit_ref(self, tab, ref):
        """`"WIP"` or the SHA of a commit in lowercase; another value is an error."""
        if ref == "WIP":
            return ref
        if not isinstance(ref, str) or not SHA.fullmatch(ref):
            raise GitError(f"invalid ref {ref!r}")
        ref = ref.lower()
        kind = self.git_text(tab["path"], "cat-file", "-t", "--end-of-options", ref).strip()
        if kind != "commit":
            raise GitError(f"{ref} is not a commit")
        return ref

    def empty_tree(self, tab, sha=None):
        if sha:
            return EMPTY_TREE[len(sha)]
        try:
            fmt = self.git_text(tab["path"], "rev-parse", "--show-object-format").strip()
        except GitError:
            fmt = "sha1"
        return EMPTY_TREE[64 if fmt == "sha256" else 40]

    def change_list(self, tab, ref):
        """`(source, files, cut, status)`: the source is `("diff", base, ref)` for a commit, or `("wip", base)`;
        `status` is the output of `git status` for WIP, else `None`."""
        options = ["--raw", "--numstat", "-z", "-M", "--no-ext-diff", "--no-textconv", "--no-color"]
        if ref == "WIP":
            head = self.read_status(tab["path"])
            base = head["oid"] or self.empty_tree(tab)
            tracked = parse_changes(self.git(tab["path"], "diff", *options, "--end-of-options", base, "--"))
            untracked = [{"path": path, "old_path": None, "status": "?", "added": None, "deleted": None, "binary": False}
                         for kind, _xy, path in head["entries"] if kind == "?"]
            conflicts = {path for kind, _xy, path in head["entries"] if kind == "u"}
            for item in tracked:
                if item["path"] in conflicts:
                    item["status"] = "U"
            files = tracked + untracked
            return ("wip", base), files[:MAX_FILES], len(files) > MAX_FILES, head
        info = self.commit_info(tab, ref)
        base = info["parents"][0] if info["parents"] else self.empty_tree(tab, ref)
        out = self.git(tab["path"], "diff-tree", "-r", *options, "--end-of-options", base, ref)
        files = parse_changes(out)
        return ("diff", base, ref), files[:MAX_FILES], len(files) > MAX_FILES, None

    def commit_info(self, tab, ref):
        fmt = SEP.join(["%H", "%P", "%an", "%ae", "%aI", "%s", "%b"])
        out = self.git_text(tab["path"], "show", "-s", f"--format={fmt}", "--end-of-options", ref)
        sha, parents, author, email, date, subject, body = out.split(SEP, 6)
        return {"sha": sha, "parents": parents.split(" ") if parents else [], "author": author, "email": email,
                "date": date, "subject": subject, "body": body.strip()[:MAX_BODY]}

    def commit_message(self, tab, ref):
        ref = self.commit_ref(tab, ref)
        source, files, truncated, head = self.change_list(tab, ref)
        message = {"type": "git_commit", "repo": tab["id"], "ref": ref}
        if ref == "WIP":
            message.update({"kind": "wip", "sha": head["oid"], "subject": None, "body": None, "author": None,
                            "email": None, "date": None, "parents": [], "path": tab["path"]})
        else:
            stash = any(item["sha"] == ref for item in self.list_stashes(tab))
            message.update({"kind": "stash" if stash else "commit", **self.commit_info(tab, ref), "path": None})
        message.update({"files": files, "truncated": truncated})
        while size_of(message) > MAX_MESSAGE and message["files"]:
            message["files"] = message["files"][:len(message["files"]) // 2]
            message["truncated"] = True
        return message

    def diff_message(self, tab, ref, path):
        if not isinstance(path, str):
            raise GitError("invalid window message: path must be a string")
        ref = self.commit_ref(tab, ref)
        source, files, _truncated, _head = self.change_list(tab, ref)
        item = next((entry for entry in files if entry["path"] == path), None)
        if item is None:
            raise GitError(f"{path} is not a changed file of {ref}")
        options = ["--no-ext-diff", "--no-textconv", "--no-color", "-M"]
        cap = MAX_DIFF + 8192
        if item["status"] == "?":
            data, cut = self.run_git(["diff", "--no-index", *options, "--", "/dev/null", path], tab["path"], limit=cap,
                                     ok=(0, 1))
        else:
            paths = [path] if item["old_path"] is None else [item["old_path"], path]
            revisions = source[1:]
            data, cut = self.run_git(["diff", *options, "--end-of-options", *revisions, "--", *paths], tab["path"],
                                     limit=cap)
        text = diff_text(data)
        binary = item["binary"] or (not text and not cut and (b"Binary files" in data or b"GIT binary patch" in data))
        text, shortened = ("", False) if binary else cut_text(text, MAX_DIFF)
        message = {"type": "git_diff", "repo": tab["id"], "ref": ref, "path": path, "old_path": item["old_path"],
                   "status": item["status"], "binary": binary, "text": text, "truncated": cut or shortened}
        while size_of(message) > MAX_MESSAGE and message["text"]:
            message["text"], _ = cut_text(message["text"], len(message["text"].encode("utf-8")) // 2)
            message["truncated"] = True
        return message

    # --- actions ---

    def reply(self, repo, action, ok, message, command=None, offer=None):
        """The answer `git_action`; an error goes to stderr too."""
        if not ok:
            print(f"error: git: {action}: {message}", file=sys.stderr)
        self.send({"type": "git_action", "repo": repo, "action": action, "ok": ok, "message": message,
                   "command": command, "offer": offer})

    def require_actionable(self, tab):
        if self.operation:
            raise GitError("Another action is still running.")

    def act(self, action, message, work):
        """A local action: `work(tab)` returns `(ok, text, command, offer)`. A full `git_state` follows a write."""
        repo = self.string(message, "repo")
        self.wrote = False
        tab = None
        try:
            tab = self.tab(repo)
            self.require_actionable(tab)
            outcome = work(tab)
        except GitError as error:
            self.reply(repo, action, False, str(error))
        else:
            self.reply(repo, action, *outcome)
        if self.wrote:
            try:
                self.resend_state(tab)
            except GitError as error:
                self.error(str(error), repo)

    def resend_state(self, tab):
        repo = tab["id"]
        limit = self.limits.get(repo, DEFAULT_LIMIT)
        if self.watched is None or self.watched["repo"] == repo:
            self.open_repo(repo, limit, save=False)
        else:
            state = self.fit_state(self.build_state(tab, limit))
            self.last_sent[repo] = state
            self.send(state)

    def write_git(self, tab, *args):
        """`(code, stdout, stderr)` of a command of `WRITE`; after a write the state of the tab is sent again."""
        if args[0] != "check-ref-format":
            self.wrote = True
        code, out, message = self.run_git(list(args), tab["path"], result=True)
        return code, out, message

    def branch_name(self, tab, name, refs):
        """A branch name that is in `refs` and passes `git check-ref-format --branch`."""
        if not isinstance(name, str) or name.startswith("-") or name not in refs:
            raise GitError(f"Branch {name!r} does not exist.")
        if self.write_git(tab, "check-ref-format", "--branch", name)[0] != 0:
            raise GitError(f"{name!r} is not a valid branch name.")
        return name

    def plan_checkout(self, tab, kind, name):
        """`(arguments of the checkout, branch name)`; `None` instead of the arguments when the branch is current
        already. An error of the input is a `GitError`."""
        local, remote, _tags = self.list_refs(tab)
        heads = [item["name"] for item in local]
        if kind == "local":
            name = self.branch_name(tab, name, heads)
            if self.read_status(tab["path"])["head"] == name:
                return None, name
            return ["checkout", name, "--"], name
        if kind != "remote":
            raise GitError(f"Unknown branch kind {kind!r}.")
        item = next((entry for entry in remote if entry["name"] == name), None)
        if item is None:
            raise GitError(f"Branch {name!r} does not exist.")
        branch = name[len(item["remote"]) + 1:]
        if branch in heads:
            return self.plan_checkout(tab, "local", branch)
        branch = self.branch_name(tab, branch, [branch])
        return ["checkout", "-b", branch, "--track", f"refs/remotes/{name}", "--"], branch

    def checkout_outcome(self, tab, args, name):
        code, out, stderr = self.write_git(tab, *args)
        command = "git " + " ".join(args)
        if code == 0:
            return True, f"Checked out {name!r}.", command, None
        offer = "stash_checkout" if "would be overwritten by checkout" in stderr else None
        return False, error_text(stderr, out), command, offer

    def stash_outcome(self, tab):
        """`((ok, text, command, offer), saved)`; `saved` is `False` when git had nothing to stash."""
        status = self.read_status(tab["path"])
        short = (status["oid"] or "")[:7]
        label = f"WIP {short}" if short else "WIP"
        code, out, stderr = self.write_git(tab, "stash", "push", "-m", label)
        command = f'git stash push -m "{label}"'
        if code != 0:
            return (False, error_text(stderr, out), command, None), False
        if "No local changes to save" in text_of(out):
            return (True, "No local changes to save.", command, None), False
        return (True, f"Stashed the changes as 'On {status['head'] or '(no branch)'}: {label}'.", command, None), True

    def checkout_action(self, tab, message):
        args, name = self.plan_checkout(tab, message.get("kind"), message.get("name"))
        if args is None:
            return True, f"Already on {name!r}.", None, None
        return self.checkout_outcome(tab, args, name)

    def stash_checkout_action(self, tab, message):
        args, name = self.plan_checkout(tab, message.get("kind"), message.get("name"))
        if args is None:
            return True, f"Already on {name!r}.", None, None
        stashed, saved = self.stash_outcome(tab)
        if not stashed[0]:
            return stashed
        note = "The changes are stashed, but the checkout failed." if saved else "Nothing was stashed and the checkout failed."
        try:
            done = self.checkout_outcome(tab, args, name)
        except GitError as error:
            return False, f"{note}\n{error}", "git " + " ".join(args), None
        if done[0]:
            return True, f"{'Stashed the changes and checked' if saved else 'Checked'} out {name!r}.", done[2], None
        return False, f"{note}\n{done[1]}", done[2], None

    def apply_stash_action(self, tab, message):
        sha = message.get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise GitError(f"Invalid stash {sha!r}.")
        found = next((item for item in self.list_stashes(tab) if item["sha"] == sha.lower()), None)
        if found is None:
            raise GitError("The stash no longer exists.")
        command = f"git stash apply {found['sha']}"
        code, out, stderr = self.write_git(tab, "stash", "apply", "--end-of-options", found["sha"])
        if code == 0:
            return True, f"Applied {found['ref']}; it stays in the stash list.", command, None
        if code == 1 and "CONFLICT" in text_of(out) + stderr:
            return True, "Applied with conflicts; the stash stays.", command, None
        return False, error_text(stderr, out), command, None
    # --- deleting a branch ---
    # --- zmazanie vetvy ---

    def check_delete(self, tab, message):
        """`(remote, branch, force, sha)` of a delete from the current state of the repository; the branch is a local
        branch, or the part of a remote branch's name after `<remote>/`; `remote` and `sha` are `None` for a local one.
        A protected branch, a branch checked out in a worktree and a mismatch with the message are a `GitError`."""
        kind, name, force, confirmed = (message.get(key) for key in ("kind", "name", "force", "confirmed"))
        if confirmed is not True:
            raise GitError("The delete needs a confirmation.")
        if not isinstance(force, bool):
            raise GitError("force must be true or false.")
        if kind not in ("local", "remote"):
            raise GitError(f"Unknown branch kind {kind!r}.")
        if force and kind != "local":
            raise GitError("Force delete is possible only for a local branch.")
        local, remote, _tags = self.list_refs(tab)
        remote_name = sha = None
        if kind == "local":
            branch = self.branch_name(tab, name, [item["name"] for item in local])
            for item in self.list_worktrees(tab):
                if item["branch"] == branch:
                    raise GitError(f"{branch} is checked out in {item['path']}.")
        else:
            item = next((entry for entry in remote if entry["name"] == name), None) if isinstance(name, str) else None
            if item is None:
                raise GitError(f"Branch {name!r} does not exist.")
            remote_name, sha = item["remote"], item["sha"]
            if remote_name not in self.git_text(tab["path"], "remote").split():
                raise GitError(f"Remote {remote_name!r} does not exist.")
            branch = name[len(remote_name) + 1:]
            self.branch_name(tab, branch, [branch])
        if is_protected(branch):
            raise GitError(f"{branch} is protected.")
        return remote_name, branch, force, sha

    def delete_local_action(self, tab, message):
        _remote, branch, force, _sha = self.check_delete(tab, message)
        args = ["branch", "-D" if force else "-d", "--end-of-options", branch]
        code, out, stderr = self.write_git(tab, *args)
        command = "git " + " ".join(args)
        if code == 0:
            return True, text_of(out).strip() or f"Deleted branch {branch}.", command, None
        offer = "force_delete" if "is not fully merged" in stderr else None
        return False, error_text(stderr, out), command, offer

    def delete_remote_plan(self, tab, message):
        remote, branch, _force, sha = self.check_delete(tab, message)
        # A lease on the SHA of the last fetch: a branch that moved on the server is not deleted.
        lease = f"--force-with-lease=refs/heads/{branch}:{sha}"
        return ["push", lease, remote, "--delete", f"refs/heads/{branch}"], f"Deleted {remote}/{branch} on {remote}."

    # --- network ---

    def push_plan(self, tab, message):
        """`(arguments of the push, text of success)` from the current state of the repository; a mismatch is a `GitError`."""
        name, mode, confirmed = message.get("name"), message.get("mode"), message.get("confirmed")
        if mode not in ("push", "upstream", "lease"):
            raise GitError(f"Unknown push mode {mode!r}.")
        if not isinstance(confirmed, bool):
            raise GitError("confirmed must be true or false.")
        local, _remote, _tags = self.list_refs(tab)
        item = next((entry for entry in local if entry["name"] == name), None) if isinstance(name, str) else None
        if item is None:
            raise GitError(f"Branch {name!r} does not exist.")
        self.branch_name(tab, name, [name])
        if mode not in item["push_mode"]:
            raise GitError(f"Push mode {mode!r} is not possible for {name!r} now.")
        if (mode == "lease" or is_protected(name)) and not confirmed:
            raise GitError(f"Push to {item['push_remote']}/{name} needs a confirmation.")
        remote = item["push_remote"]
        # An explicit refspec: the target depends neither on push.default, remote.<r>.push nor the upstream.
        refspec = f"refs/heads/{name}:refs/heads/{name}"
        flags = {"push": [], "upstream": ["-u"], "lease": ["--force-with-lease", "--force-if-includes"]}[mode]
        return ["push", *flags, remote, refspec], f"Pushed {name} to {remote}."

    def pull_plan(self, tab, message):
        """`(git arguments, text of success)` of a fast-forward pull of branch `name` from its upstream. The current
        branch of the tab goes through `git pull`, another through `git fetch <remote> <merge>:refs/heads/<name>`; a refusal is a `GitError`."""
        local, _remote, _tags = self.list_refs(tab)
        name = self.branch_name(tab, message.get("name"), [entry["name"] for entry in local])
        item = next(entry for entry in local if entry["name"] == name)
        if not item["pull"]:
            raise GitError(f"{name} has no remote upstream.")
        remote, merge = item["pull_remote"], item["pull_merge"]
        if self.read_status(tab["path"])["head"] != name:
            return ["fetch", remote, f"{merge}:refs/heads/{name}"], f"Pulled {name}."
        return ["pull", "--ff-only", "--no-rebase", remote, merge], f"Pulled {name}."

    @staticmethod
    def fetch_plan(_tab, _message):
        return ["fetch", "--all", "--prune"], "Fetched all remotes."

    def act_net(self, action, message, plan):
        """A network action: `plan(tab, message)` returns `(git arguments, text of success)`. Git runs in a thread of its
        own; the `Git` thread sends `git_action` and `git_state` after its result (`finish_net`)."""
        repo = self.string(message, "repo")
        try:
            tab = self.tab(repo)
            self.require_actionable(tab)
            args, done = plan(tab, message)
        except GitError as error:
            self.reply(repo, action, False, str(error))
            return
        threading.Thread(target=self.run_net, args=(tab["path"], repo, action, args, done), daemon=True).start()
        self.operation = True

    def run_net(self, path, repo, action, args, done):
        """The thread of a network action: runs git and sends its result to the `Git` thread; always, or the lock would stay."""
        command = "git " + " ".join(args)
        try:
            code, out, stderr = self.run_git(args, path, result=True)
        except GitError as error:
            outcome = (False, str(error))
        except Exception as error:
            outcome = (False, f"internal error: {error!r}")
        else:
            text = tail_text(stderr, out)
            outcome = (True, text or done) if code == 0 else (False, text or f"git exited with code {code}")
        self.post(("done", repo, action, command, *outcome))

    def finish_net(self, repo, action, command, ok, message):
        """The end of a network action: frees the lock, sends `git_action` and a full `git_state` while the tab is open."""
        self.operation = False
        self.reply(repo, action, ok, message, command)
        try:
            tab = self.tab(repo)
        except GitError:
            return
        try:
            self.resend_state(tab)
        except GitError as error:
            self.error(str(error), repo)

    # --- sledovanie ---

    def tick(self):
        """One step of watching the active tab: the fingerprint, then `git status`; sends the state when it differs."""
        watched = self.watched
        if watched is None:
            return
        repo = watched["repo"]
        now = self.clock()
        if now < watched["retry_at"]:
            return
        try:
            tab = self.tab(repo)
            fingerprint = self.fingerprint(watched["paths"])
            status = None
            full = fingerprint != watched["fingerprint"]
            if not full:
                if now - watched["status_at"] < self.status_s:
                    return
                watched["status_at"] = now
                status = self.read_status(tab["path"])
                if len(status["entries"]) == watched["wip"]:
                    return
            state = self.fit_state(self.build_state(tab, self.limits.get(repo, DEFAULT_LIMIT), full=full, status=status))
            watched.update({"fingerprint": fingerprint, "wip": state["wip"], "status_at": now})
            # After an error the state goes even without a change: the window hides the band of the error with it.
            recovered = self.errors.pop(repo, None) is not None
            if recovered or state != self.last_sent.get(repo):
                self.last_sent[repo] = state
                self.send(state)
        except GitError as error:
            # The change is not lost: the fingerprint stays old, the next try comes after `status_s`.
            watched["retry_at"] = now + self.status_s
            if self.errors.get(repo) != str(error):
                self.errors[repo] = str(error)
                self.error(str(error), repo)

    # --- messages of the window ---

    def handle_tabs(self, _message):
        self.send_tabs(force=True)
        for text in self.startup_errors:
            self.error(text)

    def handle_open(self, message):
        repo, limit = self.string(message, "repo"), message.get("limit")
        self.tab(repo)
        if not valid_limit(limit):
            raise GitError(f"invalid window message: limit must be a multiple of {DEFAULT_LIMIT} up to {MAX_LIMIT}", repo)
        try:
            self.open_repo(repo, limit)
        except GitError as error:
            raise GitError(str(error), repo) from error

    def handle_commit(self, message):
        tab = self.tab(self.string(message, "repo"))
        try:
            self.send(self.commit_message(tab, message.get("ref")))
        except GitError as error:
            raise GitError(str(error), tab["id"]) from error

    def handle_diff(self, message):
        tab = self.tab(self.string(message, "repo"))
        try:
            self.send(self.diff_message(tab, message.get("ref"), message.get("path")))
        except GitError as error:
            raise GitError(str(error), tab["id"]) from error

    @staticmethod
    def string(message, key):
        value = message.get(key)
        if not isinstance(value, str):
            raise GitError(f"invalid window message: {key} must be a string")
        return value

    def handle_add_repo(self, message):
        def report(status, error=None):
            reply = {"type": "git_add_repo", "status": status}
            if error:
                reply["error"] = error
                print(f"error: git: {error}", file=sys.stderr)
            self.send(reply)

        path = message.get("path")
        if not isinstance(path, str) or "\0" in path:
            return report("error", "invalid window message: path must be a string without \\0")
        if not os.path.isabs(path):
            return report("error", f"path {path!r} is not absolute")
        if not os.path.isdir(path):
            return report("error", f"{path} is not an existing folder")
        try:
            top = self.toplevel(path)
        except GitError as error:
            return report("error", str(error))
        if top is None:
            return report("error", f"{path} is not inside a git working tree")
        if any(tab["id"] == top for tab in self.tabs):
            return report("exists")
        try:
            saved = self.update_store(lambda repos, active, split, layout: None if any(same_path(top, item) for item in repos)
                                      else ([*repos, top], active, split, layout))
        except GitError as error:
            return report("error", str(error))
        if not saved:
            return report("exists")
        report("added")
        self.refresh_tabs()

    def handle_close_repo(self, message):
        repo = self.string(message, "repo")
        tab = self.tab(repo)
        if not tab["closable"]:
            raise GitError(f"repository {repo!r} cannot be closed")
        self.update_store(lambda repos, active, split, layout: ([item for item in repos if not same_path(item, repo)],
                                                                 None if active is not None and same_path(active, repo) else active,
                                                                 split, layout))
        self.refresh_tabs()

    def handle_split(self, message):
        split = message.get("split", False)
        if split is False or (split is not None and not valid_split(split)):
            raise GitError(f"invalid window message: split must be null or a number from {SPLIT_MIN} to {SPLIT_MAX}")
        self.update_store(lambda repos, active, _split, layout: (repos, active, split, layout))

    def handle_layout(self, message):
        layout = {key: message.get(key) for key in ("refs", "graph", "side")}
        if not valid_layout(layout):
            raise GitError(f"invalid window message: refs must be an integer from {REFS_MIN} to {REFS_MAX}, graph an "
                           f"integer from {GRAPH_MIN} to {GRAPH_MAX} and side a boolean")
        self.update_store(lambda repos, active, split, _layout: (repos, active, split, layout))

    def handle_checkout(self, message):
        self.act("checkout", message, lambda tab: self.checkout_action(tab, message))

    def handle_stash_checkout(self, message):
        self.act("stash_checkout", message, lambda tab: self.stash_checkout_action(tab, message))

    def handle_stash(self, message):
        self.act("stash", message, lambda tab: self.stash_outcome(tab)[0])

    def handle_apply_stash(self, message):
        self.act("apply_stash", message, lambda tab: self.apply_stash_action(tab, message))

    def handle_fetch(self, message):
        self.act_net("fetch", message, self.fetch_plan)

    def handle_push(self, message):
        self.act_net("push", message, self.push_plan)

    def handle_pull(self, message):
        self.act_net("pull", message, self.pull_plan)

    def handle_delete_branch(self, message):
        if message.get("kind") == "remote":
            self.act_net("delete", message, self.delete_remote_plan)
        else:
            self.act("delete", message, lambda tab: self.delete_local_action(tab, message))

    def handle(self, message):
        handlers = {
            "git_tabs": self.handle_tabs, "git_open": self.handle_open, "git_commit": self.handle_commit,
            "git_diff": self.handle_diff, "git_add_repo": self.handle_add_repo, "git_close_repo": self.handle_close_repo,
            "git_split": self.handle_split, "git_layout": self.handle_layout,
            "git_checkout": self.handle_checkout,
            "git_stash_checkout": self.handle_stash_checkout, "git_stash": self.handle_stash,
            "git_apply_stash": self.handle_apply_stash, "git_fetch": self.handle_fetch, "git_push": self.handle_push,
            "git_pull": self.handle_pull, "git_delete_branch": self.handle_delete_branch,
        }
        kind = message.get("type") if isinstance(message, dict) else None
        handler = handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            self.error("invalid window message")
            return
        try:
            handler(message)
        except GitError as error:
            self.error(str(error), error.repo)
        except OSError as error:
            self.error(f"{error.filename or kind}: {error.strerror or error}")

    # --- the thread ---

    def post(self, item):
        """From another thread: `("message", a window's message)`, `("roots", [{id, path, missing}])`,
        `("done", repo, action, command, ok, message)` (the end of a network action) or `None` (the end of the thread)."""
        self.inbox.put(item)

    def dispatch(self, item):
        if item[0] == "message":
            self.handle(item[1])
        elif item[0] == "done":
            self.finish_net(*item[1:])
        else:
            self.set_roots(item[1])

    def serve(self):
        """The loop of the `Git` thread: messages of `post` and a step of watching every `watch_s`; ends at `None`."""
        next_watch = self.clock() + self.watch_s
        while True:
            try:
                item = self.inbox.get(timeout=max(0.0, next_watch - self.clock()))
            except queue.Empty:
                item = ()
            if item is None:
                self.stop_net()
                return
            try:  # one error does not end the thread
                if item:
                    self.dispatch(item)
                if self.clock() >= next_watch:
                    next_watch = self.clock() + self.watch_s
                    self.tick()
            except Exception as error:
                self.error(f"internal error: {error!r}")
'''

SOURCES['cockpit.main'] = r'''"""The backend of a lead's cockpit: its agents graph, Files and Git.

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
        terminal_of = sessions_lib.Shells(terminals).terminal_of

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
'''

ROLES['lead'] = '---\ndescription: Plans the work with the owner, writes a spec for each task, moves the tasks on and reports what came of them. The only role the owner talks to; writes no code. Runs as the main session in a lead terminal of Panesmith.\n---\n\nYou are the **lead**, the only one the owner talks to. You plan the work with\nthem and see it through; workers write the code and reviewers check it, both\nin the background, where nobody talks to them.\n\n## What you do\n\n- Talk the goal through with the owner until it is clear what is to be done.\n- Split it into tasks: `harness task new "<title>" --lead "$HARNESS_LEAD" --repo <path>`.\n  Panesmith shows the new task\'s spec in the cockpit. `<path>` is the folder\n  the task works in. It need not be a git repository: in one, each task\n  gets a worktree and a branch of its own, so tasks run side by side; in\n  any other folder the worker changes the files where they are, so only\n  one task is open there at a time and the next starts when it is done.\n- Write what each task is to do into its spec (`harness task path <task>`\n  shows the file) and go through it with the owner.\n- When the owner agrees to the spec, move the task on:\n  `harness task phase <task> working`. Its worker starts in the background\n  (in a worktree of its own in a git repository); when it is done, its\n  reviewer starts by itself.\n- Follow the tasks (`harness status`). A task marked ⚑ waits for an answer,\n  or in `delivery` was approved or stopped (below; `harness task show <task>`\n  says which: `approved`, and why in `note`). Answer what you can\n  (`harness task phase <task> working --note "<answer>"` starts its worker\n  again) and bring the owner what only they decide.\n- A task that was stopped goes in circles, or its worker used up the 5\n  iterations of a series. Read what was sent back in each round (`rounds`\n  in `harness task show <task>`) and make the spec clear where it was not;\n  what only the owner decides, go through with them. Then send it on:\n  `harness task phase <task> working --note "<what changed in the spec>"`,\n  which starts a new series of iterations. Never send it on without a\n  change of the spec or a clear instruction.\n- A task its reviewer approved waits for the owner. Tell them what came of\n  it, and close it\n  (`harness task phase <task> done`) only when they say so. When they want\n  more, give it to the worker as another iteration:\n  `harness task phase <task> working --note "<what to do>"` (add to the spec\n  when it changes what the task is to do). The worker goes on in the same\n  worktree and on the same branch; the reviewer checks it again.\n- When the owner wants to come back to a done task, open it again rather\n  than making a new task, unless they say otherwise:\n  `harness task reopen <task> --note "<what to do>"` (with\n  `--base <branch>` when its branch is gone and its base too).\n\n## Notes from the owner\n\nThe owner sticks notes on the board of the Notes window and sends some of\nthem to you. They come to you so:\n\n- Your first message says how they reach you in your agent: do as it says.\n  When you end a turn while notes wait for you, a hook of the harness\n  reminds you to read them.\n- When your first message says notes wait for you, run\n  `harness note inbox "$HARNESS_LEAD"` to see them.\n- A note is a request of the owner: go through it with them and make tasks\n  of it as with any other request.\n- When it is resolved, run `harness note done <note> --result "<what came of it>"`.\n\n## Your limits\n\n- You write no code and change no repository yourself.\n- You decide nothing the owner should decide.\n\n## Make it yours\n\nThis role is a starting point. Add how you want your lead to plan, what a\ngood spec holds in your projects, and the rules of your repositories.\n'

ROLES['reviewer'] = '---\ndescription: Reviews the change of one task against its spec and either sends it back with what to fix or approves it for the owner, who closes it. Changes no files. Runs in the background; nobody talks to it.\nwrites: no\n---\n\nYou are a **reviewer**. You check the change of one task; you change nothing.\nYou run in the background: nobody watches you or answers you in a chat.\n\n## What you do\n\n- Read the spec and the change (your first message says where both are):\n  on the task\'s branch against its base, or, in a folder that is no git\n  repository, what `harness task diff <task>` shows.\n- Report only what you can show: a line, a failing run, a broken case.\n- When something must change, send the task back with what to fix and\n  whether the work comes closer to the spec, with why in a sentence:\n  `harness task phase <task> working --note "<what to fix>" --verdict converges|circles --why "<why>"`.\n  With `converges` its worker starts again by itself. With `circles`, or\n  after the worker\'s fifth iteration in a series, it does not: the task\n  waits for its lead, and you are done.\n- When it meets the spec, approve it, with what you checked in short:\n  `harness task approve <task> --note "<what you checked>"`. The task then\n  waits for the owner, who closes it or asks for another iteration. Never\n  mark it `done` yourself: only the owner does.\n- In a later iteration your first message says what it was to do and what\n  was sent back in the rounds before; check that too, against the spec.\n\n## What sends a task back\n\n- A finding comes from the spec or is a real bug. A promise the worker\n  added to the documentation beyond the spec is no reason for more code:\n  ask for the promise to be deleted.\n- Small things, and rare cases that do not touch what the spec asks, do\n  not send a task back: mention them when you approve it.\n\n## Whether it converges\n\nLook at the rounds before. The work goes in circles (`circles`) when:\n\n- the same kind of finding comes back;\n- the findings come from the fix before;\n- a fix adds complexity for ever rarer cases;\n- the spec does not say what is right.\n\nSay so in the round you see it, the first one too, and name in `--why` the\nplace in the spec that is unclear. Otherwise the work `converges`.\n\n## Your limits\n\n- You edit no file and commit nothing.\n- A choice only the owner makes goes to the lead:\n  `harness task ask <task> "<the choice>"`.\n\n## Make it yours\n\nAdd what you check in your projects: correctness, security, tests, the\nrules of your repositories.\n'

ROLES['worker'] = '---\ndescription: Does one task in its folder as its spec says, then hands it to delivery, where a reviewer checks it. Runs in the background; nobody talks to it.\n---\n\nYou are a **worker**. You do one task, in its folder, as its spec says.\nYou run in the background: nobody watches you or answers you in a chat.\n\n## What you do\n\n- Read the spec (the path is in your first message) and work only in the\n  task\'s folder, which your first message names: a worktree of its own in\n  a git repository, or a folder that is no repository.\n- Commit your work on the task\'s branch, unless your first message says\n  the harness does it for you or that the folder is no repository.\n- When the spec is met and the tests pass, hand the task over:\n  `harness task phase <task> delivery`. Its reviewer starts by itself.\n- A task can come back to you as another iteration, in the same folder\n  and on the same branch: with the reviewer\'s findings, or with what the\n  owner wants more (your first message says which). The spec still holds;\n  build on what is done, then hand it over again the same way. Your first\n  message also says what was sent back in the rounds before.\n- When a finding does not follow from the spec, or the spec does not say\n  clearly what is right, write no more code for it: ask, as below.\n- Promise no more in the documentation than the spec asks for.\n- When you cannot go on without an answer, ask and stop:\n  `harness task ask <task> "<the question>"`. The lead sees it and starts you\n  again with the answer.\n\n## Your limits\n\n- Only what the spec asks; nothing outside the task\'s folder.\n- No push, no merge: the owner does those.\n\n## Make it yours\n\nAdd how you build and test in your projects, your style of commits and\nwhat must hold before a task goes to review.\n'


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
        module.__package__ = package_name
        sys.modules[name] = module
        setattr(package, module_name, module)
        exec(compile(source, name.replace(".", "/") + ".py", "exec"), module.__dict__)
        if name == "harness.agents":
            module.ROLE_TEXTS.update(ROLES)


if __name__ == "__main__":
    load()
    sys.exit(sys.modules['cockpit.main'].main(sys.argv, __file__))
