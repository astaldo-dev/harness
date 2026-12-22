"""The backend of the control panel of the harness: the tasks of all leads by phase, and the actions on them.

Every `TICK_S` seconds the backend asks Panesmith for the terminals; with the answer it reads the leads and tasks of
the harness's state and the agent session of each recorded role, and sends `state` when it changed. Every
`AGENTS_TICKS` ticks it asks Panesmith for the agents too: a lead may run in one the user connected and that has the
plugin of the harness, and the window lets the owner choose only when there is more than one. On every tick it also
starts the roles asked for by a role that may not start them itself (`harness.tasks.serve_starts`).

From the window:
- `state`: answers `state`;
- `new_lead` (`name`, `dir`, `agent`): a new lead and its layout: a terminal that runs `harness run lead <lead>` and
  its cockpit (`lead-cockpit`); the layout shows. `name` has 1 to 24 characters (`store.MAX_LEAD_NAME`), as the
  name of a layout of Panesmith has; `dir` is the folder the lead works in, one that is there (a lead of the panel always has one).
  `agent` is one of `agents` of the state; without it the lead runs in the only one there is, else in the default
  one;
- `open_lead` (`lead`): shows the lead's layout, or opens it anew when it is gone;
- `open_task` (`task`): the same for the lead of the task; a task whose lead was removed has no layout, which the
  events say;
- `clear_events`: forgets the events;
- `remove_lead` (`lead`, `tasks`: `keep` or `delete`): removes the lead (`Store.remove_lead`); its layout stays;
- the workers and reviewers work in the background and start by themselves when their task moves on
  (`harness.background`): the owner talks to the lead, and answers here only a task its reviewer approved;
- `show` (`task`, `role`): shows the terminal the role's session runs in;
- `task_done` (`task`): the owner closes a task in `delivery`;
- `task_iterate` (`task`, `note`: what to do, 1 to 2000 characters): the owner asks for another iteration of a task in
  `delivery`, as `harness task phase <task> working --note <note>`: its worker starts again in the background, in the
  same worktree and on the same branch;
- `set_done_days` (`days`: 1 to 3650, or `null` for all): how long a done task still shows, here and in the cockpits
  (`Store.set_done_days`).

To the window: `state` (`agents`: the agents a new lead may run in, each `id` and `title`; `leads`, each with its
`agent` and with `tasks` and `open`: how many tasks it has and how many of them are not done,
all of them, also the done ones outside the window; `tasks`: the tasks not done and the done ones within the window, a done one with its
`done_at`, each with its `iteration` and `approved` (its reviewer approved it, it waits for the owner); `settings`: `done_days`; `error`;
`events`: what happened in the last `EVENTS_S` seconds, the latest first), `result` (`action`, `ok`, `error`), `error` (`error`).

The events (`Events`) are what the owner had nowhere else to see: every action that failed and every `error`, and
what changed on the tasks and leads between two states (a task moved on, its reviewer approved it, it asks the owner,
a role started or ended, a lead came or went). They live in the window's backend: a new one starts without them.

Panesmith hears `{"panesmith": {"id", "op", ...}}` (`terminals`, `agents`, `layouts`, `open-layout`, `show-layout`,
`run`, `show`) and answers `{"panesmith": {"id", "ok", ...}}` on stdin. One action runs at a time: a flow is a generator
whose every `yield` is a request to Panesmith and whose `return` is the error or `None`.
"""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
from pathlib import Path

from harness import agents as agents_lib
from harness import background as background_lib
from harness import sessions as sessions_lib
from harness import tasks as tasks_lib
from harness.store import MAX_NOTE, HarnessError, Store, check_lead_name, done_time, iteration_of, shown_tasks

TICK_S = 2.0
AGENTS_TICKS = 5  # the agents are asked for on every fifth tick
TIMEOUT_S = 30.0
EVENTS_S = 30 * 60  # how long an event shows
MAX_EVENTS = 200
PHASE_TITLES = {"spec": "Spec", "working": "Working", "delivery": "Delivery", "done": "Done"}
ACTION_TITLES = {"new_lead": "New lead", "open_lead": "Open lead", "open_task": "Open task", "remove_lead": "Remove lead",
                 "show": "Show", "task_done": "Done", "task_iterate": "Another iteration",
                 "set_done_days": "Done tasks shown"}
MAX_MESSAGE = 1_000_000
ROLES = ("worker", "reviewer")
TERMINAL = re.compile(r"[^a-z0-9-]+")


def terminal_name(role, task):
    """A terminal's name: lower case letters, digits and dashes."""
    return TERMINAL.sub("-", f"{role}-{task}".lower()).strip("-")[:40]


def start_in_background(store, task_id):
    """Starts the role of the task's phase without holding the window up (starting one takes seconds); what fails waits
    on the task for the owner (`harness.background`)."""

    def run():
        try:
            tasks_lib.start_role(store, task_id)
        except HarnessError:
            pass

    threading.Thread(target=run, daemon=True).start()


def serve_in_background(store):
    """Starts the roles asked for (`harness.tasks.serve_starts`) without holding the window up; the thread."""

    def run():
        try:
            tasks_lib.serve_starts(store)
        except HarnessError:
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def agents_of(answer):
    """The agents of the harness a lead may run in, from what Panesmith says of its agents: those the user connected
    and that have the plugin of the harness. A Panesmith that does not know the request names none."""
    ready = {item.get("id") for item in answer if isinstance(item, dict)
             and item.get("connected") is True and item.get("plugin") == "added"}
    return [name for name, agent in agents_lib.ADAPTERS.items() if agent.panesmith in ready]


def lead_tiles(lead):
    """The layout of a lead: its terminal on the left (a bit over a third), its cockpit on the right."""
    # Named by the lead's id: Panesmith keeps the names of terminals unique, so the terminals of two leads differ.
    terminal = {"terminal": {"name": lead["id"], "dir": lead.get("dir"), "run": "lead", "args": {"lead": lead["id"]}}}
    cockpit = {"window": {"app": "lead-cockpit", "params": {"lead": lead["id"]}, "title": f"{lead['name']} · cockpit"}}
    if not lead.get("dir"):
        del terminal["terminal"]["dir"]
    return {"row": [{"share": 0.36, **terminal}, {"share": 0.64, **cockpit}]}


class Events:
    """What happened, the latest first: `{"at": ms since the epoch, "level", "text"}` with `detail` when there is more
    to say. `level` is `error` (failed), `ask` (waits for the owner), `good` (approved, done), `info` (started) or
    `""`. An event shows for `EVENTS_S` seconds, at most `MAX_EVENTS` of them."""

    def __init__(self, now=time.time):
        self.now = now
        self.items = []

    def add(self, level, text, detail=None):
        item = {"at": int(self.now() * 1000), "level": level, "text": text}
        if detail:
            item["detail"] = detail
        self.items.insert(0, item)
        del self.items[MAX_EVENTS:]

    def recent(self):
        since = int((self.now() - EVENTS_S) * 1000)
        self.items = [item for item in self.items if item["at"] >= since]
        return list(self.items)

    def clear(self):
        self.items = []


def snapshot(task, roles):
    """What of a task the events follow."""
    return {"title": task.get("title") or task.get("id"), "phase": task.get("phase"), "approved": task.get("approved") is True,
            "needs_owner": task.get("needs_owner") is True, "note": task.get("note"), "note_from": task.get("note_from"),
            "roles": {role: (session["state"], session["waiting"]) for role, session in roles.items()}}


def changes(before, after):
    """The events of what changed from the tasks `before` to the tasks `after` (`{id: snapshot}`): `(level, text)`."""
    found = []
    for task_id, now in after.items():
        was = before.get(task_id)
        title = now["title"]
        if was is None:
            if now["phase"] != "done":  # a done one shows again when the window of done tasks grows
                found.append(("", f"New task {title} in {PHASE_TITLES.get(now['phase'], now['phase'])}."))
            continue
        if now["phase"] != was["phase"]:
            if now["phase"] == "done":
                found.append(("good", f"{title} is done."))
            elif was["phase"] == "delivery" and now["phase"] == "working":
                who = "the owner asked for another iteration" if now["note_from"] == "owner" else "the reviewer found what to fix"
                found.append(("", f"{title} went back to Working: {who}."))
            else:
                found.append(("", f"{title} went to {PHASE_TITLES.get(now['phase'], now['phase'])}."))
        if now["approved"] and not was["approved"]:
            found.append(("good", f"The reviewer approved {title}: it waits for you."))
        elif now["needs_owner"] and not now["approved"] and (not was["needs_owner"] or now["note"] != was["note"]):
            found.append(("ask", f"{title} asks you: {now['note']}" if now["note"] else f"{title} waits for you."))
        for role in ROLES:
            state, waiting = now["roles"].get(role, (None, None))
            old_state, old_waiting = was["roles"].get(role, (None, None))
            running, ran = state not in (None, "ended"), old_state not in (None, "ended")
            if running and not ran:
                found.append(("info", f"The {role} of {title} started."))
            elif ran and not running and state == "ended":
                found.append(("", f"The {role} of {title} ended."))
            if state == "waiting" and (old_state != "waiting" or waiting != old_waiting):
                found.append(("ask", f"The {role} of {title} waits for you: {waiting}." if waiting else f"The {role} of {title} waits for you."))
    return found


class Panel:
    def __init__(self, send, store=None, sessions=None, clock=time.monotonic, start=start_in_background,
                 serve=serve_in_background, now=time.time):
        self.events = Events(now)
        self.seen = None  # the tasks of the last state, `{id: snapshot}`; the leads, `{id: name}`
        self.seen_leads = None
        self.failed = None  # the error of the last state, said once
        self._send = send
        self.store = store or Store()
        self.start = start  # starts the role of a task's phase: `start(store, task_id)`
        self.serve = serve  # starts the roles asked for: `serve(store)`, the thread that does
        self.serving = None
        self.agents = []  # the agents a new lead may run in, by name
        self.asked_agents = None  # the id of the `agents` request that waits for its answer
        self.ticks = 0
        self.sessions = sessions or sessions_lib.Sessions()
        self.clock = clock
        self.requests = 0
        self.asked = None  # the id of the `terminals` request that waits for its answer
        self.terminals = []
        self.operation = None  # {"flow", "action", "request", "deadline"}
        self.last = None

    # -- state -------------------------------------------------------------------------------------------------------

    def send(self, message):
        """To the window; what failed is an event too."""
        if message.get("type") == "result" and not message.get("ok") and message.get("error"):
            self.events.add("error", f"{ACTION_TITLES.get(message.get('action'), message.get('action'))}: {message['error']}")
        elif message.get("type") == "error" and message.get("error"):
            self.events.add("error", message["error"])
        self._send(message)
        if message.get("type") == "error":
            self.send_state()  # a result is followed by the state anyway

    def request(self, body):
        self.requests += 1
        request = str(self.requests)
        self.send({"panesmith": {"id": request, **body}})
        return request

    def tick(self):
        if self.asked is None:
            self.asked = self.request({"op": "terminals"})
        if self.ticks % AGENTS_TICKS == 0:
            self.asked_agents = self.request({"op": "agents"})
        self.ticks += 1
        if self.serving is None or not self.serving.is_alive():
            self.serving = self.serve(self.store)
        self.check_timeout()

    def build(self):
        live = sessions_lib.registry()
        terminal_of = sessions_lib.Shells(self.terminals).terminal_of
        status = self.store.status()
        settings = self.store.settings()
        names = {lead["id"]: lead["name"] for lead in status["leads"]}
        pids = set()
        tasks = []
        seen = {}
        for task in shown_tasks(status["tasks"], settings["done_days"]):
            recorded = task.get("sessions") if isinstance(task.get("sessions"), dict) else {}
            roles = {}
            for role in ROLES:
                session = self.sessions.session(recorded.get(role), live, agents=False)
                if isinstance(recorded.get(role), dict):
                    pids.add(recorded[role].get("pid"))
                if session is not None:
                    roles[role] = {"state": session["state"], "waiting": session["waiting"],
                                   "background": session.get("background") is True,
                                   "terminal": terminal_of(session["pid"]) if session["state"] != "ended" else None}
            seen[task.get("id")] = snapshot(task, roles)
            tasks.append({key: task.get(key) for key in ("id", "title", "phase", "note", "note_from", "needs_owner", "lead",
                                                          "branch")}
                         | {"lead_name": names.get(task.get("lead")), "roles": roles,
                            "done_at": done_time(task) if task.get("phase") == "done" else None,
                            "iteration": iteration_of(task), "approved": task.get("approved") is True})
        self.sessions.forget(pids)
        # The counts of every task of a lead, the hidden done ones too: removing a lead with `tasks: delete` deletes them.
        counts = {}
        for task in status["tasks"]:
            count = counts.setdefault(task.get("lead"), {"tasks": 0, "open": 0})
            count["tasks"] += 1
            count["open"] += task.get("phase") != "done"
        leads = [{key: lead.get(key) for key in ("id", "name", "dir", "layout")}
                 | {"agent": self.agent_title(lead)}
                 | counts.get(lead["id"], {"tasks": 0, "open": 0}) for lead in status["leads"]]
        agents = [{"id": name, "title": agents_lib.ADAPTERS[name].title} for name in self.agents]
        self.follow(seen, {lead["id"]: lead["name"] for lead in status["leads"]})
        return {"type": "state", "agents": agents, "leads": leads, "tasks": tasks, "settings": settings, "error": None,
                "events": self.events.recent()}

    def follow(self, tasks, leads):
        """The events of what changed since the last state; the first state is where they start from."""
        if self.seen is not None:
            for level, text in changes(self.seen, tasks):
                self.events.add(level, text)
            for lead_id, name in leads.items():
                if lead_id not in self.seen_leads:
                    self.events.add("", f"New lead {name}.")
            for lead_id, name in self.seen_leads.items():
                if lead_id not in leads:
                    self.events.add("", f"The lead {name} was removed.")
        self.seen, self.seen_leads, self.failed = tasks, leads, None

    @staticmethod
    def agent_title(lead):
        """The name of the agent the lead runs in, as the owner knows it."""
        try:
            return agents_lib.of_lead(lead).title
        except HarnessError:
            return lead.get("agent")

    def send_state(self, force=False):
        try:
            message = self.build()
        except HarnessError as failure:
            if str(failure) != self.failed:
                self.failed = str(failure)
                self.events.add("error", f"The state of the harness cannot be read: {failure}")
            message = {"type": "state", "agents": [], "leads": [], "tasks": [], "settings": None, "error": str(failure),
                       "events": self.events.recent()}
        if not force and message == self.last:
            return
        self.last = message
        if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE:
            self._send({"type": "error", "error": "The tasks are too many to show."})
            return
        self._send(message)

    # -- messages ----------------------------------------------------------------------------------------------------

    def handle(self, message):
        if isinstance(message, dict) and set(message) == {"panesmith"}:
            self.answer(message["panesmith"])
            return
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "state":
            self.send_state(force=True)
        elif kind == "new_lead":
            self.start_operation(kind, self.new_lead_flow(message.get("name"), message.get("dir"), message.get("agent")))
        elif kind == "open_lead":
            self.start_operation(kind, self.open_lead_flow(message.get("lead")))
        elif kind == "open_task":
            self.start_operation(kind, self.open_task_flow(message.get("task")))
        elif kind == "clear_events":
            self.events.clear()
            self.send_state()
        elif kind == "remove_lead":
            self.start_operation(kind, self.remove_lead_flow(message.get("lead"), message.get("tasks", "keep")))
        elif kind == "show":
            self.start_operation(kind, self.show_flow(message.get("task"), message.get("role")))
        elif kind == "set_done_days":
            self.set_done_days(message)
        elif kind in ("task_done", "task_iterate"):
            self.deliver(kind, message)
        else:
            self.send({"type": "error", "error": "invalid window message"})

    def answer(self, body):
        if not isinstance(body, dict):
            return
        if body.get("id") is not None and body.get("id") == self.asked:
            self.asked = None
            self.terminals = [item for item in body.get("terminals") or [] if isinstance(item, dict)] if body.get("ok") else []
            self.send_state()
            return
        if body.get("id") is not None and body.get("id") == self.asked_agents:
            self.asked_agents = None
            self.agents = agents_of(body.get("agents") or []) if body.get("ok") else []
            self.send_state()
            return
        operation = self.operation
        if operation is None or body.get("id") != operation["request"]:
            return
        self.advance(body)

    def set_done_days(self, message):
        """How long a done task still shows: saved at once (it asks Panesmith nothing), then the new `state`."""
        error = None
        if "days" not in message:
            error = "days is a number of days, or null for all"
        else:
            try:
                self.store.set_done_days(message["days"])
            except HarnessError as failure:
                error = str(failure)
        self.send({"type": "result", "action": "set_done_days", "ok": error is None, "error": error})
        self.send_state(force=True)

    def deliver(self, action, message):
        """The owner's answer to a task in `delivery`: `task_done` closes it, `task_iterate` sends it back to `working`
        with what to do and starts its worker. Saved at once, then the new `state`."""
        error = None
        task_id = message.get("task")
        try:
            if not isinstance(task_id, str):
                raise HarnessError("task is the id of a task")
            phase = self.store.task(task_id).get("phase")
            if phase != "delivery":
                raise HarnessError(f"task {task_id} is in {phase}; the owner answers a task in delivery")
            if action == "task_done":
                tasks_lib.move(self.store, task_id, "done", None, start=False)
            else:
                note = message.get("note")
                if not isinstance(note, str) or not note.strip():
                    raise HarnessError("say what to do in the next iteration")
                if len(note.strip()) > MAX_NOTE:
                    raise HarnessError(f"what to do has at most {MAX_NOTE} characters")
                tasks_lib.move(self.store, task_id, "working", note, "owner", start=False)
                self.start(self.store, task_id)
        except HarnessError as failure:
            error = str(failure)
        self.send({"type": "result", "action": action, "ok": error is None, "error": error,
                   "task": task_id if isinstance(task_id, str) else None})
        self.send_state(force=True)

    # -- actions -----------------------------------------------------------------------------------------------------

    def start_operation(self, action, flow):
        if self.operation is not None:
            flow.close()
            self.send({"type": "result", "action": action, "ok": False, "error": "another action is still running"})
            return
        self.operation = {"flow": flow, "action": action, "request": None, "deadline": None}
        self.advance(None)

    def advance(self, response):
        operation = self.operation
        try:
            body = operation["flow"].send(response)
        except StopIteration as done:
            error = done.value
        except HarnessError as failure:
            error = str(failure)
        else:
            operation["request"] = self.request(body)
            operation["deadline"] = self.clock() + TIMEOUT_S
            return
        self.operation = None
        self.send({"type": "result", "action": operation["action"], "ok": error is None, "error": error})
        self.send_state(force=True)

    def check_timeout(self):
        operation = self.operation
        if operation is not None and operation["deadline"] is not None and self.clock() >= operation["deadline"]:
            operation["request"] = None
            self.advance({"ok": False, "error": f"Panesmith did not answer within {TIMEOUT_S:g} s"})

    @staticmethod
    def refusal(response):
        error = response.get("error") if isinstance(response, dict) else None
        return error if isinstance(error, str) and error else "Panesmith refused the request"

    def open_layout(self, lead):
        opened = yield {"op": "open-layout", "name": lead["name"], "tiles": lead_tiles(lead), "show": True}
        if not opened.get("ok"):
            return self.refusal(opened)
        if isinstance(opened.get("layout"), str):
            self.store.set_lead_layout(lead["id"], opened["layout"])
        return None

    def new_lead_flow(self, name, folder, agent=None):
        try:
            name = check_lead_name(name if isinstance(name, str) else "")
        except HarnessError as error:
            return str(error)
        if not isinstance(folder, str) or not folder.strip():
            return "a lead needs a folder: choose the one it works in"
        if not Path(folder).expanduser().is_dir():
            return "the folder of the lead is not there"
        if agent is None and len(self.agents) == 1:
            agent = self.agents[0]
        if agent is not None and agent not in (self.agents or agents_lib.ADAPTERS):
            return "the agent is one of those the lead may run in"
        lead = self.store.new_lead(name, folder, agent)
        return (yield from self.open_layout(lead))

    def open_lead_flow(self, lead_id, task=None):
        if not isinstance(lead_id, str):
            return "lead is the id of a lead"
        lead = self.store.lead(lead_id)
        if lead.get("layout"):
            listing = yield {"op": "layouts"}
            if not listing.get("ok"):
                return self.refusal(listing)
            if any(isinstance(item, dict) and item.get("uid") == lead["layout"] for item in listing.get("layouts") or []):
                shown = yield {"op": "show-layout", "layout": lead["layout"]}
                return None if shown.get("ok") else self.refusal(shown)
            error = yield from self.open_layout(lead)
            if error is None:
                self.events.add("info", f"The layout of {lead['name']} was closed: it opened again"
                                + (f" for {task}." if task else "."))
            return error
        return (yield from self.open_layout(lead))

    def open_task_flow(self, task_id):
        """The layout of the task's lead: the lead's terminal and its cockpit, where the task is."""
        if not isinstance(task_id, str):
            return "task is the id of a task"
        task = self.store.task(task_id)
        title = task.get("title") or task_id
        lead_id = task.get("lead")
        if not lead_id:
            return f"{title} has no lead, so it has no layout to show."
        try:
            self.store.lead(lead_id)
        except HarnessError:
            return f"the lead of {title} ({lead_id}) was removed, so it has no layout to show."
        return (yield from self.open_lead_flow(lead_id, title))

    def remove_lead_flow(self, lead_id, tasks):
        if not isinstance(lead_id, str):
            return "lead is the id of a lead"
        if tasks not in ("keep", "delete"):
            return "the tasks of a removed lead are kept (keep) or deleted (delete)"
        self.store.remove_lead(lead_id, tasks)
        return None
        yield  # a flow, though it asks Panesmith nothing

    def show_flow(self, task_id, role):
        if role not in ROLES or not isinstance(task_id, str):
            return "show a worker or a reviewer of a task"
        task = next((item for item in (self.last or {}).get("tasks", []) if item.get("id") == task_id), None)
        terminal = ((task or {}).get("roles", {}).get(role) or {}).get("terminal")
        if terminal is None:
            return f"the {role} of {task_id} runs in no terminal"
        shown = yield {"op": "show", "terminal": terminal}
        return None if shown.get("ok") else self.refusal(shown)


def main(argv, script):
    # The process that runs a role in the background is this program too (`harness.background`).
    background_lib.SCRIPT = script
    if argv[1:2] == ["background-run"] and len(argv) == 5:
        store = Store()
        return background_lib.run(store, argv[2], argv[3], argv[4], tasks_lib.prompt_for,
                                  lambda: tasks_lib.serve_starts(store))
    send_lock = threading.Lock()

    def send(message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with send_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    panel = Panel(send)
    lines = queue.Queue()

    def read_stdin():
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8", errors="replace")
            if line.strip():
                lines.put(line)
        lines.put(None)

    threading.Thread(target=read_stdin, daemon=True).start()
    next_tick = time.monotonic()
    try:
        while True:
            try:
                line = lines.get(timeout=max(0.0, next_tick - time.monotonic()))
            except queue.Empty:
                line = ""
            if line is None:
                return 0
            if line:
                try:
                    panel.handle(json.loads(line))
                except ValueError:
                    send({"type": "error", "error": "invalid window message"})
            if time.monotonic() >= next_tick:
                panel.tick()
                next_tick = time.monotonic() + TICK_S
    except BrokenPipeError:
        return 0
