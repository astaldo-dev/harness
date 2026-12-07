"""`harness`: the leads and tasks of the harness, and its roles in a terminal.

    harness status [--json]
    harness lead new <name> [--dir <folder>] | list [--json] | show <lead>
    harness lead remove <lead> [--tasks keep|delete]
                                  (its tasks stay without a lead, or their folders in the state go too;
                                  worktrees and branches stay)
    harness task new <title> [--lead <lead>] [--repo <folder>] [--base <branch>]
    harness task list [--json] | show <task> | path <task>
    harness task worktree <task> [--base <branch>]
    harness task phase <task> <spec|working|review|done> [--note <text>]
                                  (working starts its worker, review its reviewer, in the background)
    harness task ask <task> <what the owner is to decide>
    harness settings                       (the settings of the harness)
    harness settings done-days <n|all>     (how many days, 1 to 3650, a done task still shows in the Control panel
                                            and the cockpits; all: every one)
    harness note new <title> [--body <text>] [--color <color>]
    harness note list [--lead <lead>] [--json] | show <note> | remove <note>
    harness note send <note> --lead <lead> [--extra <text>]   (it waits for the lead)
    harness note inbox <lead>     (the notes that wait for the lead, from now delivered)
    harness note wait <lead>      (waits until a note comes for the lead, then as inbox)
    harness note done <note> [--result <text>]
    harness attach <task> [worker|reviewer]   (a background session in this terminal)
    harness run lead <lead> | run worker <task> | run reviewer <task>
    harness agent install | uninstall        (the roles for the agent, $HARNESS_AGENT or claude)
    harness version

`run` starts the role's agent in the current terminal, in the folder of its
lead or task: the lead runs so in its terminal of Panesmith. Workers and
reviewers start in the background when their task moves on.

Notes are what the owner sticks on the board of the Notes window for a lead:
the lead runs `harness note wait` in the background, so a note sent to it
wakes it up; one that is not running gets it when it starts.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import agents, background
from .store import MAX_DONE_DAYS, NOTE_COLORS, PHASES, HarnessError, Store

HERE = Path(__file__).resolve().parent.parent
WAIT_S = 2.0  # how often `harness note wait` looks for a note


def version() -> str:
    try:
        return (HERE / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def print_json(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def line_of(task: dict) -> str:
    owner = " ⚑" if task.get("needs_owner") else ""
    lead = task.get("lead") or "-"
    return f"{task['id']}\t{task['phase']}{owner}\t{lead}\t{task['title']}"


def days_text(days) -> str:
    return "all" if days is None else str(days)


def parse_days(text: str):
    """`all`, or whole days from 1 to `MAX_DONE_DAYS`."""
    if text == "all":
        return None
    if not text.isdigit():
        raise HarnessError(f"done-days is a number of days from 1 to {MAX_DONE_DAYS}, or all")
    return int(text)


def line_of_note(note: dict) -> str:
    return f"{note['id']}\t{note.get('state')}\t{note.get('lead') or '-'}\t{note['title']}"


def print_inbox(notes: list[dict], lead: str) -> None:
    """The notes a lead gets: what each asks, and how to say it is resolved."""
    if not notes:
        print(f"No note waits for {lead}.")
        return
    print(f"{len(notes)} note{'s' if len(notes) > 1 else ''} from the owner for {lead}:")
    for note in notes:
        print()
        print(f"## {note['title']} ({note['id']})")
        if note.get("body"):
            print()
            print(note["body"])
        if note.get("extra"):
            print()
            print(f"Extra description: {note['extra']}")
    print()
    print('When one is resolved: harness note done <note> --result "<what came of it>"')


def wait_for_notes(store: Store, lead: str) -> list[dict]:
    """Looks every `WAIT_S` seconds until a note waits for `lead`, and delivers it."""
    while True:
        notes = store.deliver_notes(lead)
        if notes:
            return notes
        time.sleep(WAIT_S)


def git(repo: str, *args: str) -> str:
    done = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise HarnessError(f"git {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def make_worktree(store: Store, task_id: str, base: str | None) -> dict:
    """A branch `harness/<task>` from `base` (else the repository's branch) in a worktree of its own."""
    task = store.task(task_id)
    if task.get("worktree") and Path(task["worktree"]).is_dir():
        return task
    repo = task.get("repo")
    if not repo:
        raise HarnessError(f"task {task_id} has no repository; give it one with harness task new --repo")
    base = base or task.get("base") or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = f"harness/{task_id}"
    folder = store.root / "worktrees" / task_id
    folder.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, str(folder), base)

    def change(record: dict) -> None:
        record.update({"base": base, "branch": branch, "worktree": str(folder)})

    return store.update_task(task_id, change)


def prompt_for(store: Store, role: str, ref: str) -> tuple[str | None, str, dict]:
    """The first message of `role` on lead or task `ref`, the folder it runs in and its environment."""
    if role == "lead":
        lead = store.lead(ref)
        folder = lead.get("dir") or os.getcwd()
        text = f"You lead {lead['name']} (lead {lead['id']}). `harness status` shows its tasks."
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
    if role == "worker":
        text = (
            f"Work on task {ref}: {task['title']}. The spec is {spec}. Work in {folder}"
            + (f" on branch {task['branch']}" if task.get("branch") else "")
            + f". When it is done, run `harness task phase {ref} review`."
        )
        if task.get("note"):
            text += f" The reviewer sent it back: {task['note']}"
    else:
        change = f"git -C {folder} diff {task.get('base') or 'HEAD'}...{task.get('branch') or 'HEAD'}"
        text = (
            f"Review task {ref}: {task['title']}. The spec is {spec}. The change is `{change}`."
            f" Send it back with `harness task phase {ref} working --note ...` or mark it `done`."
        )
        if task.get("note"):
            text += f" Last note: {task['note']}"
    return text, folder, {"HARNESS_TASK": ref, **({"HARNESS_LEAD": task["lead"]} if task.get("lead") else {})}


def move(store: Store, task_id: str, phase: str, note: str | None) -> dict:
    """Moves the task to `phase`; `working` starts its worker in the background (in its worktree, made first when it
    has a repository) and `review` its reviewer (`harness.background`)."""
    if phase == "working":
        task = store.task(task_id)
        if task.get("repo") and not task.get("worktree"):
            make_worktree(store, task_id, None)
    record = store.set_phase(task_id, phase, note)
    roles = {"working": "worker", "review": "reviewer"}
    if phase in roles and background.enabled():
        background.start(store, roles[phase], task_id, prompt_for)
    return store.task(task_id)


def attach(store: Store, task_id: str, role: str | None) -> None:
    """Shows the background session of the task's `role` (else of the role of its phase) in this terminal."""
    task = store.task(task_id)
    role = role or ("reviewer" if task.get("phase") == "review" else "worker")
    session = (task.get("sessions") or {}).get(role) or {}
    if not session.get("session"):
        raise HarnessError(f"task {task_id} has no {role} in the background")
    line = agents.adapter(session.get("agent") or agents.agent_name()).attach(session["session"])
    try:
        os.execvp(line[0], line)
    except OSError as error:
        raise HarnessError(f"{line[0]} cannot start: {error}") from error


def run_role(store: Store, role: str, ref: str) -> None:
    """Starts `role` on `ref` in this terminal: the process becomes the agent's, so its pid is the session's. A worker
    on a task in `spec` gets the task's worktree (when the task has a repository) and moves it to `working`."""
    agent = agents.adapter(agents.agent_name())
    if role == "worker":
        task = store.task(ref)
        if task.get("repo") and not task.get("worktree"):
            make_worktree(store, ref, None)
        if task.get("phase") == "spec":
            store.set_phase(ref, "working")
    text, folder, env = prompt_for(store, role, ref)
    session = {"role": role, "agent": agent.name, "pid": os.getpid()}
    if role == "lead":
        store.set_session("lead", ref, role, session)
    else:
        store.set_session("task", ref, role, session)
    os.chdir(folder)
    os.environ.update(env)
    line = agent.command(role, text)
    try:
        os.execvp(line[0], line)
    except OSError as error:
        raise HarnessError(f"{line[0]} cannot start: {error}") from error


def agent_target(store: Store, agent: str) -> Path:
    return store.root / "agents" / agent


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="harness", description="The leads and tasks of the Panesmith harness.")
    sub = top.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="leads and tasks")
    status.add_argument("--json", action="store_true")

    lead = sub.add_parser("lead", help="leads").add_subparsers(dest="action", required=True)
    new = lead.add_parser("new")
    new.add_argument("name")
    new.add_argument("--dir")
    lead.add_parser("list").add_argument("--json", action="store_true")
    lead.add_parser("show").add_argument("lead")
    remove = lead.add_parser("remove")
    remove.add_argument("lead")
    remove.add_argument("--tasks", choices=["keep", "delete"], default="keep")

    task = sub.add_parser("task", help="tasks").add_subparsers(dest="action", required=True)
    new = task.add_parser("new")
    new.add_argument("title")
    new.add_argument("--lead")
    new.add_argument("--repo")
    new.add_argument("--base")
    task.add_parser("list").add_argument("--json", action="store_true")
    task.add_parser("show").add_argument("task")
    task.add_parser("path").add_argument("task")
    worktree = task.add_parser("worktree")
    worktree.add_argument("task")
    worktree.add_argument("--base")
    phase = task.add_parser("phase")
    phase.add_argument("task")
    phase.add_argument("phase", choices=PHASES)
    phase.add_argument("--note")
    ask = task.add_parser("ask")
    ask.add_argument("task")
    ask.add_argument("note")

    settings = sub.add_parser("settings", help="the settings of the harness")
    settings_sub = settings.add_subparsers(dest="action")
    settings_sub.add_parser("done-days", help="how many days a done task still shows").add_argument("days", help="1 to 3650, or all")

    note = sub.add_parser("note", help="the owner's notes for the leads").add_subparsers(dest="action", required=True)
    new = note.add_parser("new")
    new.add_argument("title")
    new.add_argument("--body")
    new.add_argument("--color", choices=NOTE_COLORS)
    listing = note.add_parser("list")
    listing.add_argument("--lead")
    listing.add_argument("--json", action="store_true")
    note.add_parser("show").add_argument("note")
    note.add_parser("remove").add_argument("note")
    send = note.add_parser("send")
    send.add_argument("note")
    send.add_argument("--lead", required=True)
    send.add_argument("--extra")
    note.add_parser("inbox").add_argument("lead")
    note.add_parser("wait").add_argument("lead")
    done = note.add_parser("done")
    done.add_argument("note")
    done.add_argument("--result")

    attach_parser = sub.add_parser("attach", help="show a task's background session in this terminal")
    attach_parser.add_argument("task")
    attach_parser.add_argument("role", nargs="?", choices=["worker", "reviewer"])

    run = sub.add_parser("run", help="start a role in this terminal")
    run.add_argument("role", choices=["lead", "worker", "reviewer"])
    run.add_argument("ref", help="the lead, or the task")

    agent = sub.add_parser("agent", help="the roles for the agent").add_subparsers(dest="action", required=True)
    agent.add_parser("install")
    agent.add_parser("uninstall")

    sub.add_parser("version")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    store = Store()
    try:
        if args.command == "status":
            data = store.status()
            if args.json:
                print_json(data)
            else:
                for lead in data["leads"]:
                    print(f"{lead['id']}\t{lead['name']}")
                for task in data["tasks"]:
                    print(line_of(task))
        elif args.command == "lead":
            if args.action == "new":
                print(store.new_lead(args.name, args.dir)["id"])
            elif args.action == "list":
                leads = store.leads()
                if args.json:
                    print_json(leads)
                else:
                    for lead in leads:
                        print(f"{lead['id']}\t{lead['name']}\t{lead.get('dir') or ''}")
            elif args.action == "remove":
                removed = store.remove_lead(args.lead, args.tasks)
                print(f"lead {removed['lead']} is removed")
                for task in removed["kept"]:
                    print(f"{task}\tkept without a lead")
                for task in removed["deleted"]:
                    print(f"{task}\tdeleted")
            else:
                print_json(store.lead(args.lead))
        elif args.command == "task":
            if args.action == "new":
                print(store.new_task(args.title, args.lead, args.repo, args.base)["id"])
            elif args.action == "list":
                tasks = store.tasks()
                if args.json:
                    print_json(tasks)
                else:
                    for task in tasks:
                        print(line_of(task))
            elif args.action == "show":
                print_json(store.task(args.task))
            elif args.action == "path":
                store.task(args.task)
                print(store.task_dir(args.task) / "spec.md")
            elif args.action == "worktree":
                print(make_worktree(store, args.task, args.base)["worktree"])
            elif args.action == "phase":
                print(line_of(move(store, args.task, args.phase, args.note)))
            else:
                print(line_of(store.ask_owner(args.task, args.note)))
        elif args.command == "settings":
            if args.action == "done-days":
                store.set_done_days(parse_days(args.days))
            print(f"done-days\t{days_text(store.settings()['done_days'])}")
        elif args.command == "note":
            if args.action == "new":
                print(store.new_note(args.title, args.body, args.color)["id"])
            elif args.action == "list":
                notes = store.notes(args.lead)
                if args.json:
                    print_json(notes)
                else:
                    for note in notes:
                        print(line_of_note(note))
            elif args.action == "show":
                print_json(store.note(args.note))
            elif args.action == "remove":
                store.remove_note(args.note)
                print(f"note {args.note} is removed")
            elif args.action == "send":
                print(line_of_note(store.send_note(args.note, args.lead, args.extra)))
            elif args.action == "inbox":
                print_inbox(store.deliver_notes(args.lead), args.lead)
            elif args.action == "wait":
                try:
                    notes = wait_for_notes(store, args.lead)
                except KeyboardInterrupt:
                    return 130
                print_inbox(notes, args.lead)
            else:
                print(line_of_note(store.resolve_note(args.note, args.result)))
        elif args.command == "run":
            run_role(store, args.role, args.ref)
        elif args.command == "attach":
            attach(store, args.task, args.role)
        elif args.command == "agent":
            name = agents.agent_name()
            adapter = agents.adapter(name)
            target = agent_target(store, name)
            if args.action == "install":
                adapter.install_files(target, version())
                agents.run_commands(adapter.install_commands(target))
                print(f"The roles are installed for {name}.")
            else:
                agents.run_commands(adapter.uninstall_commands(), tolerate=("not found", "not installed"))
                print(f"The roles are removed from {name}.")
        else:
            print(version())
    except HarnessError as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1
    return 0
