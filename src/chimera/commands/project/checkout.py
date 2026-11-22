from pathlib import Path

from chimera.commands.goal.sync import sync
from chimera.commands.worktree.add import add as worktree_add
from chimera.config import UserError
from chimera.git import Git
from chimera.worktrees import AGENT, HUMAN, default_branch, require_valid_goal
from chimera.worktrees import branch as goal_branch


def checkout(
    repo: Path,
    worktrees: Path,
    path: Path,
    branch: str | None = None,
    goal: str | None = None,
    fetch: bool = True,
) -> tuple[str, Path]:
    """
    Check a branch out as a plain worktree at ``path``; return the branch and where it landed.

    The discoverable name for ``worktree add``'s ad-hoc mode, picking its branch one of two
    mutually exclusive ways. ``branch`` is taken as given, defaulting to the project's
    default branch — so a bare ``ch project checkout`` stands up the checkout that
    ``project new``/``project add`` offer via ``--checkout``, for when that moment has passed.
    ``goal`` checks out the goal's human branch, first materialising it from the agent's
    through ``goal sync`` (so the watermark later syncs append from is recorded) when it
    doesn't exist yet; an existing human branch is checked out as-is, never advanced.

    A relative ``path`` is taken against the caller's cwd. Everything else — existing vs new branch, upstream wiring, refusing a
    ``path`` under ``worktrees`` — is ``worktree add``'s behaviour, unchanged.
    """
    if goal is not None:
        if branch is not None:
            raise UserError('--branch and --goal are mutually exclusive')
        branch = goal_branch(require_valid_goal(goal), HUMAN)
        if not Git(repo).ref_exists(branch):
            sync(repo, goal, HUMAN, AGENT)
    elif branch is None:
        branch = default_branch(Git(repo))
    [landed] = worktree_add(repo, worktrees, branch=branch, path=path, fetch=fetch)
    return branch, landed
