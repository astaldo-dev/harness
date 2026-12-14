"""Workers and reviewers in the background: when a task moves to `working`, its worker starts; when it moves to
`delivery`, its reviewer starts. They work on their own; the owner attaches to one when they want to see it
(`harness attach <task>`). `HARNESS_NO_AUTOSTART` turns this off (tests, or an owner who starts roles themselves with
`harness run`).

Claude Code keeps background sessions itself: `start` runs `claude --bg` and notes the session it names.

Codex CLI keeps none, and a command a role of Codex runs is in its sandbox, where no agent can start. So:

- `start` from inside such a role only asks for the start (`Store.ask_start`); whoever of the harness runs outside
  starts it (`serve`): the harness that runs the role (below), and the Control panel.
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


def roots_of(store: Store, folder: str | None) -> list[Path]:
    """The folders a role that works in `folder` writes besides it: the state of the harness, and git's own folder
    of its repository (a commit writes there; for a worktree it is in the repository the worktree is of)."""
    roots = [store.root]
    if folder:
        try:
            done = subprocess.run(["git", "-C", folder, "rev-parse", "--git-common-dir"], capture_output=True,
                                  text=True, check=False, timeout=10)
        except (OSError, subprocess.SubprocessError):
            done = None
        if done is not None and done.returncode == 0 and done.stdout.strip():
            common = (Path(folder) / done.stdout.strip()).resolve()
            if common not in roots:
                roots.append(common)
    return roots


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
    line = agent.exec(role, text, roots_of(store, folder))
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
