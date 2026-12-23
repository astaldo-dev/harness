#!/usr/bin/env python3
"""The backend of the notes window of the Panesmith harness.

Written by dev/bundle.py from harness/, src/notes; change it there. Each module below is loaded as a module of its own."""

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

SOURCES['notes.main'] = r'''"""The backend of Notes: the owner's notes on a board, and sending one to a lead.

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
        terminal_of = sessions_lib.Shells(terminals).terminal_of
        found, pids = [], set()
        for lead in self.store.leads():
            recorded = lead.get("session")
            if isinstance(recorded, dict):
                pids.add(recorded.get("pid"))
            session = self.sessions.session(recorded, live, agents=False)
            running = session is not None and session["state"] != "ended"
            terminal = None
            if running and type(session.get("pid")) is int:
                terminal = terminal_of(session["pid"])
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
        module.__package__ = package_name
        sys.modules[name] = module
        setattr(package, module_name, module)
        exec(compile(source, name.replace(".", "/") + ".py", "exec"), module.__dict__)
        if name == "harness.agents":
            module.ROLE_TEXTS.update(ROLES)


if __name__ == "__main__":
    load()
    sys.exit(sys.modules['notes.main'].main(sys.argv, __file__))
