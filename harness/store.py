"""The state of the harness: leads and their tasks, as JSON files.

Everything lives under one folder, `state_dir()`:

- `leads/<id>.json`: a lead, the agent session that plans with the owner.
- `tasks/<id>/task.json`: a task, its phase and the agent session of each role
  that runs or ran last on it (its agent and process, nothing more: the
  harness keeps no metrics, durations or token counts).
- `tasks/<id>/spec.md`: what the task is to do, written by the lead.
- `settings.json`: the settings of the whole harness: `done_days`, how many days a done task still shows in the
  Control panel and the cockpits (`null`: all of them; without the file `DONE_DAYS`).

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

    def status(self) -> dict:
        """Everything the windows show."""
        return {"leads": self.leads(), "tasks": self.tasks(), "phases": list(PHASES)}
