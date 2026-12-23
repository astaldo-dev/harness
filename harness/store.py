"""The state of the harness: leads and their tasks, as JSON files.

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
