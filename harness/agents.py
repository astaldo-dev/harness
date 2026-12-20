"""Agents the roles run in, and how the harness starts them.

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
