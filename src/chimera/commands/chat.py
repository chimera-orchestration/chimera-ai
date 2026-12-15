from collections.abc import Sequence
from pathlib import Path

from loguru import logger

from chimera.addresses import Manager
from chimera.agents.registry import AgentSpec
from chimera.commands.agent import (
    Revival,
    opening,
    record_launch,
    refuse_restricted,
    resume_target,
    seat_memory,
)
from chimera.config import UserError
from chimera.context import Scope
from chimera.dry import Dry


class ChatAlreadyLiveError(UserError):
    def __init__(self, name: str) -> None:
        super().__init__(f"chat '{name}' is already live — attach to it, or stop it first")


class GoalHasAgentError(UserError):
    def __init__(self, goal: str, project: str | None = None) -> None:
        super().__init__(
            f'a goal has its agent — ch agent resume -g {goal} talks to it; '
            f'ch chat from the {project or "<project>"} dir for a side conversation'
        )


def chat_target(scope: Scope, captain: str, goal: str | None = None) -> tuple[Path, str]:
    """Where a chat at ``scope`` runs and what its session is named.

    Two scopes chat: a project in its project dir as ``<project>@@manager`` (see
    ``chimera.addresses``) and the bare workspace as the captain: ``captain`` is its
    technical address (``@@captain`` — its persona is a separate, cosmetic identity,
    never the session name), and it works on the workspace as a whole (no goal, branch
    or worktree).

    A goal never chats: it already has its agent, and a second session on the same
    branch/worktree invites launch-order traps and lifecycle interference — so a pinned
    goal refuses, pointing at both real options. ``goal`` carries an explicitly
    requested goal that scope resolution couldn't pin (a ``-g`` with no project): asked
    for is asked for, so it refuses the same way rather than being swallowed. The
    refusal precedes any Dry routing, so ``--dry`` still reports it.
    """
    requested = scope.goal if scope.goal is not None else goal
    if requested is not None:
        raise GoalHasAgentError(requested, scope.project.name if scope.project else None)
    if scope.project is None:
        return scope.workspace, captain
    return scope.project.dir, str(Manager(project=scope.project.name))


def chat(
    cwd: Path,
    name: str,
    prompt: str | None = None,
    extra: Sequence[str] = (),
    dangerous: bool = False,
    spec: AgentSpec = AgentSpec(),
    context: Path | None = None,
    resume: bool = False,
    dry: Dry = Dry(),
    revival: Revival | None = None,
) -> str | None:
    """Launch (or with ``resume`` revive) the chat session ``name`` in ``cwd``.

    A chat deliberately sits alongside whatever agent is working there, so the
    harness's one-session-per-cwd guard is off; the guard here is by *name* over the
    live tier (a stale remnant of an old chat never blocks) — the scope's chat already
    being live means attach, not launch, whichever was asked. Under ``dry`` that guard
    reports instead of refusing — the returned note, echoed with the preview: a preview
    mutates nothing, and the scope's chat being live is its normal state, so refusing
    would make the preview unreachable exactly when it's wanted (the other launchers'
    liveness checks live inside the launch the ``dry`` switch already skips). The seat's
    memory dir (``commands.agent.seat_memory``) rides along, as on every launcher: the
    captain and the managers all sit in the one workspace repo, which is exactly the
    case the harness's per-repository default collapsed into one shared ``MEMORY.md``.

    A resume does what ``revival`` says, resolving it through the archive when the caller
    hasn't — the caller rendering the context must, since a revival that replaces lost
    sessions wants their brief in it. Replacing launches a new chat instead, recording the
    launch so it claims the address, and opening on a first turn of its own when given no
    ``prompt`` (``commands.agent.opening``).
    """
    refuse_restricted(cwd, spec, extra)
    live = any(session.name == name for session in spec.agent.live())
    if live and not dry.on:
        raise ChatAlreadyLiveError(name)
    if resume and revival is None:
        # resolved through the archive, as `agent resume` is: the registry's name is
        # mutable and, across the address grammar change, was not even the name the
        # session had been launched under — and nothing to revive refuses (see resume_target)
        revival = resume_target(cwd, spec.agent.platform, name)
    memory = seat_memory(cwd, name)
    if revival is not None and revival.id is not None:
        dry(
            spec.agent.resume,
            cwd,
            name,
            prompt,
            extra,
            dangerous,
            id=revival.id,
            model=spec.model,
            context=context,
            memory=memory,
        )
    else:
        dry(record_launch, cwd, name, spec)  # a resume takes nothing new — see agent.resume
        dry(
            spec.agent.start,
            cwd,
            name,
            prompt,
            extra,
            dangerous,
            model=spec.model,
            context=context,
            memory=memory,
            opening=opening(revival, prompt),
        )
    if live:
        logger.bind(session=name).warning('chat: already live')
        return f"note: chat '{name}' is already live — a real launch would refuse"
    return None
