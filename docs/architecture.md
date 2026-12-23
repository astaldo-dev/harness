# Architecture

## State

All state is in one folder: `$HARNESS_STATE`, else
`$XDG_STATE_HOME/panesmith-harness`, else `~/.local/state/panesmith-harness`.

- `leads/<lead>.json`: `id`, `name`, `dir` (the folder the lead works in),
  `agent` (the agent it and its tasks run in, `null` for the default one),
  `created` and `session`, the agent session of the lead.
- `tasks/<task>/task.json`: `id`, `title`, `lead`, `phase`, `repo` (the
  folder it works in, a git repository or not), `base`, `branch`,
  `worktree`, `snapshot` (the snapshot of a folder that is no repository),
  `note`, `needs_owner`, `created`, `updated`,
  `done_at` (when it went to `done`; a task done before the harness
  recorded it counts its `updated`), `iteration` (the worker's turn, from
  1), `request` and `note_from` (what the iteration is to do and who asked
  for it: `reviewer` or `owner`), `approved` (its reviewer approved it in
  `delivery`), `rounds` (each time the reviewer sent it back: `iteration`,
  the one it checked, `note`, what to fix, `verdict` and `why`), `series`
  (how many iterations the worker had in this series),
  `reopened` (a done task opened again, until it moves on) and
  `sessions`, the agent session of each role (`worker`, `reviewer`) that
  runs or ran last on it, and `start`, the role asked to be started on it
  from inside a sandbox, until the harness outside starts it.
- `tasks/<task>/spec.md`: what the task is to do.
- `tasks/<task>/<role>.jsonl`: the events of the role's last run in the
  background in Codex CLI, and `<role>.err`, what the process that ran it
  said.
- `notes/<note>.json`: a note of the owner (`note-<8 hex digits>`): `id`,
  `title` (1 to 200 characters), `body` (at most 20 000), `color` (`yellow`,
  `pink`, `blue`, `green`, `purple` or `orange`), `state`, `created`,
  `updated`, and once sent `lead`, `extra`, `sent` and, when resolved,
  `result`.
- `worktrees/<task>`: the worktree of a task, on branch `harness/<task>`.
- `snapshots/<task>`: a git folder (bare, mode 700) with the folder of a
  task that is no git repository as it was when the task started, while
  the task is open.
- `waits/<lead>.lock`: locked (shared) by `harness note wait` while it waits
  for the lead's notes; the lock ends with its process, however it ends.
- `running/<lead or task>.<role>.lock`: locked (shared) by the harness
  while it runs that role in Codex CLI; the lock ends with its process.
- `settings.json`: the settings of the whole harness: `done_days`, how many
  days (1 to 3650) a done task still shows in the control panel and the
  cockpits, or `null` for all of them; 30 without the file.

`harness lead remove <lead> [--tasks keep|delete]` (or the control panel)
removes a lead: its tasks stay with `lead: null`, or their folders in
`tasks/` go too, which is refused while one is in `working` or `delivery`.
Worktrees, branches, running sessions and the lead's layout stay.

Removing a lead also puts its notes that are not resolved back to `draft`,
sent to no one.

A session is `{"role", "agent", "pid"}`, or in the background `{"role",
"agent", "session", "background"}`; one the harness runs in Codex CLI also
has its `mark` (the lock above), what the hooks noted (`session`,
`transcript`, `turn`) and, in the background, its `log` and `run`. Nothing
more: the harness keeps no metrics, durations or token counts.

Every write holds a lock on the folder (`flock` on `.lock`) and replaces
its file atomically, so the windows, the agents and the owner can use the
state at the same time.

## Phases

| From | To |
|---|---|
| `spec` | `working`, `done` |
| `working` | `delivery`, `spec`, `done` |
| `delivery` | `working`, `done` |
| `done` | nothing; `harness task reopen` |

A change of phase clears `needs_owner` and `approved`; `harness task ask`
sets `needs_owner` with the question in `note`. The move to `done` records
`done_at`. A task saved in `review`, the old name of `delivery`, reads as
`delivery` and is saved so at its next write; `harness task phase <task>
review` is `delivery`.

**Delivery.** The move to `delivery` starts the reviewer. It sends the task
back (`phase working --note --verdict --why`, `note_from: reviewer`) or
approves it:
`harness task approve <task> [--note]` keeps it in `delivery` with
`approved` and `needs_owner` and the note "Reviewed: ... Done, or another
iteration?". Then the owner decides: `phase done`, or another iteration
with `phase working --note` (`note_from: owner`), from the lead or the
control panel. A worker or a reviewer (`HARNESS_TASK` in its environment)
cannot run `phase done` nor `reopen`.

**Iterations.** The first move to `working` sets `iteration` 1; each move
from `delivery` back to `working`, and each `reopen`, adds one. The first
message of the worker says which iteration it is, whether it fixes the
reviewer's findings or does what the owner asked, and that the spec stays
and what is done is kept. The reviewer's says the iteration and what it
was to do. Both list the rounds before (`rounds`).

**Rounds.** A reviewer sends a task back only with what to fix, a verdict
(`converges` or `circles`) and why; without one of them the command is
refused and says what is missing (`tasks.need_verdict`). The lead and the
owner give none. Each round is kept in `rounds`. With `converges` the
worker starts. With `circles`, or when the worker had `MAX_ITERATIONS` (5,
`harness/store.py`) iterations in the series, it does not: the task stays
in `delivery` in the same iteration, not approved, with `needs_owner` and
a `note` of why it stopped and what is still to fix (`store.stopped`), and
its reviewer cannot send it back again. A series starts when the lead or
the owner sends the task to `working` from another phase or reopens it;
each round after which the worker starts adds one to `series`. An answer
to a question in `working` starts no series. A task saved before the
harness counted them has no `rounds` and is in the first iteration of its
series.

**Reopen.** `harness task reopen <task> --note <text> [--base <branch>]`
takes a done task back to `working` (`done_at` goes) and starts its
worker. Its worktree and branch go on when they are there; a worktree
removed meanwhile is made again on the branch; a removed branch is made
anew from `--base`, else from the task's `base` while it is there, else
the command asks for `--base`. A new base is saved on the task. `phase
working` on a done task is refused with the advice to reopen it.

**A folder that is no git repository.** `repo` of a task is any folder.
When it is not in the work tree of a git repository, the task gets neither
a worktree nor a branch: its worker changes the files where they are and
commits nothing. Before the worker first starts (and again at `reopen`)
the harness keeps the folder as it is in `snapshots/<task>`, a bare git
folder in the state made anew each time, with every file git's rules of
the folder (`.gitignore`) take; the folder itself gets nothing. `harness
task diff <task>` tells what changed since, new and removed files too,
and the reviewer's first message names that command (for a task on a
branch it prints `git diff <base>...<branch>`). The snapshot's own
configuration is written anew before each use and neither hooks nor a
file system monitor run, so what a role in a sandbox left there does not
run outside it. The move to `done` removes the snapshot; `snapshot` stays
on the task, which so keeps working in place even when its folder becomes
a repository. Since such tasks share the files themselves, only one is
open (`working` or `delivery`) in a folder, or in one around or inside
it: `phase working` from `spec`, `reopen` and `run worker` are refused
while another one is, with its name. A repository inside such a folder is
in the snapshot only as the commit it is on.

## Done tasks

A done task stays in the state. The windows show the tasks of
`shown_tasks` (`harness/store.py`): every task not done, and the done ones
done within the last `done_days` days. The control panel sets the window
in the head of its `Done` column (`set_done_days`), `harness settings
done-days <n|all>` on the command line; `harness settings` shows it. A
cockpit reads it at its next refresh. `harness status` and `harness task
list` show every task.

## Notes

A note goes `draft` -> `waiting` (sent: `harness note send`) -> `delivered`
(the lead has it: `harness note inbox` or `harness note wait`) -> `resolved`
(`harness note done`, with a short `result`). A note sent before can be
sent again, to the same lead or another: it is `waiting` anew. A note is
removed in any state.

Panesmith types only into a terminal whose shell waits, never into a running
agent, so a lead gets its notes so:

- A lead that runs in Claude Code keeps `harness note wait "$HARNESS_LEAD"`
  running in the background (its first message says so). It looks every
  2 s; when a note waits, it delivers it, prints it and ends, which wakes
  the agent up.
- A lead that runs in Codex CLI runs no such wait (it would hold its turn):
  the Stop hook tells it of the notes that wait when it ends a turn, and
  never asks it to start the wait. One that sits idle is told by the
  harness that stays with it (`harness run lead`, see Roles and agents):
  every 2 s it looks whether notes wait while the lead's turn is over, and
  then leaves the session a message, `codex queue --thread <session>
  --message "<n> notes from the owner wait for you: run harness note inbox
  <lead>."`, which the session in its terminal takes and starts a turn
  with (Codex CLI 0.177.4). It tells once of the notes that wait and again
  when another comes; a telling that failed is tried again after 30 s. It
  knows the session and its turns from the hooks, so a lead whose hooks the
  owner did not trust gets its notes only when it starts.
- So that a lead does not forget to start it again, the plugin has a
  **Stop hook**: when an agent ends its turn it runs
  `harness note check-stop` (hidden). In a lead (`HARNESS_LEAD` set,
  `HARNESS_TASK` not) it holds the agent once with what to do: when notes
  wait for it (read only, they stay `waiting`), run `harness note inbox` and
  keep the wait running; else, when no `harness note wait` holds the lead's
  `waits/<lead>.lock`, start it in the background. It never holds an agent
  twice in a row (`stop_hook_active`), says nothing anywhere else (the
  plugin is the user's, so the hook runs in every session of the agent)
  and never fails: whatever goes wrong, it ends with 0 and says nothing
  (in Codex CLI `{}`, which its Stop hook is to answer with).
- A lead that does not run is started by Notes: `harness run lead <lead>` in
  its terminal (named by the lead's id) while only a shell waits there, else
  in a new terminal of that name in the lead's folder. Its first message
  says how many notes wait (`harness note inbox "$HARNESS_LEAD"`).

**A lead started again goes on in its session.** `harness run lead <lead>`
(the cockpit's **Resume lead**, Notes, the control panel) does not begin a
new conversation while the lead's agent still keeps the one it had
(`agents.session_to_resume`): the session recorded for the lead, in the
agent the lead runs in, whose transcript (Claude Code) or rollout (Codex
CLI) is there. Claude Code gets the id of a lead's session from the
harness (`claude --session-id <uuid>`), which records it, and goes on with
`claude --agent harness:lead --resume <uuid>`; Codex CLI names its session
itself, its hook tells the harness, and it goes on with `codex resume
<session>` with the sandbox and the role a new one gets. The role is given
again, so a resumed lead has it as it is now. Its first message then says
that it was resumed, that what it ran in the background ended, and how its
notes reach it. Without such a session (a lead never started, one started
before the harness recorded its session, a transcript removed) a new
session starts; `harness run lead <lead> --new` asks for one. The state of
the cockpit says which it will be (`resumable`).
- When it cannot start (another program runs in its terminal, Panesmith
  refuses), the note stays `waiting` and Notes shows why; the lead gets it
  when it starts next.

Notes knows whether a lead runs as the panel and the cockpit do: its
recorded session, a live process, the terminal it runs under.

## Roles and agents

A lead has its agent (`agent` of the lead: `claude` or `codex`; without one
`$HARNESS_AGENT`, else `claude`), and its tasks run in the same one. The
control panel asks Panesmith which agents the user connected and which have
the plugin of the harness (`agents`), and lets the owner choose the agent
of a new lead only among more than one; with one, the lead runs in it.

`harness run <role> <lead or task>` moves into the lead's folder or the
task's worktree, sets `HARNESS_LEAD` and `HARNESS_TASK` and starts the
agent. An adapter (`harness/agents.py`) has:

- `plugin_files(version)`: the plugin of the harness in the agent's form,
  which `dev/agents.py` writes into `agents/<agent>/`;
- `command(role, prompt, roots)`: the command line that starts a role in a
  terminal (the lead);
- what starts a role in the background (workers and reviewers) and
  `attach(session)`, which shows it.

**Claude Code:** the roles become the agents `lead`, `worker` and
`reviewer` of the plugin `harness` in the local marketplace
`panesmith-harness`; a role with `writes: no` gets
`disallowedTools: Edit, Write, NotebookEdit`. A role starts as
`claude --agent harness:<role> "<first message>"`, and `harness run`
replaces itself with it (`exec`): the process of the terminal is the
agent's, so its pid finds the agent's session. A worker or reviewer starts
as `claude --bg --name <role>-<task> --agent harness:<role> --permission-mode auto
"<first message>"`, which `harness task phase` runs when the task moves to
`working` or `delivery` (`harness/tasks.py`, `harness/background.py`). What keeps one from
starting becomes a question on the task for the lead.

**Codex CLI** has no way to start a session as a named agent, keeps no
background sessions, and runs what its session runs in a sandbox. So the
harness reads the role itself and stays the parent of the session:

- A role starts as `codex --sandbox workspace-write --add-dir <state> -c
  developer_instructions=<the role> "<first message>"`: the role is the
  developer instructions of the session, and the state of the harness a
  folder it may write (Codex refuses more folders to a session that only
  reads, which is what a folder it does not trust yet gets). `harness run`
  stays as its parent (`cli.supervise`) and holds a mark while it runs
  (`running/<lead>.lead.lock`). What the lead asks before is the owner's
  own setting of Codex, and Codex asks once whether it trusts the folder
  (a worktree counts with its repository).
- A worker or reviewer runs as `codex exec --json --sandbox workspace-write
  -c approval_policy="never" --add-dir <state> ...`, to the end of its turn,
  by a process of the harness that
  stays with it (`background.run`, the hidden `harness background-run`,
  started on its own). It keeps the events of the session
  (`tasks/<task>/<role>.jsonl`), notes the session it names
  (`thread.started`) and holds the mark `running/<task>.<role>.lock`. A role
  that ends with an error, or ends its turn and leaves its task where it
  was, becomes a question on the task for the owner.
- A command a role runs is in its sandbox (`HARNESS_INSIDE` is set), where
  neither an agent starts nor a worktree is made. `harness task phase` there
  only moves the task and asks for the start (`start` of the task);
  `tasks.serve_starts` makes the worktree and starts the role.
- The sandbox keeps git's own folder read-only, also the one of a worktree
  and whatever folders are added to it (Codex CLI 0.177.4), so a worker in
  Codex does not commit (its first message says so). Whoever starts the
  reviewer commits first what the worker left in the task's folder, to the
  branch it is on, with the task's title as the message
  (`tasks.commit_work`); a commit git refuses becomes a question on the
  task. It is run,
  every 2 s, by each harness that stays with a role and by the control
  panel.
- `harness attach <task>` shows what a role does while it works (from its
  events), and opens its session (`codex resume <session>`) once its turn
  ended.
- The plugin (`agents/codex/`, a marketplace in
  `.agents/plugins/marketplace.json`) has three hooks, each
  `harness hook <event>` (hidden), which note on the session of the role
  (`HARNESS_ROLE`) what the windows show: `SessionStart` its id and
  transcript, `UserPromptSubmit` that it works, `Stop` that its turn ended.
  The Stop hook also holds a lead while notes wait for it (see Notes).
  Codex runs the hooks of a plugin once the owner trusted them (`/hooks`);
  without them a lead shows as idle while it runs.
- The subagents of a session come from what Codex keeps of it
  (`harness/sessions.py`): each thread is a rollout,
  `$CODEX_HOME/sessions/<year>/<month>/<day>/rollout-<time>-<thread>.jsonl`
  (`~/.codex` without `CODEX_HOME`), whose first line names its session,
  the thread that spawned it and the task it was spawned as, and whose
  `task_started`, `task_complete` and `turn_aborted` events say whether it
  works. The cockpit shows the threads of the session's id, each under the
  one that spawned it, running while the session runs and their last such
  event is `task_started`. A lead in a terminal has its id from the
  `SessionStart` hook, so its subagents show once the owner trusted the
  hooks; a role in the background names its session itself. The hooks run
  only for the session's own thread, not for its subagents.

The plugin's version is `VERSION` and a fingerprint of all else it holds
(`0.1.0+<12 hex digits>`): a changed role, or a hook that calls another
`harness`, is a new version. Panesmith adds the plugin to the agents the
user connected, with each agent's own command and never with code of the
harness: for Claude Code `claude plugin marketplace add <folder>` (a
marketplace that is there counts as done), `claude plugin marketplace
update panesmith-harness`, `claude plugin install harness@panesmith-harness
--scope user` and `claude plugin update harness@panesmith-harness --scope
user`; for Codex CLI `codex plugin marketplace add <folder>` and `codex
plugin add harness@panesmith-harness`, which takes the version in the
folder now (Codex CLI 0.177.4 keeps one copy,
`~/.codex/plugins/cache/panesmith-harness/harness/<version>`). Claude Code keeps a copy of each version it
installed in `~/.claude/plugins/cache` and replaces it only for a new
version, hence the fingerprint and the update (Claude Code 2.1.339 reads a
plugin of a local marketplace from its folder instead). A session reads its
role when it starts: after an update of the harness end the leads that run
and start them again; they go on in their sessions with the new role.

The backend of the control panel starts roles too, and runs as a copy
without `roles/` beside it: `dev/bundle.py` puts the roles into it as
texts, and the process that stays with a role it starts is the backend
itself (`backend.py background-run ...`).

## In Panesmith

Panesmith downloads the harness, installs its apps and layouts and puts
`bin/` on the `PATH` of its terminals. The control panel shows the tasks
by phase in four columns (`Spec`, `Working`, `Delivery`, `Done`, the latest
done first); a card in `Delivery` says whether its reviewer still checks it
or approved it, and an approved one offers `Done` (`task_done`) and
`Another iteration` (`task_iterate` with what to do, which starts the
worker as `phase working --note` does). A card shows the task's `note`, but
not what the reviewer found: neither the note of its approval nor what it
sent back to fix (`noteOf` in `apps/panel/index.html`); a question for the
owner, and why a task was stopped, always show. A click on a card (`open_task`)
shows the layout of the task's lead, or opens it anew when it was closed;
**Leads** in the head opens one (`open_lead`) or removes it. A lead's layout
is its terminal, where the owner talks to the lead (`harness run lead`),
and its cockpit: its agents, files and git. Under the columns, Events shows
what the backend noted in the last 30 minutes (`Events` in
`src/panel/main.py`): every action that failed, also a task whose lead was
removed and so has no layout, and what changed between two states of the
tasks and leads. They live as long as the window's backend.
A new task's folder is in Files at once and its `spec.md` opens there.
The cockpit shows its lead's done tasks within the window too, muted and
without sessions; their folders are not in Files.
Notes, a window of its own, is the board of the owner's notes for the leads;
it shows the resolved ones too until the owner hides them. The layout the
harness starts with (`layouts/harness.json`, Control panel) has the panel on
the left and Notes on the right, three to one.

Each window's backend runs as long as its window and builds its state
anew every 2 s, counted from the end of the last one. What it reads costs
the same however long the user has worked with the agents: Claude Code
keeps every session it ever had in `~/.claude/projects/<project>/`, so the
transcript of a session is looked up in an index of those folders
(`sessions.Transcripts`) that lists a folder again only when its time
changed, and looks at them at most once a second; whether a lead goes on
in its session asks it for a fresh answer. Only the cockpit reads the
subagents and workflows of a session; the control panel and Notes do not
show them and do not read them. `ps` is asked only when a running session
is to be matched to a terminal.

The state of a session in Claude Code is what its registry says
(`sessions.session_state`): `waitingFor` is `waiting`, `busy` `working`.
`shell`, a turn that ended while commands of the session go on in the
background, is `working` too for a worker and a reviewer, as the session goes
on by itself once they end; for a lead it is `idle`, because a lead always
has `harness note wait` in the background.
