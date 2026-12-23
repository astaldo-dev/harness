# Panesmith harness

The harness of [Panesmith](https://astaldo.dev): a way of working with
coding agents in which a **lead** plans with you, **workers** do one task
each, in a worktree of its own, a **reviewer** checks every change, and
a task is done when you say so. You see all of it in Panesmith: the control panel of
the tasks, the cockpit of each lead with its agents, files and git, the
notes you send the leads, and the terminals the agents run in.

The harness runs only in Panesmith. Panesmith installs it and keeps it up
to date in **Settings → Harness**; there you can also stop following this
repository and make the harness your own.

## Roles

| Role | What it does |
|---|---|
| `lead` | Plans the work with you, writes a spec for each task, follows the tasks. Writes no code. |
| `worker` | Does one task in its folder as its spec says, then hands it to delivery. |
| `reviewer` | Checks the change against the spec; sends it back or approves it for you. Changes no files. |

The roles in `roles/` are a starting point, not a method: each ends with
**Make it yours**, the place for your own rules.

## Tasks

You talk only to the lead. It writes a spec for each task with you; when you
agree, it moves the task to `working`, and the worker starts by itself in the
background, in a worktree of its own. When the worker is done, the reviewer
starts by itself too. `harness attach <task>` shows one of them in a terminal.

The folder of a task need not be a git repository. In one, each task has a
worktree and a branch of its own, so tasks run side by side and nothing
touches your files until you merge. In any other folder the worker changes
the files where they are: only one task is open there at a time, and the
reviewer sees what changed since the task started (`harness task diff`),
from a snapshot the harness keeps outside your folder while the task is open.

A task goes `spec` → `working` → `delivery` → `done`. In `delivery` the
reviewer checks it: it sends it back to `working` with what to fix, or
approves it (`harness task approve`). An approved task waits for you (⚑):
close it (`Done` in the control panel, or tell the lead), or ask for
another iteration (`Another iteration`, with what to do), which its worker
does in the same worktree and on the same branch before the reviewer
checks it again. Only you close a task; a done one comes back as a new
iteration with `harness task reopen`. Anyone may ask you a question
(`harness task ask`), which marks the task until it moves on. The harness
keeps no metrics: a task is its title, phase, note, iteration, branch and
worktree, what its reviewer sent back, and the agent session of each role
that runs on it.

Each time the reviewer sends a task back it says whether the work comes
closer to the spec (`converges`) or goes in circles (`circles`), and why.
When it goes in circles, or after five iterations of the worker, the
worker does not start again: the task stays in `delivery`, not approved,
and waits for its lead (⚑) with why and what is still to fix. The lead
makes the spec clear, with you where you decide, and sends the task to
`working`, which starts a new series of five. `harness task show` has every
round; a new worker or reviewer gets them in its first message.

The control panel has a column for each phase, `Done` too. A done task
shows there and in its lead's cockpit for 30 days; the head of the `Done`
column (or `harness settings done-days <n|all>`) sets how long, for the
panel and every cockpit. Tasks are never deleted: `harness status` and
`harness task list` show all of them.

A click on a task in the control panel shows the layout of its lead, with
the lead's terminal and cockpit; **Leads** in its head opens or removes a
lead. Under the columns, **Events** says what happened in the last 30
minutes: what failed (a task whose lead was removed has no layout to show,
Panesmith did not answer) and what changed on the tasks (a task moved on,
its reviewer approved it, it asks you, a worker or a reviewer started or
ended).

```
harness lead new "Billing" --dir ~/code/billing
harness task new "Retry failed charges" --lead <lead> --repo ~/code/billing
harness task phase <task> working  # its worker starts in the background
harness attach <task>              # its worker's session in this terminal
harness task phase <task> done     # approved and you agree: it is done
harness task phase <task> working --note "Also log the retries"  # another iteration
harness task reopen <task> --note "Retry twice, not once"         # a done task again
harness status
harness settings done-days 7       # done tasks show for 7 days (all: every one)
harness lead remove <lead> --tasks keep  # or delete: its tasks go too
```

## Notes

The **Notes** window is a board of notes you stick for yourself: a title, a
body and a color each. Send one to a lead, with an extra description if you
like, and the lead takes it as your request: it goes through it with you and
makes tasks of it. The note stays on the board and shows where it is:
*Draft*, *Waiting for* the lead, *With* the lead, *Resolved by* the lead.

A lead that runs waits for its notes in the background
(`harness note wait`), so a note wakes it up; a hook reminds it when it ends
a turn without that wait running, or with notes waiting. A lead that does not run is
started in its terminal (or a new one in its folder) and gets the note
first thing. Removing a lead puts its notes back as drafts.

```
harness note new "Retry failed charges" --body "Twice, a day apart" --color pink
harness note send <note> --lead <lead> --extra "Ask about CHF first"
harness note list [--lead <lead>]
harness note inbox <lead>          # what waits for the lead, now delivered
harness note done <note> --result "Two tasks"
```

## Agents

The roles are plain Markdown, the same for every agent; an adapter in
`harness/agents.py` turns them into what its agent reads and starts a role.
A lead runs in one agent, and its tasks in the same one. The harness
supports two:

- **Claude Code**: the roles are the agents of a plugin
  (`harness@panesmith-harness`, in `agents/claude/`), with a hook that keeps
  a lead waiting for its notes. Workers and reviewers are its background
  sessions.
- **Codex CLI**: a session gets its role when the harness starts it, and the
  harness stays with it for as long as it works. The plugin
  (`agents/codex/`) brings hooks that tell the harness what the session does
  and tell a lead of the notes that wait for it; Codex runs the hooks of a
  plugin only once you trusted them (`/hooks` in Codex). Workers and
  reviewers run in Codex's sandbox: they write in the task's worktree and
  the state of the harness, and ask nobody. The sandbox keeps git's folder
  read-only, so a worker does not commit: the harness commits its work to
  the task's branch when the task is handed over. A lead in Codex gets its
  notes when it starts, ends a turn or sits idle: the harness that stays
  with it then leaves its session a message, which starts a turn. The cockpit
  shows the subagents a session spawned (those of a lead once you trusted
  the hooks).

`agents` in `panesmith-harness.json` names the plugin of each agent, and
Panesmith adds it to the agents the user connected when it installs or
updates the harness, with the agent's own command. When more than one of
them has it, **New lead** in the control panel asks which one the lead runs
in (`harness lead new --agent claude|codex`); with one, the lead runs in it.

`agents/` is written from `roles/` and `VERSION` by `python3 dev/agents.py`;
after you change a role, run it and `python3 dev/bundle.py`, and Install
again in Panesmith. End the leads that run and start them again: an agent
reads a role when it starts, and a lead goes on in the session it had. The plugin's version carries a fingerprint of what it holds,
so each install takes it as it is now, even when `VERSION` is the same.

## Needs

- Python 3.9 or newer (the one of macOS will do) and git, on Linux or macOS.
- Panesmith, and the agent you work with.

## Layout

- `panesmith-harness.json`: what Panesmith installs: the apps and the layout.
- `layouts/harness.json`: the layout it starts with, Control panel: the panel on the left, Notes on the right (3 : 1).
- `apps/panel`: the control panel: the tasks of all leads by phase (Spec, Working, Review, Done, the done ones within
  the window it sets); a click on a task opens its lead's layout, **Leads** opens or removes a lead, and **Events**
  says what failed and what changed in the last 30 minutes. **New lead** asks for the lead's name (up to 24 characters, as
  it names the lead's layout; `harness lead new` has the same limit) and for the folder it works in; the form starts empty each time, so a lead never
  gets the folder of the one made before it.
- `apps/cockpit`: the cockpit of a lead, with a button that starts the lead again (in a terminal of its layout
  where only a shell waits, else in a new one) or shows it while it runs: its agents graph (the lead's lane, then a box per open task with the sessions
  of its roles inside it, then a box per task done within the window; blue works, green is approved or done, red is blocked), Files (with each task's folder and its spec from the start) and Git. Their `backend.py` is written by `python3 dev/bundle.py` from `harness/` and `src/`.
- `apps/notes`: Notes, the owner's notes for the leads; sending one to a lead that does not run starts it.
- `agents/`: the plugin of the harness for each agent, written by `python3 dev/agents.py`.
- `bin/harness`: the command line.
- `harness/`: its code: the state (`store.py`), the agents (`agents.py`),
  the roles in the background (`background.py`), the commands (`cli.py`).
- `roles/`: the lead, the worker and the reviewer.
- `docs/architecture.md`: how it fits together.
- `tests/`: `python3 -m unittest discover -s tests` and `node --test tests/*.test.mjs`.

## License

MIT, so you can fork the harness and change it.
