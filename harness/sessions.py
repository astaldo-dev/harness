"""The agent sessions of the harness, as the cockpit shows them: read only, from what the agent writes.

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
