import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from chimera.agent_env import ai_session
from chimera.agents import AgentSession
from chimera.commands.agent import Stopped, live, seat_memories, stop
from chimera.config import UserError
from chimera.dry import Dry
from chimera.git import Git
from chimera.reaper import Straggler, left_behind, reap
from chimera.worktrees import (
    SEP,
    base_ref,
    branch,
    fetch_origin_or_offline,
    goal_actors,
    is_dirty,
    is_merged,
    registered_worktrees,
    require_valid_goal,
    worktree_path,
)


@dataclass(frozen=True)
class RemoveResult:
    """
    What the sweep did: sessions stopped first, what they left running reaped, then
    worktrees removed.
    """

    removed: tuple[Path, ...] = ()  # worktrees swept
    stopped: tuple[AgentSession, ...] = ()  # live sessions stopped before the sweep
    reaped: tuple[Straggler, ...] = ()  # processes stopped sessions had left running
    memory: tuple[Path, ...] = ()  # seat memory dirs swept


def remove(
    repo: Path,
    worktrees_root: Path,
    goal: str,
    force: bool = False,
    fetch: bool = True,
    dry: Dry = Dry(),
) -> RemoveResult:
    """
    Remove the goal's worktrees and branches; refuse on busy agents or unsaved work
    unless force.

    Every actor in the goal's namespace is swept, not just the default human/agent pair
    (see :func:`goal_actors`) — any stray ``<goal>/<actor>`` branch or ``<goal>@<actor>``
    worktree goes too. Only touches worktrees/branches that actually exist, so re-running —
    or removing a goal that was never fully created — is a safe no-op. Every problem is
    gathered before refusing — agents live in the goal's worktrees (any registered
    harness), dirty worktrees, unmerged branches — so one refusal names them all (see
    :func:`_refuse_if_unsafe`). Once every branch has landed and nothing is dirty, an
    *idle* agent is no reason to refuse — its work is all on the base — so it is stopped
    and the sweep goes ahead; a busy one may be mid-turn on follow-up work and still
    refuses. ``force`` stops any live session first
    (:func:`chimera.commands.agent.stop` — SIGTERM and wait, never SIGKILL; a session
    that can't be stopped still refuses, before anything is touched), then discards the
    unsaved work. Before any worktree goes, whatever a session no harness still reports
    left running inside it is reaped (:func:`chimera.reaper.left_behind` — SIGTERM and
    wait, never SIGKILL), so nothing of a stopped agent outlives its worktree; a process
    no session claims, such as a human's shell standing there, is left alone. ``fetch``
    (the default) refreshes ``origin`` first so a branch merged
    upstream is recognised as merged. The deleted branches and the commits they pointed
    at are logged first (see ``agent-docs/logging.md``), so a force-discarded branch can
    still be recovered from the log. Under ``dry`` the same discovery and safety checks
    run but nothing is stopped or deleted (so no refs change and no ref line is logged);
    the return is still what *would* go. The goal's seat memory under ``state/memory/``
    goes too (see :func:`sweep_memory`), found by the address its sessions wrote under.
    """
    require_valid_goal(goal)  # a glob or path character here must never reach the sweep
    git = Git(repo)
    registered = registered_worktrees(git)
    branches = set(git.branches())
    worktrees = {
        actor: worktree_path(worktrees_root, goal, actor)
        for actor in sorted(goal_actors(git, worktrees_root, goal))
    }
    present = [wt for wt in worktrees.values() if wt.resolve() in registered]
    stopped: list[Stopped] = []
    if force:
        stopped = [stop(worktree, dry) for worktree in present]
    else:
        if fetch:
            fetch_origin_or_offline(git)
        if idle := _refuse_if_unsafe(git, goal, worktrees, registered, branches, present):
            logger.bind(
                sessions=[f'{s.name} (pid {s.pid})' for sessions in idle.values() for s in sessions]
            ).info('worktree rm: idle agents on a landed goal')
            stopped = [stop(worktree, dry, idle_only=True) for worktree in idle]
    # under dry the stopped sessions are still live, so the sweep leaves theirs to the stop
    swept = left_behind(*present) if present else []
    reap(swept, dry)
    sync_refs = _sync_refs(git, goal)  # refs/chimera/synced/<goal>/* `goal sync` watermarks
    refs = tuple(branch(goal, actor) for actor in worktrees)
    removed: list[Path] = []
    with git.ref_log('worktree rm: refs', *refs, *sync_refs, goal=goal, force=force):
        for actor, worktree in worktrees.items():
            if worktree.resolve() in registered:
                dry(git, 'worktree', 'remove', *(('--force',) if force else ()), str(worktree))
                removed.append(worktree)
            if (ref := branch(goal, actor)) in branches:
                # -D not -d: _refuse_if_unsafe is the authority on what's safe to drop (it sees
                # squash/rebase merges that git's ancestry-only -d would wrongly call unmerged).
                dry(git, 'branch', '-D', ref)
        for ref in sync_refs:
            dry(git, 'update-ref', '-d', ref)
        _clear_markers(git, goal, dry)
    memory = sweep_memory(
        worktrees_root, (project_of(worktrees_root), goal), dry, 'worktree rm: memory', goal=goal
    )
    return RemoveResult(
        tuple(removed),
        tuple(session for each in stopped for session in each.sessions),
        tuple(straggler for each in stopped for straggler in each.reaped) + tuple(swept),
        memory,
    )


def _sync_refs(git: Git, goal: str) -> tuple[str, ...]:
    """The goal's ``goal sync`` watermark refs (``refs/chimera/synced/<goal>/*``)."""
    return tuple(git('for-each-ref', '--format=%(refname)', f'refs/chimera/synced/{goal}/').split())


def _clear_markers(git: Git, goal: str, dry: Dry) -> None:
    """Remove transient state the goal left in the shared git dir: ``goal sync``'s
    append-in-progress markers and ``goal pr``'s cached description."""
    chimera = (
        Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').strip()) / 'chimera'
    )
    appending = chimera / 'appending'
    if appending.is_dir():
        for marker in appending.glob(f'{goal}{SEP}*'):
            dry(marker.unlink)
    description = chimera / 'pr' / goal
    if description.is_file():
        dry(description.unlink)


def project_of(worktrees_root: Path) -> str:
    """
    The project whose worktrees these are: the dir above ``worktrees/`` is the project dir,
    and a project is named by its dir (``Project.name``) — the axis read off the location,
    exactly as the launchers derived the address the seats were written under.
    """
    return worktrees_root.parent.name


def sweep_memory(
    cwd: Path, segments: tuple[str, ...], dry: Dry, message: str, **context: object
) -> tuple[Path, ...]:
    """
    Remove every seat memory dir under ``segments`` (see :func:`seat_memories`); return what went.

    Scratch notes keyed by addresses that no longer name anything: left behind, every goal
    (or project) ever removed would keep its directories. Not recoverable from the log —
    unlike a ref, a directory has no sha to record — so the ``message`` line names what
    went, and the return lets ``--dry`` say what would. Runs beside git mutations already
    made and must not undo their report: a directory that won't go (a symlink, someone
    else's permissions) is warned about and left, never raised.
    """
    cleared: list[Path] = []
    for path in seat_memories(cwd, *segments):
        try:
            dry(shutil.rmtree, path)
        except OSError as error:
            logger.bind(memory=str(path), error=str(error), **context).warning(
                f'{message} not removed'
            )
            continue
        cleared.append(path)
    if cleared and not dry.on:
        logger.bind(memory=[str(p) for p in cleared], **context).info(message)
    return tuple(cleared)


def live_problems(worktrees: Iterable[Path]) -> list[str]:
    """One line per live session: the worktree it occupies and how to recognise it."""
    return [_live_line(worktree, session) for worktree in worktrees for session in live(worktree)]


def _live_line(worktree: Path, session: AgentSession) -> str:
    return f'an agent is live in {worktree}: {_describe(session)}'


def refuse_if_agents_running(worktrees: Iterable[Path]) -> None:
    if problems := live_problems(worktrees):
        raise UserError('\n'.join(problems) + '\nfind its terminal or kill the pid, then re-run')


def _describe(session: AgentSession) -> str:
    fields = [f'pid {session.pid if session.pid is not None else "?"}']
    if session.kind:
        fields.append(session.kind)
    if session.status != '?':  # '?' is AgentSession's absent-status fallback, not information
        fields.append(session.status)
    if session.started is not None:
        fields.append(f'since {session.started:%a %H:%M}')
    if session.name != session.id:  # the name falls back to the id; echoing it adds nothing
        fields.append(session.name)
    return '  '.join(fields)


def _refuse_if_unsafe(
    git: Git,
    goal: str,
    worktrees: dict[str, Path],
    registered: set[Path],
    branches: set[str],
    present: list[Path],
) -> dict[Path, list[AgentSession]]:
    """Gather *every* problem — live agents, dirty worktrees, unmerged branches — then
    refuse once, naming them all, so the user never fixes one refusal only to hit the
    next. The hint names only the fixes ``--force`` would actually apply, and is dropped
    entirely for an AI session — the flag is stripped from its tree, and capability a
    session can't reach is never signposted.

    With no unsaved work, only a session that isn't idle is a problem; the idle ones are
    returned, by worktree, for the caller to stop.
    """
    sessions = {worktree: found for worktree in present if (found := live(worktree))}
    work: list[str] = []
    base = base_ref(git)
    for actor, worktree in worktrees.items():
        if worktree.resolve() in registered and is_dirty(worktree):
            work.append(f'{worktree} has uncommitted or untracked changes')
        ref = branch(goal, actor)
        if ref in branches and not (base is not None and is_merged(git, ref, base)):
            work.append(f'branch {ref} has unmerged commits')
    agents = [
        _live_line(worktree, session)
        for worktree, found in sessions.items()
        for session in found
        if work or not session.idle
    ]
    if not (agents or work):
        return sessions
    joined = '\n  '.join(agents + work)
    fixes = [fix for fix, hit in (('stop the agents', agents), ('discard the work', work)) if hit]
    hint = '' if ai_session(git.path) else f'\nuse --force to {" and ".join(fixes)}'
    raise UserError(f'refusing to clean up:\n  {joined}{hint}')
