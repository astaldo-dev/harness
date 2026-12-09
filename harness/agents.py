"""Agents the roles run in, and how the harness starts them.

A role (`roles/<role>.md`) is plain Markdown with a short front matter, the
same for every agent. An adapter turns the roles into what its agent reads
and says how to start a role:

- `install(roles, target)` writes the roles where the agent finds them.
- `command(role, prompt)` is the command line that starts the role.

The harness itself never asks an agent anything; it starts it in a terminal
of Panesmith, where the owner sees and talks to it.
"""

from __future__ import annotations

import json
import os
import hashlib
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from .store import ROLES, HarnessError

HERE = Path(__file__).resolve().parent.parent
ROLES_DIR = HERE / "roles"
HARNESS = HERE / "bin" / "harness"

# The name of the plugin and of its marketplace for Claude Code.
CLAUDE_MARKETPLACE = "panesmith-harness"
CLAUDE_PLUGIN = "harness"


def read_role(role: str) -> tuple[dict, str]:
    """The front matter (`key: value` lines between `---`) and the body of role `role`."""
    if role not in ROLES:
        raise HarnessError(f"a role is one of {', '.join(ROLES)}")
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


class Claude:
    """Claude Code: the roles become the agents of a plugin in a local marketplace."""

    name = "claude"
    program = "claude"

    def plugin_dir(self, target: Path) -> Path:
        return target / "plugins" / CLAUDE_PLUGIN

    def stop_hook(self, harness: Path) -> str:
        """The command of the plugin's Stop hook: outside a lead (no `HARNESS_LEAD`, or a worker or reviewer with
        `HARNESS_TASK`) it ends at once; in a lead `harness note check-stop` says whether the lead may stop. It never
        fails: the plugin is the user's, so the hook runs in every session of Claude Code."""
        return (
            '[ -n "${HARNESS_LEAD:-}" ] && [ -z "${HARNESS_TASK:-}" ] && [ -x %s ] && %s note check-stop 2>/dev/null;'
            " exit 0" % (shlex.quote(str(harness)), shlex.quote(str(harness)))
        )

    def plugin_files(self, version: str, harness: Path) -> dict[str, str]:
        """The files of the marketplace with the plugin, by their path under the target. The plugin's version is
        `version` and a fingerprint of everything else in it, so a changed role is a new version Claude Code takes."""
        plugin = f"plugins/{CLAUDE_PLUGIN}"
        files = {
            ".claude-plugin/marketplace.json": json.dumps(
                {
                    "name": CLAUDE_MARKETPLACE,
                    "owner": {"name": "Panesmith harness"},
                    "description": "The roles of the Panesmith harness.",
                    "plugins": [{"name": CLAUDE_PLUGIN, "source": f"./{plugin}"}],
                },
                indent=2,
            )
            + "\n",
            f"{plugin}/hooks/hooks.json": json.dumps(
                {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": self.stop_hook(harness), "timeout": 10}]}]}},
                indent=2,
            )
            + "\n",
        }
        for role in ROLES:
            meta, body = read_role(role)
            lines = ["---", f"name: {role}", f"description: {meta.get('description', role)}"]
            # A role that only reads gets no tools that write.
            if meta.get("writes") == "no":
                lines.append("disallowedTools: Edit, Write, NotebookEdit")
            lines.append("---")
            files[f"{plugin}/agents/{role}.md"] = "\n".join(lines) + "\n\n" + body
        files[f"{plugin}/.claude-plugin/plugin.json"] = json.dumps(
            {
                "name": CLAUDE_PLUGIN,
                "version": f"{version}+{fingerprint(files)}",
                "description": "Lead, worker and reviewer of the Panesmith harness.",
            },
            indent=2,
        ) + "\n"
        return files

    def install_files(self, target: Path, version: str, harness: Path = HARNESS) -> list[Path]:
        """Writes the marketplace with the plugin of the roles under `target`; the files written."""
        plugin = self.plugin_dir(target)
        if plugin.exists():
            shutil.rmtree(plugin)
        written = []
        for name, text in self.plugin_files(version, harness).items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
        return written

    def install_commands(self, target: Path) -> list[list[str]]:
        """What registers the marketplace and installs the plugin for the user's Claude Code, and then takes the
        plugin as it is now: an install of a plugin that is there changes nothing, an update takes its new version
        (Claude Code keeps a copy of each version it installed)."""
        plugin = f"{CLAUDE_PLUGIN}@{CLAUDE_MARKETPLACE}"
        return [
            [self.program, "plugin", "marketplace", "add", str(target)],
            [self.program, "plugin", "marketplace", "update", CLAUDE_MARKETPLACE],
            [self.program, "plugin", "install", plugin, "--scope", "user"],
            [self.program, "plugin", "update", plugin, "--scope", "user"],
        ]

    def uninstall_commands(self) -> list[list[str]]:
        return [
            [self.program, "plugin", "uninstall", f"{CLAUDE_PLUGIN}@{CLAUDE_MARKETPLACE}"],
            [self.program, "plugin", "marketplace", "remove", CLAUDE_MARKETPLACE],
        ]

    # `claude --bg` says `backgrounded · <short id> · <name>`.
    BACKGROUNDED = re.compile(r"backgrounded\W+([0-9a-f]{8})\b")

    def background(self, role: str, prompt: str, name: str) -> list[str]:
        """Starts role `role` as a background session named `name` that works on its own: the owner attaches to it
        (`attach`) when they want to see or talk to it."""
        return [self.program, "--bg", "--name", name, "--agent", f"{CLAUDE_PLUGIN}:{role}",
                "--permission-mode", "auto", prompt]

    def started(self, output: str) -> str | None:
        """The short id of the background session `background` started, from what it printed."""
        found = self.BACKGROUNDED.search(output)
        return found.group(1) if found else None

    def attach(self, session: str) -> list[str]:
        """Shows background session `session` in this terminal."""
        return [self.program, "attach", session]

    def command(self, role: str, prompt: str | None) -> list[str]:
        """Starts role `role` as the main session, with `prompt` as the first message."""
        line = [self.program, "--agent", f"{CLAUDE_PLUGIN}:{role}"]
        if prompt:
            line.append(prompt)
        return line


ADAPTERS = {"claude": Claude()}


def adapter(name: str):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise HarnessError(f"no agent {name!r}; the harness knows {', '.join(ADAPTERS)}") from None


def agent_name() -> str:
    """The agent the roles run in: `$HARNESS_AGENT`, else `claude`."""
    return os.environ.get("HARNESS_AGENT") or "claude"


def run_commands(commands: list[list[str]], tolerate: tuple[str, ...] = ("already",)) -> None:
    """Runs each command, stopping at the first that fails, with what it said. A failure that
    says one of `tolerate` (e.g. the marketplace is already added) counts as done."""
    for line in commands:
        if shutil.which(line[0]) is None:
            raise HarnessError(f"{line[0]} is not installed (not on PATH)")
        done = subprocess.run(line, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip()
            if any(word in said.lower() for word in tolerate):
                continue
            raise HarnessError(f"{' '.join(line)} failed: {said or f'exit code {done.returncode}'}")
