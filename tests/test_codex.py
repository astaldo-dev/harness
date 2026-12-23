"""Codex CLI as the agent of a lead and its tasks: the plugin, how a role starts, the harness that stays with it."""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import ROOT, TempCase

from harness import agents, background, cli
from harness import sessions as sessions_lib
from harness.store import HarnessError, Store
from panel import main as panel_main

# A stand-in for Codex CLI. `exec` names a session and says something; as a worker it hands its task over when
# FAKE_CODEX_HANDS_OVER is set, as a reviewer it approves it. FAKE_CODEX_REFUSES: it names no session and fails.
# `queue` notes what it was given and ends with FAKE_CODEX_QUEUE_EXIT. In a terminal it stays for FAKE_CODEX_STAYS
# seconds.
FAKE_CODEX = """#!/bin/sh
if [ "$1" = queue ]; then echo "$*" >> "$FAKE_CODEX_LOG"; exit "${FAKE_CODEX_QUEUE_EXIT:-0}"; fi
echo "${HARNESS_ROLE:-} ${HARNESS_TASK:-} ${HARNESS_LEAD:-} ${HARNESS_INSIDE:-} $1" >> "$FAKE_CODEX_LOG"
[ "$1" = exec ] || { sleep "${FAKE_CODEX_STAYS:-0}"; exit 3; }
if [ -n "${FAKE_CODEX_REFUSES:-}" ]; then echo "not logged in" >&2; exit 1; fi
echo '{"type":"thread.started","thread_id":"0199a213-'"$HARNESS_ROLE"'"}'
echo '{"type":"item.started","item":{"type":"command_execution","command":"make test"}}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"The tests pass."}}'
case "$HARNESS_ROLE" in
  worker) echo "retry twice" > retry.txt
          [ -z "${FAKE_CODEX_HANDS_OVER:-}" ] || harness task phase "$HARNESS_TASK" delivery >/dev/null || exit 9 ;;
  reviewer) harness task approve "$HARNESS_TASK" --note "it meets the spec" >/dev/null || exit 9 ;;
esac
echo '{"type":"turn.completed"}'
exit "${FAKE_CODEX_EXIT:-0}"
"""


def repository() -> str:
    folder = tempfile.mkdtemp()
    subprocess.run(["git", "-C", folder, "init", "-q", "-b", "main"], check=True)
    # The harness commits the work of a worker of Codex, as the owner of the repository.
    for key, value in (("user.email", "t@x.test"), ("user.name", "t")):
        subprocess.run(["git", "-C", folder, "config", key, value], check=True)
    subprocess.run(["git", "-C", folder, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return folder


class AdapterTest(unittest.TestCase):
    def test_the_plugin_is_a_marketplace_of_codex_with_the_hooks_of_the_harness(self):
        files = agents.Codex().plugin_files("1.2.3")
        market = json.loads(files[".agents/plugins/marketplace.json"])
        self.assertEqual(market["name"], "panesmith-harness")
        self.assertEqual(market["plugins"], [{"name": "harness", "source": {"source": "local", "path": "./plugins/harness"}}])
        plugin = json.loads(files["plugins/harness/.codex-plugin/plugin.json"])
        self.assertEqual(plugin["name"], "harness")
        self.assertRegex(plugin["version"], r"^1\.2\.3\+[0-9a-f]{12}$")
        hooks = json.loads(files["plugins/harness/hooks/hooks.json"])["hooks"]
        self.assertEqual(sorted(hooks), ["SessionStart", "Stop", "UserPromptSubmit"])
        for groups in hooks.values():
            [[hook]] = [group["hooks"] for group in groups]
            self.assertEqual((hook["type"], hook["timeout"]), ("command", 10))
        # The same names as in Claude Code: Panesmith adds it with them.
        claude = json.loads(agents.Claude().plugin_files("1.2.3")[".claude-plugin/marketplace.json"])
        self.assertEqual((claude["name"], claude["plugins"][0]["name"]), (market["name"], market["plugins"][0]["name"]))

    def test_a_role_starts_with_its_text_as_developer_instructions_and_the_folders_it_writes(self):
        codex = agents.Codex()
        line = codex.command("lead", "You lead Billing.", ["/state"])
        self.assertEqual(line[:6], ["codex", "--sandbox", "workspace-write", "--add-dir", "/state", "-c"])
        self.assertEqual(line[-1], "You lead Billing.")
        name, _, value = line[6].partition("=")
        self.assertEqual(name, "developer_instructions")
        _, body = agents.read_role("lead")
        self.assertEqual(json.loads(value), body)
        try:
            import tomllib
        except ImportError:  # Python before 3.11
            tomllib = None
        if tomllib is not None:
            self.assertEqual(tomllib.loads(line[6])["developer_instructions"], body)
        self.assertEqual(codex.command("lead", None)[-2], "-c")

    def test_a_role_in_the_background_writes_only_its_folders_and_asks_nobody(self):
        line = agents.Codex().exec("worker", "Work on task retry.", ["/state"])
        self.assertEqual(line[:6], ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write"])
        self.assertEqual(line[6:8], ["-c", 'approval_policy="never"'])
        self.assertEqual(line[8:10], ["--add-dir", "/state"])
        self.assertEqual(line[-1], "Work on task retry.")
        self.assertEqual(agents.Codex().started({"type": "thread.started", "thread_id": "0199"}), "0199")
        self.assertIsNone(agents.Codex().started({"type": "turn.started"}))
        self.assertEqual(agents.Codex().attach("0199"), ["codex", "resume", "0199"])

    def test_a_lead_and_its_tasks_run_in_the_agent_of_the_lead(self):
        store = Store(Path(tempfile.mkdtemp()))
        with mock.patch.dict(os.environ):
            os.environ.pop("HARNESS_AGENT", None)
            plain = store.new_lead("Billing")
            codex = store.new_lead("Search", agent="codex")
            self.assertEqual(agents.of_lead(plain).name, "claude")
            self.assertEqual(agents.of_lead(codex).name, "codex")
            task = store.new_task("Retry", codex["id"])
            self.assertEqual(agents.of_task(store, task).name, "codex")
            self.assertEqual(agents.of_task(store, store.new_task("Alone")).name, "claude")
            os.environ["HARNESS_AGENT"] = "codex"
            self.assertEqual(agents.of_lead(plain).name, "codex")
        with self.assertRaises(HarnessError):
            agents.of_lead({"agent": "gemini"})
        with self.assertRaises(HarnessError):
            store.new_lead("Odd", agent="No Such")


class HookTest(TempCase):
    """What the hooks of the plugin tell the harness, and what the Stop hook tells a lead."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.lead = self.store.new_lead("Billing", agent="codex")["id"]
        self.env = {"HARNESS_LEAD": self.lead, "HARNESS_ROLE": "lead"}
        with self.store.running(self.lead, "lead") as mark:
            self.store.set_session("lead", self.lead, "lead", {"role": "lead", "agent": "codex", "pid": 1, "mark": str(mark)})

    def session(self):
        return self.store.lead(self.lead)["session"]

    def test_the_hooks_note_the_session_and_whether_it_works(self):
        said = cli.hook(self.store, "session-start", self.env, json.dumps(
            {"session_id": "0199a213", "transcript_path": "/c/sessions/rollout-0199a213.jsonl", "source": "startup"}))
        self.assertIsNone(said)
        self.assertEqual((self.session()["session"], self.session()["transcript"], self.session()["turn"]),
                         ("0199a213", "/c/sessions/rollout-0199a213.jsonl", "idle"))
        cli.hook(self.store, "prompt", self.env, "{}")
        self.assertEqual(self.session()["turn"], "working")
        self.assertIsNone(cli.hook(self.store, "stop", self.env, "not json"))
        self.assertEqual(self.session()["turn"], "idle")
        # Outside a role nothing is noted, and nothing fails.
        self.assertIsNone(cli.hook(self.store, "prompt", {}, "{}"))
        self.assertEqual(self.session()["turn"], "idle")

    def test_a_lead_in_codex_is_held_only_for_notes_that_wait(self):
        # No `harness note wait` runs, and none is asked for: in Codex it would hold the turn.
        self.assertIsNone(cli.stop_check(self.store, self.env, "{}"))
        note = self.store.new_note("RAM usage")["id"]
        self.store.send_note(note, self.lead)
        said = cli.hook(self.store, "stop", self.env, "{}")
        self.assertEqual(said["decision"], "block")
        self.assertIn(f"harness note inbox {self.lead}", said["reason"])
        self.assertNotIn("note wait", said["reason"])
        self.assertEqual(self.session()["turn"], "working", "a turn that is held goes on")
        self.assertIsNone(cli.hook(self.store, "stop", self.env, '{"stop_hook_active": true}'))
        self.assertIn("Do not run `harness note wait`", cli.prompt_for(self.store, "lead", self.lead)[0])

    def test_the_commands_of_the_hooks_say_nothing_outside_a_role_and_never_fail(self):
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        launcher = bin_dir / "harness"
        launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'bin' / 'harness'} \"$@\"\n")
        launcher.chmod(0o755)
        base = {key: value for key, value in os.environ.items() if not key.startswith("HARNESS_")}
        path = f"{bin_dir}{os.pathsep}{base.get('PATH', '')}"
        codex = agents.Codex()

        def hook(event, **env):
            return subprocess.run(["sh", "-c", codex.hook(event)], input='{"session_id": "s1"}', capture_output=True,
                                  text=True, env={**base, "PATH": path, "HARNESS_STATE": str(self.store.root), **env})

        for env in ({}, {"HARNESS_ROLE": "lead", "HARNESS_LEAD": "no-such-lead"},
                    {**self.env, "HARNESS_STATE": "/dev/null/state"}, {**self.env, "PATH": "/usr/bin:/bin"}):
            self.assertEqual((hook("session-start", **env).returncode, hook("session-start", **env).stdout), (0, ""), env)
            done = hook("stop", **env)
            self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {}), env)
        self.assertEqual(hook("session-start", **self.env).stdout, "")
        self.assertEqual(self.session()["session"], "s1")
        self.store.send_note(self.store.new_note("RAM usage")["id"], self.lead)
        self.assertEqual(json.loads(hook("stop", **self.env).stdout)["decision"], "block")


class SessionsTest(TempCase):
    def test_a_session_the_harness_runs_shows_while_its_mark_is_held(self):
        store = Store(self.base / "state")
        sessions = sessions_lib.Sessions()
        with store.running("lead-1", "lead") as mark:
            recorded = {"role": "lead", "agent": "codex", "pid": 4242, "mark": str(mark)}
            self.assertTrue(sessions_lib.held(str(mark)))
            shown = sessions.session(recorded, {})
            self.assertEqual((shown["id"], shown["state"], shown["pid"], shown["agents"]), ("codex-4242", "idle", 4242, []))
            shown = sessions.session({**recorded, "session": "0199a213", "turn": "working"}, {})
            self.assertEqual((shown["id"], shown["state"], shown["waiting"]), ("0199a213", "working", None))
            background_one = sessions.session({**recorded, "session": "0199a213-worker", "background": True}, {})
            self.assertEqual((background_one["state"], background_one["pid"], background_one["short"], background_one["background"]),
                             ("working", None, "0199a213", True))
        self.assertFalse(sessions_lib.held(str(mark)))
        self.assertEqual(sessions.session(recorded, {})["state"], "ended")
        self.assertIsNone(sessions_lib.Sessions().session(recorded, {}), "one never seen running does not show")
        self.assertEqual(sessions.session({**recorded, "session": "0199a213", "background": True}, {})["state"], "ended")
        self.assertIsNone(sessions.session({**recorded, "background": True}, {}))
        sessions.forget(set())
        self.assertIsNone(sessions.session(recorded, {}))
        self.assertFalse(sessions_lib.held(None))
        self.assertFalse(sessions_lib.held(str(self.base / "none.lock")))

    def rollout(self, day, thread, session, parent=None, name=None, role=None, events=()):
        """A rollout as Codex CLI 0.177.4 writes it: its thread in the first line, then the events of its turns."""
        meta = {"account_scoped": True, "session_id": session, "id": thread, "cwd": "/work", "source": "exec",
                "thread_source": "user", "base_instructions": {"text": "x" * 9000}}
        if parent:
            meta.update({"parent_thread_id": parent, "thread_source": "subagent", "agent_nickname": "Pauli",
                         "agent_path": name, "source": {"subagent": {"thread_spawn": {
                             "parent_thread_id": parent, "depth": 1, "agent_path": name, "agent_role": role}}}})
        path = self.base / "codex" / "sessions" / day / f"rollout-{day.replace('/', '-')}T10-00-00-{thread}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
        self.turn(path, *events)
        return path

    @staticmethod
    def turn(path, *events):
        with open(path, "a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps({"type": "response_item", "payload": {"type": "message", "text": "task_started"}}) + "\n")
                handle.write(json.dumps({"type": "event_msg", "payload": {"type": event}}) + "\n")

    def test_the_subagents_of_a_session_are_the_threads_codex_keeps_of_it(self):
        lead, other = "01a274e3-b757-7020-9a66-627a820a391f", "01a274e0-0000-7020-9a66-627a820a391f"
        a, b, inner, late = (f"01a274e3-{part}-7020-9a66-627a820a391f" for part in ("c986", "d187", "e1e9", "f000"))
        self.rollout("2026/12/13", "01a27000-0000-7020-9a66-627a820a391f", lead, lead, "/root/before")
        root = self.rollout("2026/12/14", lead, lead, events=["task_started"])
        self.rollout("2026/12/14", a, lead, lead, "/root/count_a", "explorer", events=["task_started"])
        second = self.rollout("2026/12/14", b, lead, lead, "/root/count_b", events=["task_started", "task_complete", "task_started"])
        self.rollout("2026/12/14", inner, lead, b, "/root/count_b/inner", events=["task_started", "turn_aborted"])
        self.rollout("2026/12/14", other, other, events=["task_started"])
        self.rollout("2026/12/14", "01a274e0-1111-7020-9a66-627a820a391f", other, other, "/root/theirs", events=["task_started"])
        self.rollout("2026/12/15", late, lead, "01a27000-gone", "/root/late", events=["task_started"])
        store = Store(self.base / "state")
        sessions = sessions_lib.Sessions()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.base / "codex")}), store.running("lead-1", "lead") as mark:
            recorded = {"role": "lead", "agent": "codex", "pid": 4242, "mark": str(mark), "session": lead}
            shown = sessions.session(recorded, {})["agents"]
            self.assertEqual([(agent["id"], agent["label"], agent["type"], agent["parent"], agent["state"]) for agent in shown],
                             [(a, "count_a", "explorer", lead, "running"), (b, "count_b", None, lead, "running"),
                              (inner, "inner", None, b, "ended"), (late, "late", None, lead, "running")],
                             "its own threads since its day, each under the thread that spawned it")
            self.assertEqual({agent["kind"] for agent in shown}, {"subagent"})
            theirs = sessions.session({**recorded, "pid": 4243, "session": other}, {})["agents"]
            self.assertEqual([(agent["label"], agent["parent"]) for agent in theirs], [("theirs", other)])
            # What a rollout gains is read as it comes; a line being written waits for its end.
            self.turn(second, "task_complete")
            with open(second, "a", encoding="utf-8") as handle:
                handle.write('{"type":"event_msg","payload":{"type":"task_started"')
            sessions.forget({4242, 4243})
            states = {agent["label"]: agent["state"] for agent in sessions.session(recorded, {})["agents"]}
            self.assertEqual(states, {"count_a": "running", "count_b": "ended", "inner": "ended", "late": "running"})
            with open(second, "a", encoding="utf-8") as handle:
                handle.write("}}\n")
            self.assertEqual(sessions.session(recorded, {})["agents"][1]["state"], "running")
            in_background = sessions.session({**recorded, "background": True}, {})
            self.assertEqual(len(in_background["agents"]), 4, "a role in the background shows its subagents too")
        ended = sessions.session(recorded, {})
        self.assertEqual({agent["state"] for agent in ended["agents"]}, {"ended"}, "none runs once its session ended")
        sessions.forget(set())
        sessions.forget(set())
        self.assertEqual((sessions.threads.roots, sessions.threads.heads, sessions.threads.turns), ({}, {}, {}))
        # The transcript its hook named is its rollout, wherever Codex keeps it.
        moved = self.base / "elsewhere" / "sessions" / "2026" / "12" / "14"
        moved.parent.mkdir(parents=True)
        (self.base / "codex" / "sessions" / "2026" / "12" / "14").rename(moved)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.base / "codex")}):
            recorded["background"] = True
            self.assertEqual(sessions.session(recorded, {})["agents"], [])
            named = sessions.session({**recorded, "transcript": str(moved / root.name)}, {})
        self.assertEqual([agent["label"] for agent in named["agents"]], ["count_a", "count_b", "inner"])


class RoleCase(TempCase):
    """A lead in Codex with a task, the stand-in for Codex CLI and the `harness` command on the PATH."""

    def setUp(self):
        super().setUp()
        self.state = self.base / "state"
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        for name, text in (("codex", FAKE_CODEX),
                           ("harness", f"#!/bin/sh\nexec {sys.executable} {ROOT / 'bin' / 'harness'} \"$@\"\n")):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.log = self.base / "codex.log"
        env = {key: value for key, value in os.environ.items() if not key.startswith(("HARNESS_", "FAKE_CODEX_"))}
        env.update({"HARNESS_STATE": str(self.state), "FAKE_CODEX_LOG": str(self.log),
                    "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("SCRIPT", str(ROOT / "bin" / "harness")), ("SERVE_S", 0.1)):
            patcher = mock.patch.object(background, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = Store()
        self.lead = self.store.new_lead("Billing", str(self.base), agent="codex")["id"]
        self.repo = repository()
        self.task = self.store.new_task("Retry failed charges", self.lead, self.repo)["id"]

    def until(self, done, what, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if done():
                return
            time.sleep(0.05)
        self.fail(f"{what}: {json.dumps(self.store.task(self.task), indent=1)}\n{self.ran()}")

    def ran(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def session(self, role):
        return (self.store.task(self.task).get("sessions") or {}).get(role) or {}


class RunTest(RoleCase):
    """A role in Codex with the harness as its parent: in a terminal, and in the background."""

    def test_a_worker_and_a_reviewer_run_in_the_background_one_after_the_other(self):
        os.environ["FAKE_CODEX_HANDS_OVER"] = "1"
        cli.move(self.store, self.task, "working", None)
        worker = self.session("worker")
        self.assertEqual((worker["agent"], worker["session"], worker["background"]), ("codex", "0199a213-worker", True))
        # The worker hands the task over from inside its sandbox: the harness that runs it starts the reviewer.
        self.until(lambda: self.store.task(self.task).get("approved"), "the reviewer approves the task")
        self.until(lambda: not sessions_lib.held(self.session("reviewer").get("mark")), "the reviewer ends")
        task = self.store.task(self.task)
        self.assertEqual((task["phase"], task["needs_owner"]), ("delivery", True))
        self.assertIn("it meets the spec", task["note"])
        self.assertNotIn("start", task)
        worktree = task["worktree"]
        self.assertEqual(self.ran(), [f"worker {self.task} {self.lead} codex exec", f"reviewer {self.task} {self.lead} codex exec"])
        self.assertEqual(self.session("reviewer")["session"], "0199a213-reviewer")
        # The harness that ran the worker stayed until the reviewer it started named its session.
        self.until(lambda: not sessions_lib.held(worker["mark"]), "the worker ends")
        shown = sessions_lib.Sessions().session(self.session("worker"), {})
        self.assertEqual((shown["state"], shown["background"], shown["id"]), ("ended", True, "0199a213-worker"))
        # Its events are kept, and `attach` shows them.
        out = io.StringIO()
        cli.follow(self.session("worker"), out)
        self.assertEqual(out.getvalue().splitlines(), ["$ make test", "The tests pass."])
        # The worker cannot commit in Codex's sandbox: the harness committed its work before the reviewer started.
        self.assertIn("Do not commit", cli.prompt_for(self.store, "worker", self.task)[0])
        log = subprocess.run(["git", "-C", worktree, "log", "--format=%s", f"main..harness/{self.task}"],
                             capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(log, ["Retry failed charges"])
        self.assertEqual(subprocess.run(["git", "-C", worktree, "status", "--porcelain"], capture_output=True, text=True).stdout, "")
        self.assertEqual((Path(worktree) / "retry.txt").read_text(), "retry twice\n")
        with mock.patch("os.execvp") as opened, mock.patch("os.chdir") as moved:
            cli.attach(self.store, self.task, "worker")
        self.assertEqual(opened.call_args.args[1], ["codex", "resume", "0199a213-worker"])
        moved.assert_called_once_with(worktree)

    def test_a_worker_in_a_folder_that_is_no_repository_works_there_and_nothing_is_committed(self):
        folder = os.path.realpath(tempfile.mkdtemp())
        self.task = self.store.new_task("Tidy the notes", self.lead, folder)["id"]
        os.environ["FAKE_CODEX_HANDS_OVER"] = "1"
        cli.move(self.store, self.task, "working", None)
        self.until(lambda: self.store.task(self.task).get("approved"), "the reviewer approves the task")
        self.until(lambda: not sessions_lib.held(self.session("reviewer").get("mark")), "the reviewer ends")
        task = self.store.task(self.task)
        self.assertEqual((task["phase"], task["worktree"], task["branch"]), ("delivery", None, None))
        self.assertEqual(os.listdir(folder), ["retry.txt"], "the worker wrote in the folder, which got no git folder")
        text = cli.prompt_for(self.store, "worker", self.task)[0]
        self.assertIn("no git repository", text)
        self.assertNotIn("Do not commit", text)
        self.assertIn("+retry twice", cli.change_of(self.store, self.task))

    def test_a_role_asked_for_from_inside_a_sandbox_is_started_by_the_harness_outside(self):
        with mock.patch.dict(os.environ, {"HARNESS_INSIDE": "codex"}):
            task = cli.move(self.store, self.task, "working", None)
            self.assertEqual((task["phase"], task["start"], task["worktree"]), ("working", "worker", None))
            cli.serve_starts(self.store)
            self.assertEqual(self.store.task(self.task)["start"], "worker", "one inside starts nothing")
        self.assertEqual(self.ran(), [])
        cli.serve_starts(self.store)
        task = self.store.task(self.task)
        self.assertNotIn("start", task)
        self.assertTrue(Path(task["worktree"]).is_dir())
        self.assertEqual(self.session("worker")["session"], "0199a213-worker")
        # Asked for, then moved on: not started any more.
        self.until(lambda: not sessions_lib.held(self.session("worker").get("mark")), "the worker ends")
        self.store.ask_start(self.task, "worker")
        self.store.set_phase(self.task, "delivery")
        self.assertEqual(self.store.claim_starts(), [])

    def test_a_reviewer_in_a_sandbox_that_stops_the_task_asks_for_no_worker(self):
        self.store.set_phase(self.task, "working")
        self.store.set_phase(self.task, "delivery")
        with mock.patch.dict(os.environ, {"HARNESS_INSIDE": "codex"}):
            task = cli.move(self.store, self.task, "working", "say which currency", "reviewer", verdict="circles", why="unclear")
        self.assertEqual((task["phase"], task["needs_owner"]), ("delivery", True))
        self.assertNotIn("start", task)

    def test_a_role_that_ends_without_moving_its_task_on_waits_for_the_owner(self):
        cli.move(self.store, self.task, "working", None)
        self.until(lambda: self.store.task(self.task).get("needs_owner"), "the owner is told")
        self.assertIn("The worker ended its turn and left the task in working", self.store.task(self.task)["note"])
        os.environ["FAKE_CODEX_EXIT"] = "7"
        cli.move(self.store, self.task, "working", "go on")
        self.until(lambda: self.store.task(self.task).get("needs_owner"), "the owner is told")
        self.assertIn("The worker ended with an error: exit code 7", self.store.task(self.task)["note"])

    def test_a_role_that_does_not_start_waits_for_the_owner(self):
        os.environ["FAKE_CODEX_REFUSES"] = "1"
        with self.assertRaises(HarnessError) as refused:
            cli.move(self.store, self.task, "working", None)
        self.assertIn("not logged in", str(refused.exception))
        task = self.store.task(self.task)
        self.assertEqual((task["phase"], task["needs_owner"]), ("working", True))
        self.assertIn("The worker did not start: not logged in", task["note"])

    def test_a_lead_runs_in_its_terminal_with_the_harness_as_its_parent(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        seen = []
        real = subprocess.Popen

        def popen(line, **kwargs):
            if line[0] == "codex":
                seen.append((line, kwargs["env"], dict(self.store.lead(self.lead)["session"])))
            return real(line, **kwargs)

        with mock.patch("subprocess.Popen", side_effect=popen), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["run", "lead", self.lead])
        self.assertEqual(code, 3, "the exit code of the agent")
        [(line, env, session)] = seen
        self.assertEqual(line[:5], ["codex", "--sandbox", "workspace-write", "--add-dir", str(self.state)])
        self.assertIn("You lead Billing", line[-1])
        self.assertEqual((env["HARNESS_LEAD"], env["HARNESS_ROLE"], env["HARNESS_INSIDE"]), (self.lead, "lead", "codex"))
        self.assertEqual((session["agent"], session["pid"]), ("codex", os.getpid()))
        self.assertTrue(sessions_lib.held(session["mark"]) is False, "the mark goes with the session")
        self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(self.base))
        self.assertEqual(self.ran(), [f"lead  {self.lead} codex --sandbox"])


    def test_a_lead_started_again_goes_on_in_its_session_of_codex(self):
        home = self.base / "codex-home"
        rollout = home / "sessions" / "2026" / "01" / "02" / "rollout-2026-01-02T03-04-05-0199a213-lead.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n")
        self.store.set_session("lead", self.lead, "lead", {"role": "lead", "agent": "codex", "pid": 1,
                                                           "session": "0199a213-lead", "transcript": str(rollout)})
        self.addCleanup(os.chdir, os.getcwd())
        seen = []
        real = subprocess.Popen

        def popen(line, **kwargs):
            if line[0] == "codex":
                seen.append((line, dict(self.store.lead(self.lead)["session"])))
            return real(line, **kwargs)

        def run(*more):
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}), mock.patch("subprocess.Popen", side_effect=popen), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                cli.main(["run", "lead", self.lead, *more])
            return seen[-1]

        line, session = run()
        self.assertEqual(line[:6], ["codex", "resume", "--sandbox", "workspace-write", "--add-dir", str(self.state)])
        self.assertEqual(line[-2], "0199a213-lead")
        self.assertIn("your session was resumed", line[-1])
        self.assertIn("harness note inbox", line[-1])
        # The harness knows the session from the start: a lead that sits idle is told of its notes at once.
        self.assertEqual((session["session"], session["transcript"], session["pid"]), ("0199a213-lead", str(rollout), os.getpid()))
        # Asked for a new one, and when Codex keeps the session no more.
        line, session = run("--new")
        self.assertEqual(line[:3], ["codex", "--sandbox", "workspace-write"])
        self.assertIn("You lead Billing", line[-1])
        self.assertNotIn("session", session)
        self.store.update_session("lead", self.lead, "lead", {"session": "0199a213-lead"})
        self.assertEqual(run()[0][1], "resume", "found by its name without the path its hook gave")
        rollout.unlink()
        self.store.update_session("lead", self.lead, "lead", {"session": "0199a213-lead"})
        self.assertEqual(run()[0][1], "--sandbox")


class WakeTest(RoleCase):
    """A lead in Codex that sits idle is told of the notes that wait for it."""

    def note(self, title):
        note = self.store.new_note(title)["id"]
        self.store.send_note(note, self.lead)
        return note

    def queued(self):
        return [line for line in self.ran() if line.startswith("queue ")]

    def test_an_idle_lead_is_told_once_of_the_notes_that_wait_and_again_of_another(self):
        now = [0.0]
        waker = cli.Waker(self.store, agents.Codex(), self.lead, clock=lambda: now[0])
        first = self.note("RAM usage")
        self.assertFalse(waker.look(), "no session of the lead is known")
        self.store.set_session("lead", self.lead, "lead", {"role": "lead", "agent": "codex", "pid": 1})
        cli.hook(self.store, "session-start", {"HARNESS_LEAD": self.lead, "HARNESS_ROLE": "lead"},
                 json.dumps({"session_id": "0199a213-lead"}))
        self.store.update_session("lead", self.lead, "lead", {"turn": "working"})
        self.assertFalse(waker.look(), "one that works is told by its Stop hook")
        self.assertEqual(self.queued(), [])
        self.store.update_session("lead", self.lead, "lead", {"turn": "idle"})
        self.assertTrue(waker.look())
        told = f"queue --thread 0199a213-lead --message 1 note from the owner waits for you: run `harness note inbox {self.lead}`."
        self.assertEqual(self.queued(), [told])
        self.assertFalse(waker.look(), "it was told of that note")
        self.note("Slow tests")
        self.assertTrue(waker.look())
        self.assertIn("2 notes from the owner wait for you", self.queued()[-1])
        # Once it read them none waits; a later note is told of again, also one sent a second time.
        self.store.deliver_notes(self.lead)
        self.assertFalse(waker.look())
        self.assertEqual(waker.told, set())
        self.store.send_note(first, self.lead)
        self.assertTrue(waker.look())
        self.assertEqual(len(self.queued()), 3)

    def test_a_telling_that_failed_is_tried_again_later(self):
        now = [0.0]
        waker = cli.Waker(self.store, agents.Codex(), self.lead, clock=lambda: now[0])
        self.store.set_session("lead", self.lead, "lead", {"role": "lead", "agent": "codex", "pid": 1,
                                                           "session": "0199a213-lead", "turn": "idle"})
        self.note("RAM usage")
        with mock.patch.dict(os.environ, {"FAKE_CODEX_QUEUE_EXIT": "1"}):
            self.assertFalse(waker.look())
            self.assertFalse(waker.look())
        self.assertEqual(len(self.queued()), 1, "not at every look")
        self.assertFalse(waker.look(), "not before its time")
        now[0] = cli.WAKE_S
        self.assertTrue(waker.look())
        self.assertEqual(len(self.queued()), 2)
        # An agent that takes no message from outside is not told: its lead waits for its notes itself.
        self.note("Slow tests")
        self.assertFalse(cli.Waker(self.store, agents.Claude(), self.lead).look())
        with mock.patch.object(agents.Codex, "program", "no-such-codex"):
            self.assertFalse(cli.Waker(self.store, agents.Codex(), self.lead).look())

    def test_the_harness_that_stays_with_a_lead_tells_it(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        self.note("RAM usage")
        real = subprocess.Popen

        def popen(line, **kwargs):
            # What its hooks note once it runs: which session it is, and that its first turn ended.
            started = real(line, **kwargs)
            self.store.update_session("lead", self.lead, "lead", {"session": "0199a213-lead", "turn": "idle"})
            return started

        with mock.patch.dict(os.environ, {"FAKE_CODEX_STAYS": "1"}), mock.patch("subprocess.Popen", side_effect=popen), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(["run", "lead", self.lead])
        self.assertEqual(len(self.queued()), 1, self.ran())
        self.assertIn("--thread 0199a213-lead", self.queued()[0])


class PanelAgentsTest(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.base / "state")
        self.sent = []
        self.panel = panel_main.Panel(self.sent.append, store=self.store, clock=lambda: 0.0,
                                      start=lambda store, task: None, serve=lambda store: None)

    def requests(self, op):
        return [m["panesmith"] for m in self.sent if "panesmith" in m and m["panesmith"].get("op") == op]

    def answer_agents(self, **answer):
        self.panel.handle({"panesmith": {"id": self.requests("agents")[-1]["id"], **answer}})

    def state(self):
        return next(m for m in reversed(self.sent) if m.get("type") == "state")

    def test_a_lead_may_run_in_the_agents_that_are_connected_and_have_the_plugin(self):
        for _ in range(panel_main.AGENTS_TICKS + 1):
            self.panel.tick()
        self.assertEqual(len(self.requests("agents")), 2)
        self.answer_agents(ok=True, agents=[
            {"id": "claude-code", "name": "Claude Code", "connected": True, "plugin": "added"},
            {"id": "codex", "name": "Codex CLI", "connected": True, "plugin": "added"},
            {"id": "gemini", "name": "Gemini CLI", "connected": True, "plugin": "unsupported"}])
        self.assertEqual(self.state()["agents"], [{"id": "claude", "title": "Claude Code"}, {"id": "codex", "title": "Codex CLI"}])
        self.panel.handle({"type": "new_lead", "name": "Search", "dir": str(self.base), "agent": "codex"})
        [lead] = self.store.leads()
        self.assertEqual(lead["agent"], "codex")
        self.panel.handle({"panesmith": {"id": self.requests("open-layout")[-1]["id"], "ok": True, "layout": "uid-1"}})
        self.assertEqual(self.state()["leads"][0]["agent"], "Codex CLI")
        self.panel.handle({"type": "new_lead", "name": "Odd", "dir": str(self.base), "agent": "gemini"})
        self.assertIn("the agent is one of", self.sent[-2]["error"])

    def test_with_one_agent_a_new_lead_runs_in_it_and_an_older_panesmith_names_none(self):
        self.panel.tick()
        self.answer_agents(ok=True, agents=[
            {"id": "claude-code", "connected": True, "plugin": "notAdded"},
            {"id": "codex", "connected": True, "plugin": "added"}])
        self.assertEqual(self.state()["agents"], [{"id": "codex", "title": "Codex CLI"}])
        self.panel.handle({"type": "new_lead", "name": "Search", "dir": str(self.base)})
        self.assertEqual(self.store.leads()[0]["agent"], "codex")
        self.panel.handle({"panesmith": {"id": self.requests("open-layout")[-1]["id"], "ok": True}})
        for _ in range(panel_main.AGENTS_TICKS):
            self.panel.tick()
        self.answer_agents(ok=False, error="Panesmith answers terminals, show, run, not `agents`")
        self.assertEqual(self.state()["agents"], [])
        self.panel.handle({"type": "new_lead", "name": "Billing", "dir": str(self.base)})
        # By its name: two leads made in the same millisecond have no order.
        self.assertIsNone(next(lead for lead in self.store.leads() if lead["name"] == "Billing")["agent"])


if __name__ == "__main__":
    unittest.main()
