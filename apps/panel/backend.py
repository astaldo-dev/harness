#!/usr/bin/env python3
"""The backend of the panel window of the Panesmith harness.

Written by dev/bundle.py from harness/, src/panel; change it there. Each module below is loaded as a module of its own."""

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

SOURCES['harness.background'] = r'''"""Workers and reviewers in the background: when a task moves to `working`, its worker starts; when it moves to
`delivery`, its reviewer starts. They work on their own; the owner attaches to one when they want to see it
(`harness attach <task>`). `HARNESS_NO_AUTOSTART` turns this off (tests, or an owner who starts roles themselves with
`harness run`).

Claude Code keeps background sessions itself: `start` runs `claude --bg` and notes the session it names.

Codex CLI keeps none, and a command a role of Codex runs is in its sandbox, where no agent can start. So:

- `start` from inside such a role only asks for the start (`Store.ask_start`); whoever of the harness runs outside
  starts it (`serve`): the harness that runs the role (below), and the Control panel.
- a worker in Codex cannot commit (its sandbox keeps git's folder read-only), so the one who starts its reviewer
  commits its work first (`harness.tasks.commit_work`);
- a role in Codex is run by a process of the harness that stays for as long as the role works (`run`, the hidden
  `harness background-run`, started on its own, away from the one who asked): it runs `codex exec`, keeps its events
  (`tasks/<task>/<role>.jsonl`), notes the session and holds the mark that it runs, starts what the role asks for,
  and when the role ends without moving its task on, says so to the owner on the task.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import agents
from .store import HarnessError, Store

# What the agent's own sessions put in the environment; a session started from another must not inherit them.
SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID")
SESSION_ENV_PREFIX = "CLAUDE_CODE_"
# What the harness gives a role; one started from another gets its own.
ROLE_ENV = ("HARNESS_LEAD", "HARNESS_TASK", agents.ROLE_ENV, agents.INSIDE_ENV)
START_TIMEOUT_S = 60
SERVE_S = 2.0  # how often one who runs a role looks for roles to start
# The phase a role works in.
PHASE_OF_ROLE = {"worker": "working", "reviewer": "delivery"}
# The program that runs a role (`<SCRIPT> background-run ...`): the `harness` command, or the backend of an app.
SCRIPT: str | None = None


def enabled() -> bool:
    return not os.environ.get("HARNESS_NO_AUTOSTART")


def clean_env(extra: dict) -> dict:
    env = {key: value for key, value in os.environ.items()
           if key not in SESSION_ENV and key not in ROLE_ENV and not key.startswith(SESSION_ENV_PREFIX)}
    env.update(extra)
    return env


def role_env(agent, role: str, env: dict) -> dict:
    """The environment of `role` in a supervised `agent`: what the role has (`env`), its role and its agent."""
    return clean_env({**env, agents.ROLE_ENV: role, agents.INSIDE_ENV: agent.name})


def roots_of(store: Store) -> list[Path]:
    """The folders a role writes besides the one it works in: the state of the harness (`harness task ...`)."""
    return [store.root]


def log_path(store: Store, task_id: str, role: str) -> Path:
    """Where the events of the task's `role` in the background are kept, of its last run."""
    return store.task_dir(task_id) / f"{role}.jsonl"


def start(store: Store, role: str, task_id: str, prompt_for) -> str | None:
    """Starts `role` on task `task_id` in the background; the id of its session, or `None` when it only asked for it
    (from inside a role in a sandbox). What fails goes to the owner as a question on the task (`needs_owner`), so a
    task never waits silently."""
    if agents.inside():
        store.ask_start(task_id, role)
        return None
    try:
        agent = agents.of_task(store, store.task(task_id))
        if agent.supervised:
            return start_runner(store, role, task_id)
        text, folder, env = prompt_for(store, role, task_id)
        line = agent.background(role, text, f"{role}-{task_id}"[:40])
        done = subprocess.run(line, cwd=folder, env=clean_env(env), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=START_TIMEOUT_S, check=False)
        session = agent.started(done.stdout + done.stderr)
        if done.returncode != 0 or session is None:
            said = (done.stderr or done.stdout).strip().splitlines()
            raise HarnessError(said[-1] if said else f"exit code {done.returncode}")
    except (HarnessError, OSError, subprocess.SubprocessError) as error:
        store.ask_owner(task_id, f"The {role} did not start: {error}")
        raise HarnessError(f"the {role} of {task_id} did not start: {error}") from error
    store.set_session("task", task_id, role, {"role": role, "agent": agent.name, "session": session,
                                              "background": True})
    return session


def start_runner(store: Store, role: str, task_id: str) -> str:
    """Starts the process that runs `role` on the task (`run`), on its own, and waits until it notes the session;
    the id of the session."""
    script = SCRIPT or os.path.abspath(sys.argv[0])
    token = secrets.token_hex(4)
    errors = store.task_dir(task_id) / f"{role}.err"
    with open(errors, "wb") as said:
        child = subprocess.Popen([sys.executable, script, "background-run", role, task_id, token],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=said,
                                 start_new_session=True, env=clean_env({}))
    threading.Thread(target=child.wait, daemon=True).start()
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        session = (store.task(task_id).get("sessions") or {}).get(role) or {}
        if session.get("run") == token and session.get("session"):
            return session["session"]
        if child.poll() is not None:
            lines = errors.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            raise HarnessError(lines[-1] if lines else f"exit code {child.returncode}")
        time.sleep(0.2)
    raise HarnessError(f"it named no session within {START_TIMEOUT_S} s")


def said_of(event: dict) -> str | None:
    """What went wrong, from an event of a role's output."""
    if event.get("type") == "error" and isinstance(event.get("message"), str):
        return event["message"]
    if event.get("type") == "turn.failed" and isinstance(event.get("error"), dict):
        message = event["error"].get("message")
        return message if isinstance(message, str) else None
    return None


def run(store: Store, role: str, task_id: str, token: str, prompt_for, serve) -> int:
    """Runs `role` on the task in its supervised agent to the end of its turn, as the process that stays with it:
    keeps its events, notes its session (with `token`, so the one who started it knows it), holds the mark that it
    runs and calls `serve` every `SERVE_S` seconds, which starts what the role asked for. Before a session there is
    nothing to keep: what went wrong is the last line of the error output."""
    agent = agents.of_task(store, store.task(task_id))
    text, folder, env = prompt_for(store, role, task_id)
    line = agent.exec(role, text, roots_of(store))
    log = log_path(store, task_id, role)
    session = None
    last = ""
    with store.running(task_id, role) as mark:
        try:
            child = subprocess.Popen(line, cwd=folder, env=role_env(agent, role, env), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                     errors="replace")
        except OSError as error:
            print(f"{line[0]} cannot start: {error}", file=sys.stderr)
            return 1
        ended = threading.Event()

        def look():
            while not ended.wait(SERVE_S):
                try:
                    serve()
                except Exception:  # noqa: BLE001 - the role goes on whatever a start does
                    pass

        looking = threading.Thread(target=look, daemon=True)
        looking.start()
        with open(log, "w", encoding="utf-8") as kept:
            for text_line in child.stdout:
                kept.write(text_line)
                kept.flush()
                try:
                    event = json.loads(text_line)
                except ValueError:
                    event = None
                if not isinstance(event, dict):
                    last = text_line.strip() or last
                    continue
                last = said_of(event) or last
                if session is None:
                    session = agent.started(event)
                    if session is not None:
                        store.set_session("task", task_id, role, {
                            "role": role, "agent": agent.name, "session": session, "background": True,
                            "pid": os.getpid(), "mark": str(mark), "log": str(log), "run": token})
        code = child.wait()
        ended.set()
        looking.join()
        try:
            serve()
        except HarnessError:
            pass
    if session is None:
        print(last or f"{line[0]} ended with exit code {code}", file=sys.stderr)
        return 1
    left(store, role, task_id, token, code, last)
    return 0


def left(store: Store, role: str, task_id: str, token: str, code: int, last: str) -> None:
    """Tells the owner, on the task, of a role that ended and left its task where it was: with an error, or without
    moving it on."""
    try:
        task = store.task(task_id)
    except HarnessError:
        return
    mine = ((task.get("sessions") or {}).get(role) or {}).get("run") == token
    if not mine or task.get("phase") != PHASE_OF_ROLE.get(role) or task.get("needs_owner") or task.get("approved"):
        return
    if task.get("start"):
        return
    if code != 0:
        store.ask_owner(task_id, f"The {role} ended with an error: {last or f'exit code {code}'}")
    else:
        store.ask_owner(task_id, f"The {role} ended its turn and left the task in {task.get('phase')}: "
                                 f"harness attach {task_id} {role} opens its session.")
'''

SOURCES['harness.tasks'] = r'''"""What moves a task on: the folder it works in, the first message of each role, the move to a phase that starts the
role of that phase in the background, and opening a done task again. The command line and the Control panel both use
it.

A task works in a worktree of its own on a branch of its own when its folder is a git repository. A folder that is
none is worked in as it is: the harness keeps a snapshot of it from the start of the task (`take_snapshot`, a git
folder of its own in the state, nothing in the folder itself), so the reviewer still sees what changed
(`change_of`), and only one task at a time is open there (`refuse_busy`).

A task in `working` has its worker, one in `delivery` its reviewer (`harness.background`). The reviewer sends the task
back to `working` or approves it; then only the owner closes it (`done`) or asks for another iteration. What it sends
back needs its verdict (`need_verdict`), and may stop the task for its lead (`harness.store.stopped`). A worker or a
reviewer runs with `HARNESS_TASK` in its environment: what only the owner decides (closing a task, opening a done one
again) is refused there.

A role that runs in a sandbox (Codex CLI) may neither make a worktree nor start an agent nor commit: there `move`
only moves the task and asks for the start, and `serve_starts`, run by the harness outside, makes the worktree,
commits the work of the worker (`commit_work`) and starts the role.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from harness import agents, background
from harness.store import VERDICTS, HarnessError, Store, check_note, iteration_of, phase_name, rounds_of, stopped

# The role that runs on a task in each phase.
ROLE_OF_PHASE = {"working": "worker", "delivery": "reviewer"}

# Who commits a snapshot of a folder that is no repository: git asks for a name, the owner's own is not needed.
SNAPSHOT_ENV = {"GIT_AUTHOR_NAME": "harness", "GIT_AUTHOR_EMAIL": "harness@localhost",
                "GIT_COMMITTER_NAME": "harness", "GIT_COMMITTER_EMAIL": "harness@localhost"}
# The whole configuration of a snapshot's git folder, written before each use: a role in a sandbox writes in the
# state, and what it left there (a filter, a diff program) is not to run outside its sandbox.
SNAPSHOT_CONFIG = "[core]\n\trepositoryformatversion = 0\n\tbare = true\n"


def in_task() -> str | None:
    """The task this process works on as its worker or reviewer (`HARNESS_TASK`), else `None` (the lead, the owner)."""
    return os.environ.get("HARNESS_TASK") or None


def note_from() -> str:
    """Who sends a task back to `working` from here: a reviewer runs in a task, the owner (or their lead) does not."""
    return "reviewer" if in_task() else "owner"


def refuse_in_task(what: str, instead: str) -> None:
    if in_task():
        raise HarnessError(f"a worker or a reviewer does not {what}: {instead}")


def need_verdict(task_id: str, note: str | None, verdict: str | None, why: str | None) -> None:
    """Refuses to send a task back from its reviewer without what to fix, whether the work converges, and why."""
    missing = [name for name, value in (("--note", note), ("--verdict", verdict), ("--why", why))
               if not (value or "").strip()]
    if missing:
        raise HarnessError(f"sending task {task_id} back needs {', '.join(missing)}: harness task phase {task_id} working "
                           f'--note "<what to fix>" --verdict {"|".join(VERDICTS)} --why "<why, in a sentence>" '
                           "(converges: the work comes closer to the spec; circles: it does not, the lead takes over)")


def run_git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def git(repo: str, *args: str) -> str:
    done = run_git(repo, *args)
    if done.returncode != 0:
        raise HarnessError(f"git {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def has_ref(repo: str, ref: str) -> bool:
    """Whether `ref` (a branch, a tag, a commit) names a commit in `repo`."""
    return run_git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0


def is_repository(folder: str) -> bool:
    """Whether `folder` is in the work tree of a git repository."""
    done = run_git(folder, "rev-parse", "--is-inside-work-tree")
    return done.returncode == 0 and done.stdout.strip() == "true"


def snapshot_dir(store: Store, task_id: str) -> Path:
    """The git folder with the snapshot of the folder of task `task_id`, in the state."""
    store.task_dir(task_id)  # refuses what is no id of a task
    return store.root / "snapshots" / task_id


def snapshot_git(store: Store, task_id: str, folder: str, *args: str) -> str:
    """Runs git on the snapshot of task `task_id` with `folder` as its work tree; what it printed. The snapshot's own
    configuration is written anew first, and neither hooks nor a file system monitor run."""
    target = snapshot_dir(store, task_id)
    if target.is_symlink() or not target.is_dir():
        raise HarnessError(f"task {task_id} has no snapshot of its folder (a done task keeps none)")
    config = target / "config"
    if config.is_symlink():
        config.unlink()
    config.write_text(SNAPSHOT_CONFIG, encoding="utf-8")
    line = ["git", "--git-dir", str(target), "--work-tree", folder, "-c", "core.fsmonitor=false",
            "-c", f"core.hooksPath={os.devnull}", "-c", "core.quotepath=false", *args]
    try:
        done = subprocess.run(line, cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              check=False, env={**os.environ, **SNAPSHOT_ENV})
    except OSError as error:
        raise HarnessError(f"the folder {folder} of task {task_id}: {error}") from error
    if done.returncode != 0:
        raise HarnessError(f"git {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def snapshot_add(store: Store, task_id: str, folder: str) -> None:
    """Takes `folder` as it is now into the index of the task's snapshot: every file git's own rules of the folder
    (`.gitignore`) take, without the state of the harness when that is inside the folder."""
    paths = ["."]
    try:
        paths.append(f":(exclude){store.root.resolve().relative_to(Path(folder).resolve()).as_posix()}")
    except ValueError:
        pass
    snapshot_git(store, task_id, folder, "add", "-A", "--", *paths)


def take_snapshot(store: Store, task_id: str) -> dict:
    """Keeps how the folder of task `task_id`, which is no git repository, is now: what the task changes is told
    against it (`change_of`). Anew each time, so nothing left of a snapshot before is read. The folder itself gets
    nothing. The task."""
    task = store.task(task_id)
    folder = task.get("repo")
    if not folder or not Path(folder).is_dir():
        raise HarnessError(f"the folder {folder} of task {task_id} is not there")
    target = snapshot_dir(store, task_id)
    if target.is_symlink():
        target.unlink()
    shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    made = subprocess.run(["git", "init", "-q", "--bare", str(target)], capture_output=True, text=True, check=False)
    if made.returncode != 0:
        raise HarnessError(f"git init: {made.stderr.strip() or made.stdout.strip()}")
    os.chmod(target, 0o700)  # a copy of the folder's files: the owner's only
    snapshot_add(store, task_id, folder)
    snapshot_git(store, task_id, folder, "commit", "-q", "--allow-empty", "-m", f"The folder as task {task_id} starts")
    return store.update_task(task_id, lambda record: record.__setitem__("snapshot", str(target)))


def drop_snapshot(store: Store, task_id: str) -> None:
    """Removes the snapshot of a task that is done: it is as large as the folder. The task still says it had one."""
    if store.task(task_id).get("snapshot"):
        target = snapshot_dir(store, task_id)
        if target.is_symlink():
            target.unlink()
        shutil.rmtree(target, ignore_errors=True)


def change_of(store: Store, task_id: str) -> str:
    """What task `task_id` changed, as a diff: on its branch against its base, or in a folder that is no repository
    against the snapshot from its start (new and removed files too)."""
    task = store.task(task_id)
    if task.get("snapshot"):
        folder = task.get("repo") or ""
        snapshot_add(store, task_id, folder)
        return snapshot_git(store, task_id, folder, "diff", "--cached", "HEAD")
    folder = task.get("worktree") or task.get("repo")
    if not folder or not task.get("branch"):
        raise HarnessError(f"task {task_id} has no change yet: its worker has not started")
    return git(folder, "diff", "--end-of-options", f"{task.get('base') or 'HEAD'}...{task['branch']}") + "\n"


def in_place(task: dict) -> bool:
    """Whether the task works in its folder as it is, which is no git repository: it has a snapshot of it, or will
    get one when its worker starts."""
    repo = task.get("repo")
    if not repo or task.get("branch") or task.get("worktree"):
        return False
    return bool(task.get("snapshot")) or not is_repository(repo)


def busy_with(store: Store, task: dict) -> str | None:
    """The open task (in `working` or `delivery`) that already works in the folder of `task` or in one around or
    inside it, when that folder is no git repository; else `None`. There the tasks share the files themselves."""
    if not in_place(task):
        return None
    mine = Path(task["repo"])
    for other in store.tasks():
        if other.get("id") == task.get("id") or other.get("phase") not in ROLE_OF_PHASE or not in_place(other):
            continue
        theirs = Path(other["repo"])
        if mine == theirs or mine.is_relative_to(theirs) or theirs.is_relative_to(mine):
            return other["id"]
    return None


def refuse_busy(store: Store, task: dict) -> None:
    """Refuses to start `task` while another one is open in its folder that is no git repository."""
    other = busy_with(store, task)
    if other:
        raise HarnessError(f"task {other} is still open in {task['repo']}, which is no git repository: there one task "
                           f"works at a time. Start {task['id']} when {other} is done")


def make_worktree(store: Store, task_id: str, base: str | None) -> dict:
    """Gives the task the folder it works in. In a git repository a branch `harness/<task>` from `base` (else the
    repository's branch) in a worktree of its own. A folder that is no repository is worked in as it is, and a
    snapshot of it is kept (`take_snapshot`); a task that has one stays so, whatever its folder becomes."""
    task = store.task(task_id)
    if task.get("snapshot") or (task.get("worktree") and Path(task["worktree"]).is_dir()):
        return task
    repo = task.get("repo")
    if not repo:
        raise HarnessError(f"task {task_id} has no repository; give it one with harness task new --repo")
    if not Path(repo).is_dir():
        raise HarnessError(f"the folder {repo} of task {task_id} is not there")
    if not is_repository(repo):
        return take_snapshot(store, task_id)
    base = base or task.get("base") or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = f"harness/{task_id}"
    folder = store.root / "worktrees" / task_id
    folder.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, str(folder), base)

    def change(record: dict) -> None:
        record.update({"base": base, "branch": branch, "worktree": str(folder)})

    return store.update_task(task_id, change)


def iteration_text(task: dict) -> str:
    """What the first message of a worker says of its iteration: nothing in the first one."""
    number = iteration_of(task)
    request = task.get("request")
    keep = (" The spec stays as it is; build on what is already done on the branch, do not throw it away.")
    if task.get("reopened"):
        return (f" The task was done and is reopened: this is iteration {number}."
                + (f" The owner wants: {request}" if request else "") + keep)
    if number > 1:
        if task.get("note_from") == "reviewer":
            what = "the reviewer's findings to fix"
        else:
            what = "a new request of the owner"
        return f" This is iteration {number}, with {what}" + (f": {request}" if request else ".") + keep
    return ""


def rounds_text(task: dict) -> str:
    """What the first message of a worker or a reviewer says of the rounds before: nothing when there were none."""
    lines = []
    for item in rounds_of(task):
        verdict = ": ".join(part for part in (item.get("verdict"), item.get("why")) if part)
        lines.append(f"\n- iteration {item.get('iteration')}" + (f" ({verdict})" if verdict else "")
                     + f": {item.get('note') or '-'}")
    return "\n\nWhat was sent back in review so far, the oldest first:" + "".join(lines) if lines else ""


def prompt_for(store: Store, role: str, ref: str, resumed: bool = False) -> tuple[str | None, str, dict]:
    """The first message of `role` on lead or task `ref`, the folder it runs in and its environment. A lead whose
    session is `resumed` hears that instead of who it is: it goes on in the conversation it had."""
    if role == "lead":
        lead = store.lead(ref)
        folder = lead.get("dir") or os.getcwd()
        if resumed:
            text = (f"You are back as the lead of {lead['name']} (lead {lead['id']}): your session was resumed. "
                    "What you ran in the background ended with it. `harness status` shows the tasks as they are now.")
        else:
            text = f"You lead {lead['name']} (lead {lead['id']}). `harness status` shows its tasks."
        text += " " + agents.of_lead(lead).notes
        waiting = sum(1 for note in store.notes(ref) if note.get("state") == "waiting")
        open_notes = sum(1 for note in store.notes(ref) if note.get("state") == "delivered")
        if waiting:
            text += (f" {waiting} note{'s' if waiting > 1 else ''} from the owner wait{'' if waiting > 1 else 's'}"
                     ' for you: `harness note inbox "$HARNESS_LEAD"` shows them.')
        if open_notes:
            text += (f" {open_notes} note{'s' if open_notes > 1 else ''} you got before {'are' if open_notes > 1 else 'is'}"
                     ' not resolved yet: `harness note list --lead "$HARNESS_LEAD"`.')
        return text, folder, {"HARNESS_LEAD": lead["id"]}
    task = store.task(ref)
    spec = store.task_dir(ref) / "spec.md"
    folder = task.get("worktree") or task.get("repo")
    if not folder or not Path(folder).is_dir():
        raise HarnessError(f"task {ref} has no worktree yet: harness task worktree {ref}")
    number = iteration_of(task)
    request = task.get("request")
    note = task.get("note")
    if role == "worker":
        text = (
            f"Work on task {ref}: {task['title']}. The spec is {spec}. Work in {folder}"
            + (f" on branch {task['branch']}" if task.get("branch") else "")
            + f". When it is done, run `harness task phase {ref} delivery`."
            + iteration_text(task)
        )
        if task.get("snapshot"):
            text += (" The folder is no git repository: change its files where they are and commit nothing. The "
                     "reviewer sees what changed there since the task started.")
        elif not agents.of_task(store, task).commits:
            text += (" Do not commit: your sandbox keeps git's folder read-only. The harness commits what is in "
                     "your folder to the branch when you hand the task over.")
        if note and note != request:
            text += f" The lead's answer: {note}"
    else:
        if task.get("snapshot"):
            change = (f"The work is in {folder}, which is no git repository: `harness task diff {ref}` shows what "
                      "changed there since the task started.")
        else:
            change = (f"The change is `git -C {folder} diff {task.get('base') or 'HEAD'}..."
                      f"{task.get('branch') or 'HEAD'}`.")
        text = f"Review task {ref}: {task['title']}. The spec is {spec}. {change}"
        if number > 1:
            asked = "the owner asked for" if task.get("note_from") != "reviewer" else "the reviewer sent back to fix"
            text += f" This is iteration {number}" + (f"; what {asked}: {request}" if request else "") + "."
        text += (f" Send it back with `harness task phase {ref} working --note ... --verdict {'|'.join(VERDICTS)}"
                 f" --why ...`; when it meets the spec, approve it with `harness task approve {ref} --note ...`,"
                 " never `done`: the owner closes it.")
        if note and note != request:
            text += f" Last note: {note}"
    text += rounds_text(task)
    return text, folder, {"HARNESS_TASK": ref, **({"HARNESS_LEAD": task["lead"]} if task.get("lead") else {})}


def start_role(store: Store, task_id: str) -> str | None:
    """Starts the role of the task's phase in the background (`harness.background`): its session, or `None` when
    nothing starts (no role in that phase, or `HARNESS_NO_AUTOSTART`) or it was only asked for (from inside a
    sandbox). Before a reviewer, the work of a worker that does not commit is committed (`commit_work`)."""
    role = ROLE_OF_PHASE.get(store.task(task_id).get("phase"))
    if role is None or not background.enabled():
        return None
    if role == "reviewer" and not agents.inside():
        # What the worker left uncommitted, where the worker of its agent does not commit.
        try:
            commit_work(store, task_id)
        except HarnessError as error:
            store.ask_owner(task_id, f"The work of the worker could not be committed: {error}")
            raise
    return background.start(store, role, task_id, prompt_for)


def commit_work(store: Store, task_id: str) -> bool:
    """Commits what the worker left in the task's folder, on the branch it is on, for an agent whose worker does not
    commit (`commits`): everything there, as git's own rules of the repository take it, with the task's title as
    the message. Whether something was committed. A commit git refuses is the owner's to see."""
    task = store.task(task_id)
    folder = task.get("worktree") or task.get("repo")
    if task.get("snapshot") or not folder or not Path(folder).is_dir() or agents.of_task(store, task).commits:
        return False
    if run_git(folder, "rev-parse", "--is-inside-work-tree").returncode != 0:
        return False
    if not git(folder, "status", "--porcelain"):
        return False
    git(folder, "add", "-A")
    number = iteration_of(task)
    message = task["title"] + (f" (iteration {number})" if number > 1 else "")
    git(folder, "commit", "-q", "-m", message, "-m", f"Task {task_id} of the Panesmith harness, by its worker.")
    return True


def serve_starts(store: Store) -> None:
    """Starts the roles that were asked for from inside a sandbox (`Store.ask_start`), each on a task still in the
    phase of that role: a worker gets the task's worktree first. What fails waits on the task for the owner."""
    if agents.inside() or not background.enabled():
        return
    for task_id, role in store.claim_starts():
        try:
            task = store.task(task_id)
            if ROLE_OF_PHASE.get(task.get("phase")) != role:
                continue
            if role == "worker" and task.get("repo") and not task.get("worktree"):
                try:
                    make_worktree(store, task_id, None)
                except HarnessError as error:
                    store.ask_owner(task_id, f"The worker did not start: {error}")
                    continue
            start_role(store, task_id)
        except HarnessError:
            continue


def move(store: Store, task_id: str, phase: str, note: str | None, note_from: str | None = None,
         start: bool = True, verdict: str | None = None, why: str | None = None) -> dict:
    """Moves the task to `phase` (`review`, the old name, is `delivery`); `working` starts its worker in the background
    (in its worktree, made first when it has a repository) and `delivery` its reviewer. `start=False` leaves the
    starting to the caller (`start_role`). A task does not start in a folder that is no repository while another one
    is open there (`refuse_busy`); a done one leaves its snapshot of such a folder. A reviewer (`note_from`) sends a
    task back only with its `verdict` and `why`; when that stops the task (`harness.store.stopped`), nothing starts."""
    phase = phase_name(phase)
    if phase == "working":
        task = store.task(task_id)
        if task.get("phase") == "done":
            raise HarnessError(f'task {task_id} is done; harness task reopen {task_id} --note "<what to do>" opens it '
                               "again")
        if task.get("phase") == "spec":
            refuse_busy(store, task)
        if task.get("phase") == "delivery" and note_from == "reviewer":
            need_verdict(task_id, note, verdict, why)
        if task.get("repo") and not task.get("worktree") and not agents.inside():
            make_worktree(store, task_id, None)
    if stopped(store.set_phase(task_id, phase, note, note_from, verdict, why)):
        return store.task(task_id)
    if phase == "done":
        drop_snapshot(store, task_id)
    if start:
        start_role(store, task_id)
    return store.task(task_id)


def reopen(store: Store, task_id: str, note: str | None, base: str | None = None, start: bool = True) -> dict:
    """Opens done task `task_id` again as a new iteration in `working`, with what the owner wants (`note`), and starts
    its worker. Its worktree and branch go on where they are; a worktree removed meanwhile is made again on the branch;
    a branch removed too is made anew from `base`, else from the task's base while it is there. A task in a folder
    that is no repository gets a new snapshot of it, as the folder is now."""
    refuse_in_task("reopen a task", "the owner decides that, through the lead")
    note = check_note(note)
    if not note:
        raise HarnessError("say what the reopened task is to do: --note")
    task = store.task(task_id)
    if task.get("phase") != "done":
        raise HarnessError(f"task {task_id} is in {task.get('phase')}; only a done task is reopened")
    refuse_busy(store, task)
    repo = task.get("repo")
    new_base = None
    if repo and task.get("branch"):
        branch = task["branch"]
        folder = Path(task.get("worktree") or store.root / "worktrees" / task_id)
        has_branch = run_git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
        if folder.is_dir():
            if not has_branch:
                raise HarnessError(f"the worktree {folder} is there but its branch {branch} is gone: remove the "
                                   "worktree (git worktree remove) and reopen again")
        else:
            git(repo, "worktree", "prune")
            folder.parent.mkdir(parents=True, exist_ok=True)
            if has_branch:
                git(repo, "worktree", "add", str(folder), branch)
            else:
                start_at = base
                if start_at is None and task.get("base") and has_ref(repo, task["base"]):
                    start_at = task["base"]
                if start_at is None:
                    gone = f"; its base {task['base']} is gone too" if task.get("base") else ""
                    raise HarnessError(f"the branch {branch} of task {task_id} is gone{gone}: say where it starts "
                                       "anew with --base <branch>")
                if not has_ref(repo, start_at):
                    raise HarnessError(f"no branch or commit {start_at} in {repo}")
                git(repo, "worktree", "add", "-b", branch, str(folder), start_at)
                new_base = start_at
        if str(folder) != task.get("worktree"):
            store.update_task(task_id, lambda record: record.__setitem__("worktree", str(folder)))
    elif task.get("snapshot"):
        take_snapshot(store, task_id)
    elif repo:
        make_worktree(store, task_id, base)
    store.reopen(task_id, note, new_base)
    if start:
        start_role(store, task_id)
    return store.task(task_id)
'''

SOURCES['panel.main'] = r'''"""The backend of the control panel of the harness: the tasks of all leads by phase, and the actions on them.

Every `TICK_S` seconds the backend asks Panesmith for the terminals; with the answer it reads the leads and tasks of
the harness's state and the agent session of each recorded role, and sends `state` when it changed. Every
`AGENTS_TICKS` ticks it asks Panesmith for the agents too: a lead may run in one the user connected and that has the
plugin of the harness, and the window lets the owner choose only when there is more than one. On every tick it also
starts the roles asked for by a role that may not start them itself (`harness.tasks.serve_starts`).

From the window:
- `state`: answers `state`;
- `new_lead` (`name`, `dir`, `agent`): a new lead and its layout: a terminal that runs `harness run lead <lead>` and
  its cockpit (`lead-cockpit`); the layout shows. `name` has 1 to 24 characters (`store.MAX_LEAD_NAME`), as the
  name of a layout of Panesmith has; `dir` is the folder the lead works in, one that is there (a lead of the panel always has one).
  `agent` is one of `agents` of the state; without it the lead runs in the only one there is, else in the default
  one;
- `open_lead` (`lead`): shows the lead's layout, or opens it anew when it is gone;
- `open_task` (`task`): the same for the lead of the task; a task whose lead was removed has no layout, which the
  events say;
- `clear_events`: forgets the events;
- `remove_lead` (`lead`, `tasks`: `keep` or `delete`): removes the lead (`Store.remove_lead`); its layout stays;
- the workers and reviewers work in the background and start by themselves when their task moves on
  (`harness.background`): the owner talks to the lead, and answers here only a task its reviewer approved;
- `show` (`task`, `role`): shows the terminal the role's session runs in;
- `task_done` (`task`): the owner closes a task in `delivery`;
- `task_iterate` (`task`, `note`: what to do, 1 to 2000 characters): the owner asks for another iteration of a task in
  `delivery`, as `harness task phase <task> working --note <note>`: its worker starts again in the background, in the
  same worktree and on the same branch;
- `set_done_days` (`days`: 1 to 3650, or `null` for all): how long a done task still shows, here and in the cockpits
  (`Store.set_done_days`).

To the window: `state` (`agents`: the agents a new lead may run in, each `id` and `title`; `leads`, each with its
`agent` and with `tasks` and `open`: how many tasks it has and how many of them are not done,
all of them, also the done ones outside the window; `tasks`: the tasks not done and the done ones within the window, a done one with its
`done_at`, each with its `iteration` and `approved` (its reviewer approved it, it waits for the owner); `settings`: `done_days`; `error`;
`events`: what happened in the last `EVENTS_S` seconds, the latest first), `result` (`action`, `ok`, `error`), `error` (`error`).

The events (`Events`) are what the owner had nowhere else to see: every action that failed and every `error`, and
what changed on the tasks and leads between two states (a task moved on, its reviewer approved it, it asks the owner,
a role started or ended, a lead came or went). They live in the window's backend: a new one starts without them.

Panesmith hears `{"panesmith": {"id", "op", ...}}` (`terminals`, `agents`, `layouts`, `open-layout`, `show-layout`,
`run`, `show`) and answers `{"panesmith": {"id", "ok", ...}}` on stdin. One action runs at a time: a flow is a generator
whose every `yield` is a request to Panesmith and whose `return` is the error or `None`.
"""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
from pathlib import Path

from harness import agents as agents_lib
from harness import background as background_lib
from harness import sessions as sessions_lib
from harness import tasks as tasks_lib
from harness.store import MAX_NOTE, HarnessError, Store, check_lead_name, done_time, iteration_of, shown_tasks

TICK_S = 2.0
AGENTS_TICKS = 5  # the agents are asked for on every fifth tick
TIMEOUT_S = 30.0
EVENTS_S = 30 * 60  # how long an event shows
MAX_EVENTS = 200
PHASE_TITLES = {"spec": "Spec", "working": "Working", "delivery": "Delivery", "done": "Done"}
ACTION_TITLES = {"new_lead": "New lead", "open_lead": "Open lead", "open_task": "Open task", "remove_lead": "Remove lead",
                 "show": "Show", "task_done": "Done", "task_iterate": "Another iteration",
                 "set_done_days": "Done tasks shown"}
MAX_MESSAGE = 1_000_000
ROLES = ("worker", "reviewer")
TERMINAL = re.compile(r"[^a-z0-9-]+")


def terminal_name(role, task):
    """A terminal's name: lower case letters, digits and dashes."""
    return TERMINAL.sub("-", f"{role}-{task}".lower()).strip("-")[:40]


def start_in_background(store, task_id):
    """Starts the role of the task's phase without holding the window up (starting one takes seconds); what fails waits
    on the task for the owner (`harness.background`)."""

    def run():
        try:
            tasks_lib.start_role(store, task_id)
        except HarnessError:
            pass

    threading.Thread(target=run, daemon=True).start()


def serve_in_background(store):
    """Starts the roles asked for (`harness.tasks.serve_starts`) without holding the window up; the thread."""

    def run():
        try:
            tasks_lib.serve_starts(store)
        except HarnessError:
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def agents_of(answer):
    """The agents of the harness a lead may run in, from what Panesmith says of its agents: those the user connected
    and that have the plugin of the harness. A Panesmith that does not know the request names none."""
    ready = {item.get("id") for item in answer if isinstance(item, dict)
             and item.get("connected") is True and item.get("plugin") == "added"}
    return [name for name, agent in agents_lib.ADAPTERS.items() if agent.panesmith in ready]


def lead_tiles(lead):
    """The layout of a lead: its terminal on the left (a bit over a third), its cockpit on the right."""
    # Named by the lead's id: Panesmith keeps the names of terminals unique, so the terminals of two leads differ.
    terminal = {"terminal": {"name": lead["id"], "dir": lead.get("dir"), "run": "lead", "args": {"lead": lead["id"]}}}
    cockpit = {"window": {"app": "lead-cockpit", "params": {"lead": lead["id"]}, "title": f"{lead['name']} · cockpit"}}
    if not lead.get("dir"):
        del terminal["terminal"]["dir"]
    return {"row": [{"share": 0.36, **terminal}, {"share": 0.64, **cockpit}]}


class Events:
    """What happened, the latest first: `{"at": ms since the epoch, "level", "text"}` with `detail` when there is more
    to say. `level` is `error` (failed), `ask` (waits for the owner), `good` (approved, done), `info` (started) or
    `""`. An event shows for `EVENTS_S` seconds, at most `MAX_EVENTS` of them."""

    def __init__(self, now=time.time):
        self.now = now
        self.items = []

    def add(self, level, text, detail=None):
        item = {"at": int(self.now() * 1000), "level": level, "text": text}
        if detail:
            item["detail"] = detail
        self.items.insert(0, item)
        del self.items[MAX_EVENTS:]

    def recent(self):
        since = int((self.now() - EVENTS_S) * 1000)
        self.items = [item for item in self.items if item["at"] >= since]
        return list(self.items)

    def clear(self):
        self.items = []


def snapshot(task, roles):
    """What of a task the events follow."""
    return {"title": task.get("title") or task.get("id"), "phase": task.get("phase"), "approved": task.get("approved") is True,
            "needs_owner": task.get("needs_owner") is True, "note": task.get("note"), "note_from": task.get("note_from"),
            "roles": {role: (session["state"], session["waiting"]) for role, session in roles.items()}}


def changes(before, after):
    """The events of what changed from the tasks `before` to the tasks `after` (`{id: snapshot}`): `(level, text)`."""
    found = []
    for task_id, now in after.items():
        was = before.get(task_id)
        title = now["title"]
        if was is None:
            if now["phase"] != "done":  # a done one shows again when the window of done tasks grows
                found.append(("", f"New task {title} in {PHASE_TITLES.get(now['phase'], now['phase'])}."))
            continue
        if now["phase"] != was["phase"]:
            if now["phase"] == "done":
                found.append(("good", f"{title} is done."))
            elif was["phase"] == "delivery" and now["phase"] == "working":
                who = "the owner asked for another iteration" if now["note_from"] == "owner" else "the reviewer found what to fix"
                found.append(("", f"{title} went back to Working: {who}."))
            else:
                found.append(("", f"{title} went to {PHASE_TITLES.get(now['phase'], now['phase'])}."))
        if now["approved"] and not was["approved"]:
            found.append(("good", f"The reviewer approved {title}: it waits for you."))
        elif now["needs_owner"] and not now["approved"] and (not was["needs_owner"] or now["note"] != was["note"]):
            found.append(("ask", f"{title} asks you: {now['note']}" if now["note"] else f"{title} waits for you."))
        for role in ROLES:
            state, waiting = now["roles"].get(role, (None, None))
            old_state, old_waiting = was["roles"].get(role, (None, None))
            running, ran = state not in (None, "ended"), old_state not in (None, "ended")
            if running and not ran:
                found.append(("info", f"The {role} of {title} started."))
            elif ran and not running and state == "ended":
                found.append(("", f"The {role} of {title} ended."))
            if state == "waiting" and (old_state != "waiting" or waiting != old_waiting):
                found.append(("ask", f"The {role} of {title} waits for you: {waiting}." if waiting else f"The {role} of {title} waits for you."))
    return found


class Panel:
    def __init__(self, send, store=None, sessions=None, clock=time.monotonic, start=start_in_background,
                 serve=serve_in_background, now=time.time):
        self.events = Events(now)
        self.seen = None  # the tasks of the last state, `{id: snapshot}`; the leads, `{id: name}`
        self.seen_leads = None
        self.failed = None  # the error of the last state, said once
        self._send = send
        self.store = store or Store()
        self.start = start  # starts the role of a task's phase: `start(store, task_id)`
        self.serve = serve  # starts the roles asked for: `serve(store)`, the thread that does
        self.serving = None
        self.agents = []  # the agents a new lead may run in, by name
        self.asked_agents = None  # the id of the `agents` request that waits for its answer
        self.ticks = 0
        self.sessions = sessions or sessions_lib.Sessions()
        self.clock = clock
        self.requests = 0
        self.asked = None  # the id of the `terminals` request that waits for its answer
        self.terminals = []
        self.operation = None  # {"flow", "action", "request", "deadline"}
        self.last = None

    # -- state -------------------------------------------------------------------------------------------------------

    def send(self, message):
        """To the window; what failed is an event too."""
        if message.get("type") == "result" and not message.get("ok") and message.get("error"):
            self.events.add("error", f"{ACTION_TITLES.get(message.get('action'), message.get('action'))}: {message['error']}")
        elif message.get("type") == "error" and message.get("error"):
            self.events.add("error", message["error"])
        self._send(message)
        if message.get("type") == "error":
            self.send_state()  # a result is followed by the state anyway

    def request(self, body):
        self.requests += 1
        request = str(self.requests)
        self.send({"panesmith": {"id": request, **body}})
        return request

    def tick(self):
        if self.asked is None:
            self.asked = self.request({"op": "terminals"})
        if self.ticks % AGENTS_TICKS == 0:
            self.asked_agents = self.request({"op": "agents"})
        self.ticks += 1
        if self.serving is None or not self.serving.is_alive():
            self.serving = self.serve(self.store)
        self.check_timeout()

    def build(self):
        live = sessions_lib.registry()
        terminal_of = sessions_lib.Shells(self.terminals).terminal_of
        status = self.store.status()
        settings = self.store.settings()
        names = {lead["id"]: lead["name"] for lead in status["leads"]}
        pids = set()
        tasks = []
        seen = {}
        for task in shown_tasks(status["tasks"], settings["done_days"]):
            recorded = task.get("sessions") if isinstance(task.get("sessions"), dict) else {}
            roles = {}
            for role in ROLES:
                session = self.sessions.session(recorded.get(role), live, agents=False)
                if isinstance(recorded.get(role), dict):
                    pids.add(recorded[role].get("pid"))
                if session is not None:
                    roles[role] = {"state": session["state"], "waiting": session["waiting"],
                                   "background": session.get("background") is True,
                                   "terminal": terminal_of(session["pid"]) if session["state"] != "ended" else None}
            seen[task.get("id")] = snapshot(task, roles)
            tasks.append({key: task.get(key) for key in ("id", "title", "phase", "note", "note_from", "needs_owner", "lead",
                                                          "branch")}
                         | {"lead_name": names.get(task.get("lead")), "roles": roles,
                            "done_at": done_time(task) if task.get("phase") == "done" else None,
                            "iteration": iteration_of(task), "approved": task.get("approved") is True})
        self.sessions.forget(pids)
        # The counts of every task of a lead, the hidden done ones too: removing a lead with `tasks: delete` deletes them.
        counts = {}
        for task in status["tasks"]:
            count = counts.setdefault(task.get("lead"), {"tasks": 0, "open": 0})
            count["tasks"] += 1
            count["open"] += task.get("phase") != "done"
        leads = [{key: lead.get(key) for key in ("id", "name", "dir", "layout")}
                 | {"agent": self.agent_title(lead)}
                 | counts.get(lead["id"], {"tasks": 0, "open": 0}) for lead in status["leads"]]
        agents = [{"id": name, "title": agents_lib.ADAPTERS[name].title} for name in self.agents]
        self.follow(seen, {lead["id"]: lead["name"] for lead in status["leads"]})
        return {"type": "state", "agents": agents, "leads": leads, "tasks": tasks, "settings": settings, "error": None,
                "events": self.events.recent()}

    def follow(self, tasks, leads):
        """The events of what changed since the last state; the first state is where they start from."""
        if self.seen is not None:
            for level, text in changes(self.seen, tasks):
                self.events.add(level, text)
            for lead_id, name in leads.items():
                if lead_id not in self.seen_leads:
                    self.events.add("", f"New lead {name}.")
            for lead_id, name in self.seen_leads.items():
                if lead_id not in leads:
                    self.events.add("", f"The lead {name} was removed.")
        self.seen, self.seen_leads, self.failed = tasks, leads, None

    @staticmethod
    def agent_title(lead):
        """The name of the agent the lead runs in, as the owner knows it."""
        try:
            return agents_lib.of_lead(lead).title
        except HarnessError:
            return lead.get("agent")

    def send_state(self, force=False):
        try:
            message = self.build()
        except HarnessError as failure:
            if str(failure) != self.failed:
                self.failed = str(failure)
                self.events.add("error", f"The state of the harness cannot be read: {failure}")
            message = {"type": "state", "agents": [], "leads": [], "tasks": [], "settings": None, "error": str(failure),
                       "events": self.events.recent()}
        if not force and message == self.last:
            return
        self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self._send({"type": "error", "error": "The tasks are too many to show."})
            return
        self._send(message)

    # -- messages ----------------------------------------------------------------------------------------------------

    def handle(self, message):
        if isinstance(message, dict) and set(message) == {"panesmith"}:
            self.answer(message["panesmith"])
            return
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "state":
            self.send_state(force=True)
        elif kind == "new_lead":
            self.start_operation(kind, self.new_lead_flow(message.get("name"), message.get("dir"), message.get("agent")))
        elif kind == "open_lead":
            self.start_operation(kind, self.open_lead_flow(message.get("lead")))
        elif kind == "open_task":
            self.start_operation(kind, self.open_task_flow(message.get("task")))
        elif kind == "clear_events":
            self.events.clear()
            self.send_state()
        elif kind == "remove_lead":
            self.start_operation(kind, self.remove_lead_flow(message.get("lead"), message.get("tasks", "keep")))
        elif kind == "show":
            self.start_operation(kind, self.show_flow(message.get("task"), message.get("role")))
        elif kind == "set_done_days":
            self.set_done_days(message)
        elif kind in ("task_done", "task_iterate"):
            self.deliver(kind, message)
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
        if body.get("id") is not None and body.get("id") == self.asked_agents:
            self.asked_agents = None
            self.agents = agents_of(body.get("agents") or []) if body.get("ok") else []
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

    def deliver(self, action, message):
        """The owner's answer to a task in `delivery`: `task_done` closes it, `task_iterate` sends it back to `working`
        with what to do and starts its worker. Saved at once, then the new `state`."""
        error = None
        task_id = message.get("task")
        try:
            if not isinstance(task_id, str):
                raise HarnessError("task is the id of a task")
            phase = self.store.task(task_id).get("phase")
            if phase != "delivery":
                raise HarnessError(f"task {task_id} is in {phase}; the owner answers a task in delivery")
            if action == "task_done":
                tasks_lib.move(self.store, task_id, "done", None, start=False)
            else:
                note = message.get("note")
                if not isinstance(note, str) or not note.strip():
                    raise HarnessError("say what to do in the next iteration")
                if len(note.strip()) > MAX_NOTE:
                    raise HarnessError(f"what to do has at most {MAX_NOTE} characters")
                tasks_lib.move(self.store, task_id, "working", note, "owner", start=False)
                self.start(self.store, task_id)
        except HarnessError as failure:
            error = str(failure)
        self.send({"type": "result", "action": action, "ok": error is None, "error": error,
                   "task": task_id if isinstance(task_id, str) else None})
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

    def new_lead_flow(self, name, folder, agent=None):
        try:
            name = check_lead_name(name if isinstance(name, str) else "")
        except HarnessError as error:
            return str(error)
        if not isinstance(folder, str) or not folder.strip():
            return "a lead needs a folder: choose the one it works in"
        if not Path(folder).expanduser().is_dir():
            return "the folder of the lead is not there"
        if agent is None and len(self.agents) == 1:
            agent = self.agents[0]
        if agent is not None and agent not in (self.agents or agents_lib.ADAPTERS):
            return "the agent is one of those the lead may run in"
        lead = self.store.new_lead(name, folder, agent)
        return (yield from self.open_layout(lead))

    def open_lead_flow(self, lead_id, task=None):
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
            error = yield from self.open_layout(lead)
            if error is None:
                self.events.add("info", f"The layout of {lead['name']} was closed: it opened again"
                                + (f" for {task}." if task else "."))
            return error
        return (yield from self.open_layout(lead))

    def open_task_flow(self, task_id):
        """The layout of the task's lead: the lead's terminal and its cockpit, where the task is."""
        if not isinstance(task_id, str):
            return "task is the id of a task"
        task = self.store.task(task_id)
        title = task.get("title") or task_id
        lead_id = task.get("lead")
        if not lead_id:
            return f"{title} has no lead, so it has no layout to show."
        try:
            self.store.lead(lead_id)
        except HarnessError:
            return f"the lead of {title} ({lead_id}) was removed, so it has no layout to show."
        return (yield from self.open_lead_flow(lead_id, title))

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
    # The process that runs a role in the background is this program too (`harness.background`).
    background_lib.SCRIPT = script
    if argv[1:2] == ["background-run"] and len(argv) == 5:
        store = Store()
        return background_lib.run(store, argv[2], argv[3], argv[4], tasks_lib.prompt_for,
                                  lambda: tasks_lib.serve_starts(store))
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
    sys.exit(sys.modules['panel.main'].main(sys.argv, __file__))
