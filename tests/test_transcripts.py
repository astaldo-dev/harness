"""The windows look up the transcript of every session of their tasks on every tick: the lookup must not cost as much as
all the sessions the user ever had, nor read what a window does not show."""

import os
import time
from unittest import mock

from helpers import TempCase

from harness import sessions as sessions_lib


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class TranscriptsTest(TempCase):
    def setUp(self):
        super().setUp()
        self.claude = self.base / "claude"
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = Clock()
        self.index = sessions_lib.Transcripts(clock=self.clock)

    def transcript(self, project, session):
        folder = self.claude / "projects" / project
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{session}.jsonl"
        path.write_text("{}\n")
        return path

    def age(self, *projects):
        """Makes the folders look changed long ago, as those of the user's old sessions are."""
        old = time.time_ns() - 10 * sessions_lib.RACY_NS
        for project in projects:
            os.utime(self.claude / "projects" / project, ns=(old, old))

    def test_finds_a_session_by_its_id_or_the_start_of_it_in_any_project(self):
        first = self.transcript("-code-a", "11111111-aaaa")
        second = self.transcript("-code-b", "22222222-bbbb")
        self.assertEqual(self.index.of("22222222-bbbb"), second)
        self.assertEqual(self.index.of_short("1111"), first)
        self.assertIsNone(self.index.of("1111"), "an id is the whole id")
        self.assertIsNone(self.index.of_short("3333"))

    def test_lists_again_only_the_project_whose_folder_changed(self):
        for project in range(5):
            for session in range(10):
                self.transcript(f"-p{project}", f"{project}{session}000000-x")
        self.age(*(f"-p{project}" for project in range(5)))
        listed = []
        original = sessions_lib.Transcripts.listed
        with mock.patch.object(sessions_lib.Transcripts, "listed",
                               staticmethod(lambda folder: listed.append(os.path.basename(folder)) or original(folder))):
            self.assertIsNotNone(self.index.of_short("09"))
            self.assertEqual(sorted(listed), [f"-p{project}" for project in range(5)])
            listed.clear()
            for _ in range(50):
                self.index.of_short("19")
            self.assertEqual(listed, [], "within FRESH_S the folders are not looked at")
            self.clock.now += sessions_lib.FRESH_S
            new = self.transcript("-p3", "39990000-new")
            self.assertEqual(self.index.of("39990000-new"), new)
            self.assertEqual(listed, ["-p3"], "only the folder that changed is listed again")

    def test_a_transcript_that_came_or_went_shows_at_once_when_asked_for_a_fresh_answer(self):
        self.assertIsNone(self.index.of("s1"))
        path = self.transcript("-p", "s1")
        self.assertIsNone(self.index.of("s1"), "within FRESH_S the index answers as it was")
        self.assertEqual(self.index.of("s1", fresh=True), path)
        path.unlink()
        self.assertIsNone(self.index.of("s1", fresh=True))

    def test_a_folder_changed_just_now_is_listed_again_even_when_its_time_stays(self):
        self.transcript("-p", "s1")
        stamp = (self.claude / "projects" / "-p").stat().st_mtime_ns
        self.index.of("s1")
        path = self.transcript("-p", "s2")
        os.utime(self.claude / "projects" / "-p", ns=(stamp, stamp))  # a clock too coarse to tell
        self.assertEqual(self.index.of("s2", fresh=True), path)

    def test_the_index_follows_the_folder_of_claude_code(self):
        self.transcript("-p", "s1")
        self.assertIsNotNone(self.index.of("s1"))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.base / "other")}):
            self.assertIsNone(self.index.of("s1"))


class WhatAWindowReadsTest(TempCase):
    def setUp(self):
        super().setUp()
        self.claude = self.base / "claude"
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_agents_a_session_reads_neither_its_subagents_nor_its_workflows(self):
        session = "abcdef12-0000"
        project = self.claude / "projects" / "p"
        (project / session / "subagents").mkdir(parents=True)
        (project / f"{session}.jsonl").write_text("{}\n")
        (project / session / "subagents" / "agent-a1.jsonl").write_text("{}\n")
        recorded = {"role": "worker", "agent": "claude", "session": session[:8], "background": True}
        sessions = sessions_lib.Sessions()
        self.assertEqual([agent["id"] for agent in sessions.session(recorded, {})["agents"]], ["a1"])
        with mock.patch.object(sessions_lib.Sessions, "agents", side_effect=AssertionError("read the agents")):
            shown = sessions.session(recorded, {}, agents=False)
        self.assertEqual((shown["id"], shown["agents"]), (session, []))

    def state(self, role, background=False, **entry):
        """The state of a session of `role` that Claude Code's registry has as `entry`."""
        live = {42: {"pid": 42, "sessionId": "abcdef12-0000", **entry}}
        recorded = {"role": role, "agent": "claude", **({"session": "abcdef12", "background": True} if background else {"pid": 42})}
        shown = sessions_lib.Sessions().session(recorded, live, agents=False)
        return shown["state"], shown["waiting"]

    def test_a_worker_or_a_reviewer_whose_commands_run_in_the_background_works(self):
        for role in ("worker", "reviewer"):
            for background in (True, False):
                with self.subTest(role=role, background=background):
                    self.assertEqual(self.state(role, background, status="shell"), ("working", None))
                    self.assertEqual(self.state(role, background, status="busy"), ("working", None))
                    self.assertEqual(self.state(role, background, status="idle"), ("idle", None))
                    self.assertEqual(self.state(role, background, status="shell", waitingFor="Bash"), ("waiting", "Bash"))

    def test_a_lead_that_only_waits_for_its_notes_in_the_background_is_idle(self):
        self.assertEqual(self.state("lead", status="shell"), ("idle", None))
        self.assertEqual(self.state("lead", status="idle"), ("idle", None))
        self.assertEqual(self.state("lead", status="busy"), ("working", None))
        self.assertEqual(self.state("lead", status="shell", waitingFor="Bash"), ("waiting", "Bash"))

    def test_the_processes_are_asked_for_once_and_only_for_a_process_in_a_terminal(self):
        with mock.patch.object(sessions_lib, "parents", return_value={30: 20, 20: 10}) as parents:
            self.assertIsNone(sessions_lib.Shells([]).terminal_of(30), "no terminal has a shell")
            self.assertIsNone(sessions_lib.Shells([{"id": "t1", "shell": 10}]).terminal_of(None))
            self.assertEqual(parents.call_count, 0)
            shells = sessions_lib.Shells([{"id": "t0", "shell": 5}, {"id": "t1", "shell": 10}])
            self.assertEqual((shells.terminal_of(30), shells.terminal_of(20), shells.terminal_of(7)), ("t1", "t1", None))
            self.assertEqual(parents.call_count, 1)
