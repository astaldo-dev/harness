"""What moves a task on: its worktree, the first message of each role, the move to a phase that starts the role of
that phase in the background, and opening a done task again. The command line and the Control panel both use it.

A task in `working` has its worker, one in `delivery` its reviewer (`harness.background`). The reviewer sends the task
back to `working` or approves it; then only the owner closes it (`done`) or asks for another iteration. A worker or a
reviewer runs with `HARNESS_TASK` in its environment: what only the owner decides (closing a task, opening a done one
again) is refused there.

A role that runs in a sandbox (Codex CLI) may neither make a worktree nor start an agent nor commit: there `move`
only moves the task and asks for the start, and `serve_starts`, run by the harness outside, makes the worktree,
commits the work of the worker (`commit_work`) and starts the role.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from harness import agents, background
from harness.store import HarnessError, Store, check_note, iteration_of, phase_name

# The role that runs on a task in each phase.
ROLE_OF_PHASE = {"working": "worker", "delivery": "reviewer"}


def in_task() -> str | None:
    """The task this process works on as its worker or reviewer (`HARNESS_TASK`), else `None` (the lead, the owner)."""
    return os.environ.get("HARNESS_TASK") or None


def note_from() -> str:
    """Who sends a task back to `working` from here: a reviewer runs in a task, the owner (or their lead) does not."""
    return "reviewer" if in_task() else "owner"


def refuse_in_task(what: str, instead: str) -> None:
    if in_task():
        raise HarnessError(f"a worker or a reviewer does not {what}: {instead}")


def run_git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def git(repo: str, *args: str) -> str:
    done = run_git(repo, *args)
    if done.returncode != 0:
        raise HarnessError(f"git {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def has_ref(repo: str, ref: str) -> bool:
    """Whether `ref` (a branch, a tag, a commit) names a commit in `repo`."""
    return run_git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0


def make_worktree(store: Store, task_id: str, base: str | None) -> dict:
    """A branch `harness/<task>` from `base` (else the repository's branch) in a worktree of its own."""
    task = store.task(task_id)
    if task.get("worktree") and Path(task["worktree"]).is_dir():
        return task
    repo = task.get("repo")
    if not repo:
        raise HarnessError(f"task {task_id} has no repository; give it one with harness task new --repo")
    base = base or task.get("base") or git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = f"harness/{task_id}"
    folder = store.root / "worktrees" / task_id
    folder.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", branch, str(folder), base)

    def change(record: dict) -> None:
        record.update({"base": base, "branch": branch, "worktree": str(folder)})

    return store.update_task(task_id, change)


def iteration_text(task: dict) -> str:
    """What the first message of a worker says of its iteration: nothing in the first one."""
    number = iteration_of(task)
    request = task.get("request")
    keep = (" The spec stays as it is; build on what is already done on the branch, do not throw it away.")
    if task.get("reopened"):
        return (f" The task was done and is reopened: this is iteration {number}."
                + (f" The owner wants: {request}" if request else "") + keep)
    if number > 1:
        if task.get("note_from") == "reviewer":
            what = "the reviewer's findings to fix"
        else:
            what = "a new request of the owner"
        return f" This is iteration {number}, with {what}" + (f": {request}" if request else ".") + keep
    return ""


def prompt_for(store: Store, role: str, ref: str) -> tuple[str | None, str, dict]:
    """The first message of `role` on lead or task `ref`, the folder it runs in and its environment."""
    if role == "lead":
        lead = store.lead(ref)
        folder = lead.get("dir") or os.getcwd()
        text = f"You lead {lead['name']} (lead {lead['id']}). `harness status` shows its tasks."
        text += " " + agents.of_lead(lead).notes
        waiting = sum(1 for note in store.notes(ref) if note.get("state") == "waiting")
        open_notes = sum(1 for note in store.notes(ref) if note.get("state") == "delivered")
        if waiting:
            text += (f" {waiting} note{'s' if waiting > 1 else ''} from the owner wait{'' if waiting > 1 else 's'}"
                     ' for you: `harness note inbox "$HARNESS_LEAD"` shows them.')
        if open_notes:
            text += (f" {open_notes} note{'s' if open_notes > 1 else ''} you got before {'are' if open_notes > 1 else 'is'}"
                     ' not resolved yet: `harness note list --lead "$HARNESS_LEAD"`.')
        return text, folder, {"HARNESS_LEAD": lead["id"]}
    task = store.task(ref)
    spec = store.task_dir(ref) / "spec.md"
    folder = task.get("worktree") or task.get("repo")
    if not folder or not Path(folder).is_dir():
        raise HarnessError(f"task {ref} has no worktree yet: harness task worktree {ref}")
    number = iteration_of(task)
    request = task.get("request")
    note = task.get("note")
    if role == "worker":
        text = (
            f"Work on task {ref}: {task['title']}. The spec is {spec}. Work in {folder}"
            + (f" on branch {task['branch']}" if task.get("branch") else "")
            + f". When it is done, run `harness task phase {ref} delivery`."
            + iteration_text(task)
        )
        if not agents.of_task(store, task).commits:
            text += (" Do not commit: your sandbox keeps git's folder read-only. The harness commits what is in "
                     "your folder to the branch when you hand the task over.")
        if note and note != request:
            text += f" The lead's answer: {note}"
    else:
        change = f"git -C {folder} diff {task.get('base') or 'HEAD'}...{task.get('branch') or 'HEAD'}"
        text = f"Review task {ref}: {task['title']}. The spec is {spec}. The change is `{change}`."
        if number > 1:
            asked = "the owner asked for" if task.get("note_from") != "reviewer" else "the reviewer sent back to fix"
            text += f" This is iteration {number}" + (f"; what {asked}: {request}" if request else "") + "."
        text += (f" Send it back with `harness task phase {ref} working --note ...`; when it meets the spec, approve"
                 f" it with `harness task approve {ref} --note ...`, never `done`: the owner closes it.")
        if note and note != request:
            text += f" Last note: {note}"
    return text, folder, {"HARNESS_TASK": ref, **({"HARNESS_LEAD": task["lead"]} if task.get("lead") else {})}


def start_role(store: Store, task_id: str) -> str | None:
    """Starts the role of the task's phase in the background (`harness.background`): its session, or `None` when
    nothing starts (no role in that phase, or `HARNESS_NO_AUTOSTART`) or it was only asked for (from inside a
    sandbox). Before a reviewer, the work of a worker that does not commit is committed (`commit_work`)."""
    role = ROLE_OF_PHASE.get(store.task(task_id).get("phase"))
    if role is None or not background.enabled():
        return None
    if role == "reviewer" and not agents.inside():
        # What the worker left uncommitted, where the worker of its agent does not commit.
        try:
            commit_work(store, task_id)
        except HarnessError as error:
            store.ask_owner(task_id, f"The work of the worker could not be committed: {error}")
            raise
    return background.start(store, role, task_id, prompt_for)


def commit_work(store: Store, task_id: str) -> bool:
    """Commits what the worker left in the task's folder, on the branch it is on, for an agent whose worker does not
    commit (`commits`): everything there, as git's own rules of the repository take it, with the task's title as
    the message. Whether something was committed. A commit git refuses is the owner's to see."""
    task = store.task(task_id)
    folder = task.get("worktree") or task.get("repo")
    if not folder or not Path(folder).is_dir() or agents.of_task(store, task).commits:
        return False
    if run_git(folder, "rev-parse", "--is-inside-work-tree").returncode != 0:
        return False
    if not git(folder, "status", "--porcelain"):
        return False
    git(folder, "add", "-A")
    number = iteration_of(task)
    message = task["title"] + (f" (iteration {number})" if number > 1 else "")
    git(folder, "commit", "-q", "-m", message, "-m", f"Task {task_id} of the Panesmith harness, by its worker.")
    return True


def serve_starts(store: Store) -> None:
    """Starts the roles that were asked for from inside a sandbox (`Store.ask_start`), each on a task still in the
    phase of that role: a worker gets the task's worktree first. What fails waits on the task for the owner."""
    if agents.inside() or not background.enabled():
        return
    for task_id, role in store.claim_starts():
        try:
            task = store.task(task_id)
            if ROLE_OF_PHASE.get(task.get("phase")) != role:
                continue
            if role == "worker" and task.get("repo") and not task.get("worktree"):
                try:
                    make_worktree(store, task_id, None)
                except HarnessError as error:
                    store.ask_owner(task_id, f"The worker did not start: {error}")
                    continue
            start_role(store, task_id)
        except HarnessError:
            continue


def move(store: Store, task_id: str, phase: str, note: str | None, note_from: str | None = None,
         start: bool = True) -> dict:
    """Moves the task to `phase` (`review`, the old name, is `delivery`); `working` starts its worker in the background
    (in its worktree, made first when it has a repository) and `delivery` its reviewer. `start=False` leaves the
    starting to the caller (`start_role`)."""
    phase = phase_name(phase)
    if phase == "working":
        task = store.task(task_id)
        if task.get("phase") == "done":
            raise HarnessError(f'task {task_id} is done; harness task reopen {task_id} --note "<what to do>" opens it '
                               "again")
        if task.get("repo") and not task.get("worktree") and not agents.inside():
            make_worktree(store, task_id, None)
    store.set_phase(task_id, phase, note, note_from)
    if start:
        start_role(store, task_id)
    return store.task(task_id)


def reopen(store: Store, task_id: str, note: str | None, base: str | None = None, start: bool = True) -> dict:
    """Opens done task `task_id` again as a new iteration in `working`, with what the owner wants (`note`), and starts
    its worker. Its worktree and branch go on where they are; a worktree removed meanwhile is made again on the branch;
    a branch removed too is made anew from `base`, else from the task's base while it is there."""
    refuse_in_task("reopen a task", "the owner decides that, through the lead")
    note = check_note(note)
    if not note:
        raise HarnessError("say what the reopened task is to do: --note")
    task = store.task(task_id)
    if task.get("phase") != "done":
        raise HarnessError(f"task {task_id} is in {task.get('phase')}; only a done task is reopened")
    repo = task.get("repo")
    new_base = None
    if repo and task.get("branch"):
        branch = task["branch"]
        folder = Path(task.get("worktree") or store.root / "worktrees" / task_id)
        has_branch = run_git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
        if folder.is_dir():
            if not has_branch:
                raise HarnessError(f"the worktree {folder} is there but its branch {branch} is gone: remove the "
                                   "worktree (git worktree remove) and reopen again")
        else:
            git(repo, "worktree", "prune")
            folder.parent.mkdir(parents=True, exist_ok=True)
            if has_branch:
                git(repo, "worktree", "add", str(folder), branch)
            else:
                start_at = base
                if start_at is None and task.get("base") and has_ref(repo, task["base"]):
                    start_at = task["base"]
                if start_at is None:
                    gone = f"; its base {task['base']} is gone too" if task.get("base") else ""
                    raise HarnessError(f"the branch {branch} of task {task_id} is gone{gone}: say where it starts "
                                       "anew with --base <branch>")
                if not has_ref(repo, start_at):
                    raise HarnessError(f"no branch or commit {start_at} in {repo}")
                git(repo, "worktree", "add", "-b", branch, str(folder), start_at)
                new_base = start_at
        if str(folder) != task.get("worktree"):
            store.update_task(task_id, lambda record: record.__setitem__("worktree", str(folder)))
    elif repo:
        make_worktree(store, task_id, base)
    store.reopen(task_id, note, new_base)
    if start:
        start_role(store, task_id)
    return store.task(task_id)
