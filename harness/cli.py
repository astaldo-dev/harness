"""`harness`: the leads and tasks of the harness, and its roles in a terminal.

    harness status [--json]
    harness lead new <name> [--dir <folder>] [--agent claude|codex] | list [--json] | show <lead>
                                  (the agent the lead and its tasks run in; without one `$HARNESS_AGENT`, else claude)
    harness lead remove <lead> [--tasks keep|delete]
                                  (its tasks stay without a lead, or their folders in the state go too;
                                  worktrees and branches stay)
    harness task new <title> [--lead <lead>] [--repo <folder>] [--base <branch>]
                                  (the folder the task works in: a git repository, where it gets a worktree and
                                  a branch of its own, or any other folder, which it works in as it is)
    harness task list [--json] | show <task> | path <task>
    harness task worktree <task> [--base <branch>]
                                  (the folder the task works in, made when it is a worktree)
    harness task diff <task>      (what the task changed: on its branch, or in a folder that is no repository
                                  since the task started)
    harness task phase <task> <spec|working|delivery|done> [--note <text>]
                                  (working starts its worker, delivery its reviewer, in the background;
                                  review is the old name of delivery; done only by the owner or the lead)
    harness task phase <task> working --note <what to fix> --verdict converges|circles --why <why>
                                  (the reviewer sends it back: whether the work comes closer to the spec, and why;
                                  with circles, or after the worker's fifth iteration in a series, the worker does
                                  not start and the task waits for its lead in delivery)
    harness task approve <task> [--note <what was checked>]
                                  (the reviewer found it right: in delivery, it waits for the owner)
    harness task reopen <task> --note <what to do> [--base <branch>]
                                  (a done task goes back to working as a new iteration; its worker starts)
    harness task ask <task> <what the owner is to decide>
    harness settings                       (the settings of the harness)
    harness settings done-days <n|all>     (how many days, 1 to 3650, a done task still shows in the Control panel
                                            and the cockpits; all: every one)
    harness note new <title> [--body <text>] [--color <color>]
    harness note list [--lead <lead>] [--json] | show <note> | remove <note>
    harness note send <note> --lead <lead> [--extra <text>]   (it waits for the lead)
    harness note inbox <lead>     (the notes that wait for the lead, from now delivered)
    harness note wait <lead>      (waits until a note comes for the lead, then as inbox; the lead's Stop hook
                                   sees that it waits)
    harness note done <note> [--result <text>]
    harness attach <task> [worker|reviewer]   (a background session in this terminal)
    harness run lead <lead> [--new] | run worker <task> | run reviewer <task>
                                  (a lead goes on in the session it had while its agent keeps it;
                                  --new starts a new session instead)
    harness version

A task in `delivery` ends with the owner: the reviewer approves it, then the
owner closes it (`phase done`) or asks for another iteration
(`phase working --note`), which the worker does in the same worktree and on
the same branch. A worker or a reviewer (`HARNESS_TASK` is set) can neither
close a task nor reopen one. The lead or the owner starts a new series of
iterations each time they send a task to `working` from another phase or
reopen it; `task show` has every round the reviewer sent back (`rounds`).

`run` starts the role's agent in the current terminal, in the folder of its
lead or task: the lead runs so in its terminal of Panesmith. Workers and
reviewers start in the background when their task moves on. `attach` shows
one of them: a session of Claude Code as it works; of Codex CLI what it does
while it works, and the session itself, to talk to, once its turn ended.

Notes are what the owner sticks on the board of the Notes window for a lead:
the lead runs `harness note wait` in the background, so a note sent to it
wakes it up; one that is not running gets it when it starts.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import agents, background, sessions
from .store import MAX_DONE_DAYS, NOTE_COLORS, PHASES, VERDICTS, HarnessError, Store, stopped
from .tasks import (change_of, git, make_worktree, move, note_from, prompt_for, refuse_busy,  # noqa: F401
                    refuse_in_task, reopen, serve_starts)

HERE = Path(__file__).resolve().parent.parent
WAIT_S = 2.0  # how often `harness note wait` looks for a note
WAKE_S = 30.0  # how long telling an idle lead of its notes may take, and how long after a failure it is tried again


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
    """Looks every `WAIT_S` seconds until a note waits for `lead`, and delivers it. While it waits, the lead's Stop
    hook sees that it does (`Store.someone_waits`)."""
    with store.waiting_for_notes(lead):
        while True:
            notes = store.deliver_notes(lead)
            if notes:
                return notes
            time.sleep(WAIT_S)


def notes_wait(count: int, lead: str) -> str:
    """What a lead is told of the notes that wait for it, without the full stop."""
    return (f"{count} note{'s' if count > 1 else ''} from the owner wait{'' if count > 1 else 's'} for you: run "
            f"`harness note inbox {lead}`")


def stop_check(store: Store, env, hook_input: str) -> dict | None:
    """What the Stop hook of the plugin says when an agent ends its turn: `None` lets it stop; else a block, with
    why, naming the lead (a command with `$HARNESS_LEAD` in it may need the owner's approval). Only a lead
    (`HARNESS_LEAD` without `HARNESS_TASK`) is held, and never twice in a row
    (`stop_hook_active`): when notes wait for it, or, in an agent whose lead waits for its notes in the background
    (`waits_for_notes`), when no `harness note wait` runs for it."""
    lead = env.get("HARNESS_LEAD")
    if not lead or env.get("HARNESS_TASK"):
        return None
    try:
        data = json.loads(hook_input) if hook_input.strip() else {}
    except ValueError:
        data = {}
    if isinstance(data, dict) and data.get("stop_hook_active"):
        return None
    waits = agents.of_lead(store.lead(lead)).waits_for_notes
    waiting = store.waiting_notes(lead)
    if waiting:
        reason = notes_wait(len(waiting), lead)
        reason += (f", then keep `harness note wait {lead}` running in the background (Bash with run_in_background)."
                   if waits else ".")
    elif waits and not store.someone_waits(lead):
        reason = (f"No `harness note wait {lead}` runs for you, so a note of the owner would not reach you: start it "
                  f"in the background (Bash with run_in_background) before you stop.")
    else:
        return None
    return {"decision": "block", "reason": reason}


def check_stop(store: Store) -> None:
    """`harness note check-stop`, run by the Stop hook: prints the block, if any. It never fails, whatever is
    wrong (no lead, a broken state): a hook that fails must not hold the agent."""
    try:
        hook_input = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
        said = stop_check(store, os.environ, hook_input)
    except Exception:  # noqa: BLE001 - the hook stays silent whatever goes wrong
        return
    if said:
        print(json.dumps(said))


def hook(store: Store, event: str, env, hook_input: str) -> dict | None:
    """`harness hook <event>`, run by the hooks of the plugin in an agent the harness stays the parent of: notes, on
    the session of the role this is (`HARNESS_ROLE` on `HARNESS_TASK`, else on `HARNESS_LEAD`), which session of the
    agent it is (`session-start`) and whether it works (`prompt`: it does; `stop`: its turn ended). What `stop` says
    to the agent (`stop_check`), else `None`."""
    role = env.get(agents.ROLE_ENV)
    kind, ref = ("task", env.get("HARNESS_TASK")) if env.get("HARNESS_TASK") else ("lead", env.get("HARNESS_LEAD"))
    try:
        data = json.loads(hook_input) if hook_input.strip() else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    said = stop_check(store, env, hook_input) if event == "stop" else None
    if role and ref:
        if event == "session-start":
            change = {key: data[name] for key, name in (("session", "session_id"), ("transcript", "transcript_path"))
                      if isinstance(data.get(name), str) and data[name]}
            change["turn"] = "idle"
        else:
            # A turn that is held goes on.
            change = {"turn": "working" if event == "prompt" or said else "idle"}
        store.update_session(kind, ref, role, change)
    return said


def run_hook(store: Store, event: str) -> None:
    """Runs `hook` for the hook that called it. It never fails, whatever is wrong: a hook that fails must not hold
    the agent."""
    try:
        hook_input = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
        said = hook(store, event, os.environ, hook_input)
    except Exception:  # noqa: BLE001 - the hook stays silent whatever goes wrong
        return
    if said:
        print(json.dumps(said))


def shown(event: dict) -> str | None:
    """A line for the owner of an event of a role in the background: what it said and what it ran."""
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    kind = item.get("type")
    if event.get("type") == "item.completed" and kind == "agent_message" and isinstance(item.get("text"), str):
        return item["text"]
    if event.get("type") == "item.started" and kind == "command_execution" and isinstance(item.get("command"), str):
        return f"$ {item['command']}"
    if event.get("type") == "item.completed" and kind == "command_execution" and item.get("exit_code") not in (None, 0):
        return f"  exit code {item['exit_code']}"
    if event.get("type") == "item.completed" and kind and kind not in ("agent_message", "command_execution", "reasoning"):
        return f"[{kind.replace('_', ' ')}]"
    return background.said_of(event)


def follow(session: dict, out=None, wait=0.5) -> None:
    """Prints what a role in the background does, from its events, until it ends."""
    out = out or sys.stdout
    try:
        handle = open(session.get("log") or os.devnull, encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        rest = ""
        while True:
            chunk = handle.read()
            if chunk:
                *lines, rest = (rest + chunk).split("\n")
                for line in lines:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        event = None
                    text = shown(event) if isinstance(event, dict) else (line.strip() or None)
                    if text:
                        print(text, file=out, flush=True)
            elif not sessions.held(session.get("mark")):
                return
            else:
                time.sleep(wait)


def attach(store: Store, task_id: str, role: str | None) -> None:
    """Shows the background session of the task's `role` (else of the role of its phase) in this terminal. One the
    harness runs itself (Codex CLI) cannot be joined while it works: what it does is shown until it ends, and once
    it ended it opens, to talk to."""
    task = store.task(task_id)
    role = role or ("reviewer" if task.get("phase") == "delivery" else "worker")
    session = (task.get("sessions") or {}).get(role) or {}
    if not session.get("session"):
        raise HarnessError(f"task {task_id} has no {role} in the background")
    agent = agents.adapter(session.get("agent") or agents.of_task(store, task).name)
    if agent.supervised and sessions.held(session.get("mark")):
        print(f"The {role} of {task_id} works in the background; this is what it does (Ctrl+C leaves it working).")
        try:
            follow(session)
        except KeyboardInterrupt:
            return
        print(f"The {role} ended its turn: harness attach {task_id} {role} opens its session.")
        return
    folder = task.get("worktree") or task.get("repo")
    if agent.supervised and folder and Path(folder).is_dir():
        os.chdir(folder)
    line = agent.attach(session["session"])
    try:
        os.execvp(line[0], line)
    except OSError as error:
        raise HarnessError(f"{line[0]} cannot start: {error}") from error


class Waker:
    """Tells a lead that sits idle of the notes that wait for it, in an agent that takes a message from outside
    (`Agent.wake`): the Stop hook tells only a lead that ends a turn. It tells once of the notes that wait and again
    when another comes; a telling that failed is tried again after `WAKE_S`."""

    def __init__(self, store: Store, agent, lead: str, clock=time.monotonic):
        self.store, self.agent, self.lead, self.clock = store, agent, lead, clock
        self.told = set()  # the notes that wait and the lead was told of
        self.after = 0.0  # when it may be told again after a telling that failed

    def look(self) -> bool:
        """Tells the lead when it is to be told; whether it was."""
        waiting = {note["id"] for note in self.store.waiting_notes(self.lead)}
        self.told &= waiting
        session = self.store.lead(self.lead).get("session")
        session = session if isinstance(session, dict) else {}
        if waiting <= self.told or session.get("turn") != "idle" or not session.get("session") or self.clock() < self.after:
            return False
        line = self.agent.wake(session["session"], notes_wait(len(waiting), self.lead) + ".")
        if not line:
            return False
        try:
            done = subprocess.run(line, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=WAKE_S, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            done = False
        if not done:
            self.after = self.clock() + WAKE_S
            return False
        self.told |= waiting
        return True


def supervise(store: Store, agent, role: str, ref: str, line: list[str], env: dict, known: dict | None = None) -> int:
    """Runs `line`, a role of an agent that runs in a sandbox, in this terminal and stays with it: holds the mark
    that the session runs, starts what the role asks for and may not start itself (`serve_starts`), and tells a lead
    that sits idle of the notes that wait for it (`Waker`). `known` is what is known of its session from the start
    (the session a lead goes on in). The exit code of the agent."""
    kind = "lead" if role == "lead" else "task"
    with store.running(ref, role) as mark:
        store.set_session(kind, ref, role, {"role": role, "agent": agent.name, "pid": os.getpid(), "mark": str(mark),
                                            **(known or {})})
        # Ctrl+C is the agent's: the terminal sends it to both.
        signal.signal(signal.SIGINT, lambda *_: None)
        try:
            child = subprocess.Popen(line, env=background.role_env(agent, role, env))
        except OSError as error:
            raise HarnessError(f"{line[0]} cannot start: {error}") from error
        ended = threading.Event()
        steps = [lambda: serve_starts(store)] + ([Waker(store, agent, ref).look] if role == "lead" else [])

        def look():
            while not ended.wait(background.SERVE_S):
                for step in steps:
                    try:
                        step()
                    except Exception:  # noqa: BLE001 - the role goes on whatever a start or a note does
                        pass

        looking = threading.Thread(target=look, daemon=True)
        looking.start()
        code = child.wait()
        ended.set()
        looking.join()
        try:
            serve_starts(store)
        except HarnessError:
            pass
    return code if code >= 0 else 128 - code


def run_role(store: Store, role: str, ref: str, new: bool = False) -> int:
    """Starts `role` on `ref` in this terminal. A worker on a task in `spec` gets the task's worktree (when the task
    has a repository; a folder that is none is worked in as it is, one task at a time) and moves it to `working`. In Claude Code the process becomes the agent's, so its pid is the
    session's; a role of Codex CLI the harness stays the parent of (`supervise`). A lead goes on in the session it
    had while its agent keeps it (`agents.session_to_resume`), with the role as it is now, unless `new`; else it
    starts a new one. The exit code."""
    if role == "worker":
        task = store.task(ref)
        if task.get("phase") == "spec":
            refuse_busy(store, task)
        if task.get("repo") and not task.get("worktree"):
            make_worktree(store, ref, None)
        if task.get("phase") == "spec":
            store.set_phase(ref, "working")
    agent = agents.of_lead(store.lead(ref)) if role == "lead" else agents.of_task(store, store.task(ref))
    recorded = store.lead(ref).get("session") if role == "lead" else None
    resumed = agents.session_to_resume(store.lead(ref)) if role == "lead" and not new else None
    text, folder, env = prompt_for(store, role, ref, resumed=bool(resumed))
    os.chdir(folder)
    roots = background.roots_of(store)
    if resumed:
        named = resumed
        line = agent.resume(role, resumed, text, roots)
    else:
        named = agent.new_session() if role == "lead" else None
        line = agent.command(role, text, roots, session=named)
    known = {"session": named} if named else {}
    if resumed and isinstance(recorded, dict) and isinstance(recorded.get("transcript"), str):
        known["transcript"] = recorded["transcript"]
    if agent.supervised:
        return supervise(store, agent, role, ref, line, env, known)
    session = {"role": role, "agent": agent.name, "pid": os.getpid(), **known}
    if role == "lead":
        store.set_session("lead", ref, role, session)
    else:
        store.set_session("task", ref, role, session)
    os.environ.update(env)
    try:
        os.execvp(line[0], line)
    except OSError as error:
        raise HarnessError(f"{line[0]} cannot start: {error}") from error
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="harness", description="The leads and tasks of the Panesmith harness.")
    # `hook` and `background-run` are the harness's own: the usage does not name them.
    sub = top.add_subparsers(dest="command", required=True,
                             metavar="{status,lead,task,settings,note,attach,run,version}")

    status = sub.add_parser("status", help="leads and tasks")
    status.add_argument("--json", action="store_true")

    lead = sub.add_parser("lead", help="leads").add_subparsers(dest="action", required=True)
    new = lead.add_parser("new")
    new.add_argument("name")
    new.add_argument("--dir")
    new.add_argument("--agent", choices=sorted(agents.ADAPTERS))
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
    task.add_parser("diff").add_argument("task")
    phase = task.add_parser("phase")
    phase.add_argument("task")
    phase.add_argument("phase", choices=[*PHASES, "review"])
    phase.add_argument("--note", help="what to fix or to do, or the answer to a question")
    phase.add_argument("--verdict", choices=VERDICTS, help="of a reviewer that sends the task back: whether the work "
                       "comes closer to the spec; with circles its lead takes over")
    phase.add_argument("--why", help="of a reviewer: why it converges or goes in circles, in a sentence")
    approve = task.add_parser("approve")
    approve.add_argument("task")
    approve.add_argument("--note")
    reopen_parser = task.add_parser("reopen")
    reopen_parser.add_argument("task")
    reopen_parser.add_argument("--note", required=True)
    reopen_parser.add_argument("--base")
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
    note.add_parser("check-stop")
    done = note.add_parser("done")
    done.add_argument("note")
    done.add_argument("--result")

    attach_parser = sub.add_parser("attach", help="show a task's background session in this terminal")
    attach_parser.add_argument("task")
    attach_parser.add_argument("role", nargs="?", choices=["worker", "reviewer"])

    run = sub.add_parser("run", help="start a role in this terminal")
    run.add_argument("role", choices=["lead", "worker", "reviewer"])
    run.add_argument("ref", help="the lead, or the task")
    run.add_argument("--new", action="store_true", help="a lead starts a new session instead of going on in its last")

    sub.add_parser("hook").add_argument("event", choices=sorted(agents.Codex.HOOKS.values()))
    runner = sub.add_parser("background-run")
    runner.add_argument("role", choices=["worker", "reviewer"])
    runner.add_argument("task")
    runner.add_argument("token")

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
                print(store.new_lead(args.name, args.dir, args.agent)["id"])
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
                made = make_worktree(store, args.task, args.base)
                print(made.get("worktree") or made["repo"])
            elif args.action == "diff":
                sys.stdout.write(change_of(store, args.task))
            elif args.action == "phase":
                if args.phase == "done":
                    refuse_in_task("mark a task done", f"the owner closes it; a reviewer approves it with harness task "
                                   f"approve {args.task}")
                moved = move(store, args.task, args.phase, args.note, note_from(), verdict=args.verdict, why=args.why)
                print(line_of(moved))
                if stopped(moved):
                    print("Its worker does not start: the task waits for its lead. Nothing more is to be done here.")
            elif args.action == "approve":
                print(line_of(store.approve(args.task, args.note)))
            elif args.action == "reopen":
                print(line_of(reopen(store, args.task, args.note, args.base)))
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
            elif args.action == "check-stop":
                check_stop(store)
            elif args.action == "wait":
                try:
                    notes = wait_for_notes(store, args.lead)
                except KeyboardInterrupt:
                    return 130
                print_inbox(notes, args.lead)
            else:
                print(line_of_note(store.resolve_note(args.note, args.result)))
        elif args.command == "run":
            return run_role(store, args.role, args.ref, args.new)
        elif args.command == "attach":
            attach(store, args.task, args.role)
        elif args.command == "hook":
            run_hook(store, args.event)
        elif args.command == "background-run":
            return background.run(store, args.role, args.task, args.token, prompt_for, lambda: serve_starts(store))
        else:
            print(version())
    except HarnessError as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1
    return 0
