from pathlib import Path

from giterator import GitError

from chimera.config import UserError
from chimera.git import Git
from chimera.worktrees import (
    DEFAULT_ACTORS,
    HUMAN,
    base_ref,
    fetch_origin_or_offline,
    require_valid_actor,
    require_valid_goal,
    worktree_path,
)
from chimera.worktrees import branch as goal_branch


def add(
    repo: Path,
    worktrees_root: Path,
    *,
    goal: str | None = None,
    actors: tuple[str, ...] | None = None,
    branch: str | None = None,
    path: Path | None = None,
    frm: str | None = None,
    fetch: bool = True,
) -> list[Path]:
    """
    Create a worktree: a goal's actor branches (``goal``), or one ad-hoc branch at an
    explicit path (``branch``+``path``). Exactly one of the two shapes must be given.

    Goal mode creates branch ``<goal>/<actor>`` per actor (default just ``agent``) and a
    worktree for each non-human actor under ``worktrees_root``, forcing ``--no-track`` —
    unchanged from before this became one of two modes.

    Ad-hoc mode checks ``branch`` out (local, from a remote, or new) as a plain worktree at
    ``path`` — a relative one taken against the caller's cwd, and returned absolute — which
    must sit outside ``worktrees_root``: that tree is reserved for the ``<goal>@<actor>``
    shape the rest of chimera (doctor's checks in particular) assumes.
    """
    if goal is not None:
        if branch is not None or path is not None:
            raise UserError('--goal is mutually exclusive with <branch>/<path>')
        return _add_goal(repo, worktrees_root, goal, actors or DEFAULT_ACTORS, frm, fetch)
    if actors is not None:
        raise UserError('--actor requires --goal')
    if branch is None or path is None:
        raise UserError('<branch> and <path> are required unless --goal is given')
    path = path.absolute()  # git runs in the repo, so a relative path would land there
    if path.resolve().is_relative_to(worktrees_root.resolve()):
        raise UserError(f'{path}: use --goal to create a worktree under {worktrees_root}')
    return [_checkout(repo, branch, path, frm, fetch)]


def _add_goal(
    repo: Path,
    worktrees_root: Path,
    goal: str,
    actors: tuple[str, ...],
    frm: str | None,
    fetch: bool,
) -> list[Path]:
    """Create branch ``<goal>/<actor>`` per actor and a worktree for each non-human actor.

    By default only the agent is created (``DEFAULT_ACTORS``); ``human`` and any ad-hoc actors are
    materialised on demand by ``goal sync``. When ``human`` is named explicitly it gets a bare
    branch, checked out on demand; every other actor gets a worktree at ``<goal>@<actor>`` on its
    branch. Branches and worktrees are created with no upstream tracking.
    """
    require_valid_goal(goal)
    for actor in actors:
        require_valid_actor(actor)
    git = Git(repo)
    _require_commit(git, repo)
    if fetch:
        fetch_origin_or_offline(git)
    base = _resolve_base(git, repo, frm)
    worktrees_root.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for actor in actors:
        if actor == HUMAN:
            git('branch', '--no-track', goal_branch(goal, actor), base)
        else:
            worktree = worktree_path(worktrees_root, goal, actor)
            git(
                'worktree', 'add', '--no-track', '-b', goal_branch(goal, actor), str(worktree), base
            )
            created.append(worktree)
    return created


def _checkout(repo: Path, branch: str, path: Path, frm: str | None, fetch: bool) -> Path:
    """
    Check ``branch`` out as a plain worktree at ``path``: as-is if it exists locally (with an
    upstream-tracking fixup, see below); else created from the remote-tracking branch of the
    same name, tracking it, when a remote carries one (:func:`_remote_tracking`); else newly
    created from ``frm``/:func:`base_ref`.

    A bare clone's mirrored branches carry none of the ``branch.<name>.remote``/``.merge``
    tracking config a normal clone sets up for free, so plain ``git push``/``pull`` would
    silently need ``-u`` forever; when ``origin/<branch>`` exists and no upstream is set yet,
    this wires it up once in ``repo`` — shared repo-wide config, so every future worktree of
    that branch inherits it too. A newly created branch gets no such forcing either way — it's
    not a goal actor branch, so git's normal auto-tracking behaviour applies.
    """
    git = Git(repo)
    _require_commit(git, repo)
    if fetch:
        fetch_origin_or_offline(git)
    if git.ref_exists(branch):
        path.parent.mkdir(parents=True, exist_ok=True)
        git('worktree', 'add', str(path), branch)
        origin_ref = f'origin/{branch}'
        upstream = git('for-each-ref', '--format=%(upstream)', f'refs/heads/{branch}').strip()
        if not upstream and git.ref_exists(origin_ref):
            git('branch', f'--set-upstream-to={origin_ref}', branch)
        return path
    tracking = _remote_tracking(git, branch)
    start = tracking or _resolve_base(git, repo, frm)
    path.parent.mkdir(parents=True, exist_ok=True)
    with git.ref_log('worktree add: refs', branch, start=start):
        if tracking is None:
            git('worktree', 'add', '-b', branch, str(path), start)
        else:
            git('worktree', 'add', '--track', '-b', branch, str(path), tracking)
    return path


def _remote_tracking(git: Git, branch: str) -> str | None:
    """
    The ``<remote>/<branch>`` a missing local ``branch`` should be created from, if any.

    git's own DWIM rule for ``git switch <branch>``/``git worktree add <path> <branch>``:
    ``checkout.defaultRemote`` when that remote carries the branch, else the one remote that
    does. Several carrying it with no default to choose is refused rather than guessed.
    """
    carriers = [
        remote
        for remote in git('remote').split()
        if git.ref_exists(f'refs/remotes/{remote}/{branch}')
    ]
    if not carriers:
        return None
    try:
        default = git('config', '--get', 'checkout.defaultRemote').strip()
    except GitError:
        default = None  # unset
    if default in carriers:
        return f'{default}/{branch}'
    if len(carriers) > 1:
        raise UserError(
            f'{branch} is on more than one remote ({", ".join(carriers)}) — pick one with '
            f'`git config checkout.defaultRemote <remote>`'
        )
    return f'{carriers[0]}/{branch}'


def _resolve_base(git: Git, repo: Path, frm: str | None) -> str:
    base = frm or base_ref(git)
    if base is None:
        raise UserError(
            f'{repo}: no default branch (main/master) to branch from, '
            f'local or on origin — pass --from <ref>'
        )
    return base


def _require_commit(git: Git, repo: Path) -> None:
    try:
        git('rev-parse', '--verify', '--quiet', 'HEAD')
    except GitError:
        try:
            detail = f'\n\n{git("status")}'
        except GitError:
            detail = ''  # bare repo — no work tree to report on
        raise RuntimeError(
            f'{repo} has no commits to branch from — commit first:{detail}'
        ) from None
