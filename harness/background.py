"""Workers and reviewers in the background: when a task moves to `working`, its worker starts; when it moves to
`delivery`, its reviewer starts. They work on their own, in the agent's background sessions; the owner attaches to one
when they want to see it (`harness attach <task>`). `HARNESS_NO_AUTOSTART` turns this off (tests, or an owner who
starts roles themselves with `harness run`)."""

from __future__ import annotations

import os
import subprocess

from . import agents
from .store import HarnessError, Store

# What the agent's own sessions put in the environment; a session started from another must not inherit them.
SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID")
SESSION_ENV_PREFIX = "CLAUDE_CODE_"
START_TIMEOUT_S = 60


def enabled() -> bool:
    return not os.environ.get("HARNESS_NO_AUTOSTART")


def clean_env(extra: dict) -> dict:
    env = {key: value for key, value in os.environ.items()
           if key not in SESSION_ENV and not key.startswith(SESSION_ENV_PREFIX)}
    env.update(extra)
    return env


def start(store: Store, role: str, task_id: str, prompt_for) -> str:
    """Starts `role` on task `task_id` in the background; the short id of its session. What fails goes to the owner as a
    question on the task (`needs_owner`), so a task never waits silently."""
    agent = agents.adapter(agents.agent_name())
    try:
        text, folder, env = prompt_for(store, role, task_id)
        task = store.task(task_id)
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
