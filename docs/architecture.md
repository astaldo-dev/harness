# Architecture

## State

All state is in one folder: `$HARNESS_STATE`, else
`$XDG_STATE_HOME/panesmith-harness`, else `~/.local/state/panesmith-harness`.

- `leads/<lead>.json`: `id`, `name`, `dir` (the folder the lead works in),
  `created` and `session`, the agent session of the lead.
- `tasks/<task>/task.json`: `id`, `title`, `lead`, `phase`, `repo`, `base`,
  `branch`, `worktree`, `note`, `needs_owner`, `created`, `updated`,
  `done_at` (when it went to `done`; a task done before the harness
  recorded it counts its `updated`) and `sessions`, the agent session of
  each role (`worker`, `reviewer`) that runs or ran last on it.
- `tasks/<task>/spec.md`: what the task is to do.
- `worktrees/<task>`: the worktree of a task, on branch `harness/<task>`.
- `agents/<agent>`: what `harness agent install` wrote for an agent.
- `settings.json`: the settings of the whole harness: `done_days`, how many
  days (1 to 3650) a done task still shows in the control panel and the
  cockpits, or `null` for all of them; 30 without the file.

`harness lead remove <lead> [--tasks keep|delete]` (or the control panel)
removes a lead: its tasks stay with `lead: null`, or their folders in
`tasks/` go too, which is refused while one is in `working` or `review`.
Worktrees, branches, running sessions and the lead's layout stay.

A session is `{"role", "agent", "pid"}` and nothing more. The harness keeps
no metrics, durations or token counts.

Every write holds a lock on the folder (`flock` on `.lock`) and replaces
its file atomically, so the windows, the agents and the owner can use the
state at the same time.

## Phases

| From | To |
|---|---|
| `spec` | `working`, `done` |
| `working` | `review`, `spec`, `done` |
| `review` | `working`, `done` |
| `done` | nothing |

A change of phase clears `needs_owner`; `harness task ask` sets it with
the question in `note`. The move to `done` records `done_at`.

## Done tasks

A done task stays in the state. The windows show the tasks of
`shown_tasks` (`harness/store.py`): every task not done, and the done ones
done within the last `done_days` days. The control panel sets the window
in the head of its `Done` column (`set_done_days`), `harness settings
done-days <n|all>` on the command line; `harness settings` shows it. A
cockpit reads it at its next refresh. `harness status` and `harness task
list` show every task.

## Roles and agents

`harness run <role> <lead or task>` records the session, moves into the
lead's folder or the task's worktree, sets `HARNESS_LEAD` and
`HARNESS_TASK` and replaces itself with the agent (`exec`). The process of
the terminal is then the agent's, so its pid finds the agent's session.

The agent is `$HARNESS_AGENT`, else `claude`. An adapter
(`harness/agents.py`) has:

- `install_files(target, version)`: the roles in the agent's format;
- `install_commands(target)` and `uninstall_commands()`: what registers
  them with the agent;
- `command(role, prompt)`: the command line that starts a role in a
  terminal (the lead);
- `background(role, prompt, name)`, `started(output)` and `attach(session)`:
  a role in the agent's background sessions (workers and reviewers).

**Claude Code:** the roles become the agents `lead`, `worker` and
`reviewer` of the plugin `harness` in the local marketplace
`panesmith-harness`; a role with `writes: no` gets
`disallowedTools: Edit, Write, NotebookEdit`. A role starts as
`claude --agent harness:<role> "<first message>"`; a worker or reviewer as
`claude --bg --name <role>-<task> --agent harness:<role> --permission-mode auto
"<first message>"`, which `harness task phase` runs when the task moves to
`working` or `review` (`harness/background.py`). What keeps one from
starting becomes a question on the task for the lead.

## In Panesmith

Panesmith downloads the harness, installs its apps and layouts and puts
`bin/` on the `PATH` of its terminals. The control panel shows the tasks
by phase in four columns (`Spec`, `Working`, `Review`, `Done`, the latest
done first) and opens a lead's layout: its terminal, where the owner talks to
the lead (`harness run lead`), and its cockpit: its agents, files and git.
A new task's folder is in Files at once and its `spec.md` opens there.
The cockpit shows its lead's done tasks within the window too, muted and
without sessions; their folders are not in Files.
