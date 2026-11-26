import re
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from giterator import GitError

from chimera.config import UserError
from chimera.git import Git, RefLog
from chimera.worktrees import (
    AGENT,
    HUMAN,
    SEP,
    Checkout,
    branch,
    checkout_here,
    checkout_of,
    goal_branch_actors,
    is_dirty,
    require_valid_actor,
)


class Outcome(Enum):
    """What ``sync`` did — every non-error path a run can settle on."""

    CREATED = 'created'  # mover branch didn't exist; materialised at the target's tip
    NOOP = 'noop'  # already integrated up to the target
    FASTFORWARDED = 'fastforwarded'  # mover was behind; moved up to the target
    AHEAD = 'ahead'  # mover leads the target; nothing to do
    APPENDED = 'appended'  # mover diverged (squash); the new target commits were replayed onto it
    REPOINTED = 'repointed'  # mover's tip tree was a full, un-watermarked squash of target's own
    # current tip (zero diff) — moved the ref onto it rather than track a no-op watermark forever
    FOLLOWED = 'followed'  # the target was rebased or merged other work in, so nothing can be
    # appended — but the mover provably held nothing of its own, so it moved onto the target
    FORCED = 'forced'  # --force: mover had diverged; repointed onto the target, its own commits
    # discarded (recoverable via the shas on the `goal sync: refs` line)
    CONFLICT = 'conflict'  # the replay hit a conflict, left in the mover's checkout to resolve


class Proof(Enum):
    """
    Why a diverged mover holds nothing of its own, so following the target loses no work.
    """

    PRIOR = 'prior'  # the target held all of it: by the sync record, or by its reflog
    EQUIVALENT = 'equivalent'  # a commit-for-commit copy of the last sync, all still on the target


@dataclass(frozen=True)
class SyncResult:
    """The outcome of a sync: which branch moved onto which, and where it ended up."""

    outcome: Outcome
    mover: str
    target: str
    sha: str  # the mover branch's sha after the run (short)
    ahead_by: int = 0  # commits the mover leads the target by (Outcome.AHEAD only)
    appended: int = 0  # commits replayed onto the mover (Outcome.APPENDED only)
    discarded: int = 0  # commits dropped off the mover's tip (Outcome.FORCED only)
    conflict: Path | None = None  # the mover's checkout a conflict was left in (Outcome.CONFLICT)
    checkout: Checkout | None = None  # where the mover was landed in place, if anywhere
    superseded: int = 0  # mover commits left behind for the target's copies (Outcome.FOLLOWED)
    proof: Proof | None = None  # why leaving them behind lost nothing (Outcome.FOLLOWED)


@dataclass(frozen=True)
class _Applied:
    """
    What settling the mover against the target came to — :class:`SyncResult`'s variable part.
    """

    outcome: Outcome
    ahead_by: int = 0
    appended: int = 0
    discarded: int = 0
    conflict: Path | None = None
    landed: Checkout | None = None
    superseded: int = 0
    proof: Proof | None = None


def sync(
    repo: Path,
    goal: str,
    mover: str | None = None,
    target: str | None = None,
    into: Path | None = None,
    force: bool = False,
) -> SyncResult:
    """Bring the goal's ``mover`` actor branch up to its ``target`` branch's work.

    ``mover``/``target`` are actor names, not literal ``human``/``agent`` — any goal actor
    (``reviewer``, a second agent, …) works. Passing neither defaults to ``human`` catching up
    to ``agent``. Passing exactly one infers the other from the goal's existing actor branches
    (:func:`chimera.worktrees.goal_branch_actors`): the one branch that isn't the actor you gave,
    when there's exactly one — with more than one candidate (a goal with a third actor already in
    play) inference is refused, listing them, so you pick with the other flag instead of getting
    silently pointed at the wrong one.

    Fast-forwards when it can; when ``mover`` has *diverged* — the common case after you squash the
    agent's commits on the human branch — it appends only the target commits made *since the last
    sync* (`<watermark>..<target>`) onto ``mover``, so your curated history gains the new work
    without re-applying what you already squashed. Materialises ``mover`` at the target when it
    doesn't exist, a no-op when already there, and leaves it when it leads the target.

    A **watermark** ref (``refs/chimera/synced/<goal>/<mover>``) records the target sha last
    integrated; it's set on every integrating outcome and is what makes the append know what's new.
    A legacy branch with no watermark is auto-seeded by matching the mover's tip *tree* to a target
    commit (a faithful squash preserves the tree); a squash that also carries your own edits can't
    be matched, so it's refused rather than guessed at. When that fresh seed lands exactly on
    target's own current tip — mover's tip is a full, zero-diff squash of everything target
    currently holds, so there's nothing to replay — the mover's ref is moved onto target directly
    (``Outcome.REPOINTED``) instead of recording a watermark that would never move it. This never
    happens once a watermark already exists for this mover: an *already-tracked* mover finding
    nothing new to append is the ordinary idempotent case, and must never have its own curated
    history clobbered by target's raw tip. A target that was **rebased or merged other work in**
    can't be appended from: the watermark is no longer in its history, or
    ``<watermark>..<target>`` sweeps in merges and history that is not the target's own (and
    ``git cherry-pick`` cannot replay a merge). Then the mover *follows* instead
    (``Outcome.FOLLOWED``) — moved onto the target's tip — but only when it provably holds
    nothing of its own (:class:`Proof`, and :func:`_nothing_of_its_own` for the rules): a
    second ref, ``refs/chimera/synced/<goal>/<mover>@<target>``, records where a sync from
    this target last left the mover holding only the target's work, and a mover still at or
    behind it follows whatever the target did since; failing that, the target must still
    carry an exact copy of each of the mover's commits, and either the mover's tip is in the
    target's reflog (which rescues a pair with no integration record at all) or the mover is
    a commit-for-commit copy of the watermark. Without proof nothing changes from before: a
    range carrying
    merges, or no record, is refused (``--force`` is the way through, or integrate by hand),
    and anything else is appended. The append replays via ``git cherry-pick`` in the
    mover's checkout (so a conflict is left there to resolve and ``git cherry-pick --continue``); a
    transient marker lets a re-run tell a finished append from an aborted one.

    ``force`` resolves a divergence the blunt way: instead of appending, the mover is repointed
    onto the target's tip, its own commits discarded — count and shas ride the ``goal sync: refs``
    line, so the log is enough to restore them. For when there's no integration record to append
    from, or the target was rebased and a replay would only conflict. The watermark moves to the
    target's tip, so the next un-forced sync appends incrementally again. Inert unless the two
    have actually diverged — a mover that merely leads keeps its lead. It also cleans up a broken
    append on its way through: a conflicted append of our own (the marker attributes it) is
    aborted, and a stray sequence stranded in the mover's clean checkout is quit, before the
    repoint.

    Refuses (``UserError``) when the target is missing, ``mover``/``target`` are the same, the mover
    isn't checked out anywhere an append can run or is dirty, a divergence has no integration
    record or the target was rebased or merged into (while the mover holds work of its own, and
    there's no ``force``), or a cherry-pick is already
    in progress in the mover's checkout — ours (resolve and re-run, or ``force`` to discard it)
    or anyone's. A replay that dies without leaving a conflict to resolve is backed out, never
    left half-applied. Ref moves ride a ``goal sync: refs`` log line (see
    ``agent-docs/logging.md``). ``into`` (the caller's cwd) opts in to landing ``mover`` *in
    place* (see :func:`chimera.worktrees.checkout_here`): once it's settled — and, when an append
    finds the mover checked out nowhere, *before* the replay, so the append runs right there
    instead of refusing. The result carries what happened via ``SyncResult.checkout``. A conflict
    is never landed anywhere new after the fact — though an append that pre-landed in ``into``
    leaves you there, mid-conflict, to resolve.
    """
    git = Git(repo)
    mover, target = _resolve_actors(git, goal, mover, target)
    if mover == target:
        raise UserError(f'nothing to sync — --move and --to are both {mover!r}')
    mover_branch, target_branch = branch(goal, mover), branch(goal, target)
    if not git.ref_exists(target_branch):
        raise UserError(f'no branch {target_branch} to sync from')
    watermark, handed = _watermark_ref(goal, mover), _handed_ref(goal, mover, target)
    with git.ref_log('goal sync: refs', mover_branch, watermark, handed, goal=goal) as refs:
        applied = _apply(
            git, goal, mover, mover_branch, target_branch, watermark, handed, refs, force, into
        )
    landed = applied.landed
    if landed is None and into is not None and applied.outcome is not Outcome.CONFLICT:
        landed = checkout_here(git, mover_branch, into, 'goal sync')
    return SyncResult(
        applied.outcome,
        mover,
        target,
        git.rev_parse(mover_branch),
        applied.ahead_by,
        applied.appended,
        applied.discarded,
        applied.conflict,
        landed,
        applied.superseded,
        applied.proof,
    )


def _apply(
    git: Git,
    goal: str,
    mover: str,
    mover_branch: str,
    target_branch: str,
    watermark: str,
    handed: str,
    refs: RefLog,
    force: bool,
    into: Path | None,
) -> _Applied:
    """
    Settle ``mover_branch`` against ``target_branch``.

    ``handed`` only ever moves when the mover ends up on the target's tip holding nothing but
    what this target gave it: created there, repointed there, or fast-forwarded from at or
    behind the previous record. A mover that reached the tip any other way — the target took
    *its* commits — leaves the record where it was.
    """
    _reconcile(git, goal, mover, mover_branch, watermark, force)
    tip = git.rev_parse(target_branch, short=False)
    if not git.ref_exists(mover_branch):
        git('branch', '--no-track', mover_branch, target_branch)
        git('update-ref', handed, tip)
        return _record(git, watermark, tip, Outcome.CREATED)
    if git.rev_parse(mover_branch) == git.rev_parse(target_branch):
        return _record(git, watermark, tip, Outcome.NOOP)
    if _is_ancestor(git, mover_branch, target_branch):  # mover strictly behind — fast-forward
        only_handed = git.ref_exists(handed) and _is_ancestor(git, mover_branch, handed)
        _fast_forward(git, mover_branch, target_branch)
        if only_handed:
            git('update-ref', handed, tip)
        return _record(git, watermark, tip, Outcome.FASTFORWARDED)
    if _is_ancestor(git, target_branch, mover_branch):  # mover leads — target fully contained
        ahead = int(git('rev-list', '--count', f'{target_branch}..{mover_branch}'))
        git('update-ref', watermark, tip)
        return _Applied(Outcome.AHEAD, ahead_by=ahead)
    if force:
        return _force(git, mover_branch, target_branch, watermark, handed, refs)
    return _append(git, goal, mover, mover_branch, target_branch, watermark, handed, refs, into)


def _resolve_actors(git: Git, goal: str, mover: str | None, target: str | None) -> tuple[str, str]:
    """Fill in whichever of ``mover``/``target`` was omitted (see :func:`sync`).

    An explicit name is validated — the mover in particular may be *created*, and both land
    in refs and the append-marker path; an inferred one already exists as a single branch
    segment, so it holds by construction.
    """
    match mover, target:
        case None, None:
            return HUMAN, AGENT
        case str() as m, str() as t:
            return require_valid_actor(m), require_valid_actor(t)
        case str() as m, None:
            return require_valid_actor(m), _infer_other(git, goal, m, '--to')
        case None, str() as t:
            return _infer_other(git, goal, t, '--move'), require_valid_actor(t)


def _infer_other(git: Git, goal: str, given: str, missing_flag: str) -> str:
    """The one other actor branch on ``goal`` besides ``given`` — refused when that's not unique."""
    candidates = sorted(goal_branch_actors(git, goal) - {given})
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise UserError(
            f'no other actor branch exists for {given!r} to sync with — pass {missing_flag} '
            f'explicitly'
        )
    listed = ', '.join(repr(c) for c in candidates)
    raise UserError(
        f"goal {goal!r} has multiple actors besides {given!r} ({listed}) — {missing_flag} "
        f'must be given explicitly'
    )


def _record(git: Git, watermark: str, tip: str, outcome: Outcome) -> _Applied:
    """
    Record ``tip`` as the integration watermark and report a non-append outcome.
    """
    git('update-ref', watermark, tip)
    return _Applied(outcome)


def _force(
    git: Git, mover_branch: str, target_branch: str, watermark: str, handed: str, refs: RefLog
) -> _Applied:
    """Repoint a diverged mover onto the target, discarding the mover's own commits.

    The count rides the ``goal sync: refs`` line beside the before/after shas that make the
    discard recoverable; the watermark moves to the target's tip so the next un-forced sync
    appends incrementally again. A stray cherry-pick sequence in the mover's clean checkout
    (a replay that died mid-flight) is quit first — the repoint supersedes whatever it was doing.
    """
    checkout = checkout_of(git, mover_branch)
    if checkout is not None and not is_dirty(checkout) and _cherry_pick_in_progress(checkout):
        Git(checkout)('cherry-pick', '--quit')
    discarded = int(git('rev-list', '--count', f'{target_branch}..{mover_branch}'))
    _repoint(git, mover_branch, target_branch)
    refs.bind(discarded=discarded)
    _settle(git, target_branch, watermark, handed)
    return _Applied(Outcome.FORCED, discarded=discarded)


def _append(
    git: Git,
    goal: str,
    mover: str,
    mover_branch: str,
    target_branch: str,
    watermark: str,
    handed: str,
    refs: RefLog,
    into: Path | None,
) -> _Applied:
    """Replay the target commits made since the watermark onto a diverged mover branch.

    The replay needs the mover checked out; a mover checked out nowhere is materialised in
    ``into`` first when that's safe (:func:`chimera.worktrees.checkout_here` — a clean plain
    checkout of this repo), so a human standing in one never has to check it out by hand.
    """
    seeded = git.ref_shas(watermark).get(watermark)
    point = seeded or _tree_match_point(git, mover_branch, target_branch)
    tip = git.rev_parse(target_branch, short=False)
    if point is None:
        if followed := _follow(git, mover_branch, target_branch, watermark, handed, refs):
            return followed
        raise UserError(
            f'{mover_branch} has diverged from {target_branch} with no integration record — '
            f'rebase or cherry-pick by hand, or --force to repoint {mover_branch} onto '
            f'{target_branch}, discarding its own commits'
        )
    if not _is_ancestor(git, point, target_branch):  # recorded against a history since rewritten
        if followed := _follow(git, mover_branch, target_branch, watermark, handed, refs):
            return followed
    if seeded is None and point == tip:  # fresh squash-of-everything: repoint, don't just track it
        _repoint(git, mover_branch, target_branch)
        git('update-ref', handed, tip)
        return _record(git, watermark, tip, Outcome.REPOINTED)
    new = git('rev-list', '--reverse', f'{point}..{target_branch}').split()
    if not new:
        return _record(git, watermark, tip, Outcome.NOOP)
    merges = git('rev-list', '--merges', f'{point}..{target_branch}').split()
    if merges:
        if followed := _follow(git, mover_branch, target_branch, watermark, handed, refs):
            return followed
        raise UserError(
            f'the {len(new)} commit(s) to append include {len(merges)} merge(s) — '
            f'{target_branch} was rebased or merged other work in, so an append would '
            f'replay history that is not its own; sync by hand, or --force to repoint '
            f'{mover_branch} onto {target_branch}, discarding its own commits'
        )
    checkout, landed = checkout_of(git, mover_branch), None
    if checkout is None and into is not None:
        landed = checkout_here(git, mover_branch, into, 'goal sync')
        if landed is not None:
            if not landed.done:
                raise UserError(
                    f'{landed.where} has uncommitted changes — commit or stash them so '
                    f'{mover_branch} can be checked out here for the append, then re-run'
                )
            checkout = landed.where
    if checkout is None:
        raise UserError(
            f'check out {mover_branch} to append {len(new)} commit(s) '
            f'(git checkout {mover_branch} …), then re-run'
        )
    if _cherry_pick_in_progress(checkout):
        raise UserError(
            f'a cherry-pick is already in progress at {checkout} — finish or abort it '
            f'(git cherry-pick --abort), then re-run'
        )
    if is_dirty(checkout):
        raise UserError(
            f'{mover_branch} is checked out with uncommitted changes at {checkout} — '
            f'commit or stash there first'
        )
    before = git.rev_parse(mover_branch, short=False)
    try:
        _replay(checkout, point, target_branch)
    except GitError as error:
        if _conflicted(checkout):  # stopped on a pick for the human: resolve/skip and --continue
            _write_marker(_marker(git, goal, mover), before, tip)
            return _Applied(Outcome.CONFLICT, conflict=checkout, landed=landed)
        # died some other way mid-replay — back it out rather than strand the mover half-appended
        # (any sequence state is this run's own: the guard above proved none existed before)
        if _cherry_pick_in_progress(checkout):
            Git(checkout)('cherry-pick', '--abort')
        raise UserError(f'append onto {mover_branch} failed and was rolled back:\n{error}')
    git('update-ref', watermark, tip)
    return _Applied(Outcome.APPENDED, appended=len(new), landed=landed)


def _follow(
    git: Git, mover_branch: str, target_branch: str, watermark: str, handed: str, refs: RefLog
) -> _Applied | None:
    """
    Move a mover that can't be appended to onto the target — only if that loses none of its work.

    Tried when the target was rebased or merged other work in, or there is no integration
    record, so there is no range of the target's own commits to replay. A mover proven to hold
    nothing of its own (:func:`_nothing_of_its_own`) follows the target; ``None`` for any
    other, which the caller handles as it always did. The commits left behind are counted on
    the ``goal sync: refs`` line, whose ``before`` sha restores them.
    """
    proof = _nothing_of_its_own(git, mover_branch, target_branch, watermark, handed)
    if proof is None:
        return None
    checkout = checkout_of(git, mover_branch)
    if checkout is not None and _cherry_pick_in_progress(checkout):
        raise UserError(
            f'a cherry-pick is already in progress at {checkout} — finish or abort it '
            f'(git cherry-pick --abort), then re-run'
        )
    superseded = int(git('rev-list', '--count', f'{target_branch}..{mover_branch}'))
    try:
        _repoint(git, mover_branch, target_branch)
    except GitError as error:  # e.g. a worktree mid-rebase or bisect still holds the branch
        raise UserError(f'{mover_branch} cannot be moved onto {target_branch}:\n{error}')
    refs.bind(superseded=superseded, proof=proof.value)
    _settle(git, target_branch, watermark, handed)
    return _Applied(Outcome.FOLLOWED, superseded=superseded, proof=proof)


def _settle(git: Git, target_branch: str, watermark: str, handed: str) -> None:
    """
    Record a mover just placed on the target's tip: synced to it, and holding only its work.
    """
    tip = git.rev_parse(target_branch, short=False)
    git('update-ref', watermark, tip)
    git('update-ref', handed, tip)


def _nothing_of_its_own(
    git: Git, mover_branch: str, target_branch: str, watermark: str, handed: str
) -> Proof | None:
    """
    The proof that every commit on a diverged mover is the target's own work, if there is one.

    Three ways to have it:

    - the mover is at or behind ``handed``: a sync from this target put it there holding only
      what the target gave it, and it has added nothing since. Whatever the target has done
      to those commits meanwhile — reworked, squashed, dropped — is the target's to do;
    - the mover's tip is somewhere the target's reflog says the target has been, and the
      target still carries an exact copy of each commit the mover holds: the target took the
      mover's commits (a ``goal adopt``, a reverse sync) and has only moved them;
    - the mover is a commit-for-commit copy of the watermark, and the target carries an exact
      copy of each of its commits.

    None of the weaker readings holds up. A reflog position says the target once *pointed at*
    a commit, not that it wrote it. The watermark is keyed by mover alone and set even when
    the mover already had the target's tip, so it may record another target, or commits that
    were the mover's first. And copies on the target alone cannot tell an untouched mover from
    one curated by *removing* a commit, which following would put back.
    """
    mover, target = f'refs/heads/{mover_branch}', f'refs/heads/{target_branch}'
    if git.ref_exists(handed) and _is_ancestor(git, mover, handed):
        return Proof.PRIOR
    if not _exact_copies(git, target, mover):
        return None
    if _within(git, mover, _reflog(git, target)):
        return Proof.PRIOR
    if git.ref_exists(watermark) and _same_commits(git, watermark, mover):
        return Proof.EQUIVALENT
    return None


def _within(git: Git, rev: str, positions: list[str]) -> bool:
    """
    Whether ``rev`` is at or behind any of ``positions``.
    """
    return bool(positions) and not git('rev-list', '-1', rev, '--not', *positions).strip()


def _exact_copies(git: Git, carrier: str, holder: str) -> bool:
    """
    Whether each commit ``holder`` has beyond ``carrier`` has an exact copy of its own there.

    Counted, not merely matched: a second commit repeating an earlier patch (a flag turned
    back on) needs a second copy. A merge is never a copy — it may hold a conflict resolution.
    """
    held = _patches(git, f'{carrier}..{holder}')
    if held is None:
        return False
    twins = Counter(
        _patch(git, line.removeprefix('='))
        for line in git('rev-list', '--left-only', '--cherry-mark', f'{carrier}...{holder}').split()
        if line.startswith('=')
    )
    return not held - twins


def _same_commits(git: Git, one: str, other: str) -> bool:
    """
    Whether two tips differ only in how the same patches are committed, one for one.
    """
    ours, theirs = _patches(git, f'{one}..{other}'), _patches(git, f'{other}..{one}')
    return ours is not None and ours == theirs


def _patches(git: Git, commits: str) -> Counter[bytes] | None:
    """
    Each patch in the range ``commits`` with how often it occurs — ``None`` if any is a merge.
    """
    if git('rev-list', '--merges', '-1', commits).strip():
        return None
    return Counter(_patch(git, sha) for sha in git('rev-list', commits).split())


_HUNK = re.compile(rb'^@@ .*$', re.MULTILINE)
_INDEX = re.compile(rb'^index .*\n', re.MULTILINE)


def _patch(git: Git, sha: str) -> bytes:
    """
    A commit's change, whitespace and all, with only where it sits in the file taken out.

    Git's own patch-id ignores whitespace, so a human's re-indent of an agent commit would
    pass for an untouched copy. Bytes, because a diff is the files' own encoding.
    """
    diff = git.raw(
        'diff-tree', '-p', '--root', '--binary', '--no-commit-id', '--no-color',
        '--no-ext-diff', '--no-textconv', '--no-renames', sha,
    )  # fmt: skip
    return _HUNK.sub(b'@@', _INDEX.sub(b'', diff))


_REFLOG_DEPTH = 500  # bounds the argv the positions are passed on; ample for one goal's rewrites
_SHA = re.compile(r'[0-9a-f]{40,64}')


def _reflog(git: Git, ref: str) -> list[str]:
    """
    Every sha ``ref`` is known to have pointed at, newest first — empty where none are kept.

    Plumbing, and filtered to shas: the porcelain ``git reflog`` obeys ``log.showSignature``,
    and anything git says on stderr comes back in the same text. The oldest entry's *old* sha
    counts too: a branch made in a bare repo is not logged until it first moves, so where it
    was created exists only there.
    """
    positions = [
        line
        for line in git('rev-list', '-g', f'-{_REFLOG_DEPTH}', ref).split()
        if _SHA.fullmatch(line)
    ]
    log = _common_dir(git) / 'logs' / ref
    if log.is_file():
        with log.open() as lines:
            before = lines.readline().partition(' ')[0]
        if _SHA.fullmatch(before) and git.ref_exists(f'{before}^{{commit}}'):
            positions.append(before)
    return list(dict.fromkeys(positions))


def _replay(checkout: Path, point: str, target_branch: str) -> None:
    """Cherry-pick the append range in the mover's checkout.

    A seam: with merge-carrying ranges refused up front, no honest mid-replay failure is known,
    so tests inject one here to keep the rollback path proven.
    """
    Git(checkout)('cherry-pick', f'{point}..{target_branch}')


def _reconcile(
    git: Git, goal: str, mover: str, mover_branch: str, watermark: str, force: bool
) -> None:
    """Settle a prior append that hit a conflict, before deciding what this run should do.

    An in-progress cherry-pick blocks — unless ``force``, which backs it out (the marker
    attributes it to our own append, and the repoint force is headed for supersedes it anyway).
    Otherwise the marker is cleared and — if the mover moved since the append started — the
    watermark advances to what that append integrated (a finished resolve). A mover still at its
    pre-append sha means the user aborted, so nothing is recorded.
    """
    marker = _marker(git, goal, mover)
    state = _read_marker(marker)
    if state is None:
        return
    before, tip = state
    checkout = checkout_of(git, mover_branch)
    if checkout is not None and _cherry_pick_in_progress(checkout):
        if not force:
            raise UserError(
                f'an append is in progress at {checkout} — resolve and '
                f'`git cherry-pick --continue`, then re-run'
            )
        Git(checkout)('cherry-pick', '--abort')
    marker.unlink()
    if git.rev_parse(mover_branch, short=False) != before:  # finished — the mover advanced
        git('update-ref', watermark, tip)


def _fast_forward(git: Git, mover_branch: str, target_branch: str) -> None:
    """Advance ``mover_branch`` to ``target_branch``, carrying its work tree if checked out."""
    checkout = checkout_of(git, mover_branch)
    if checkout is None:  # bare branch — repoint the ref directly
        git('branch', '-f', mover_branch, target_branch)
    elif is_dirty(checkout):
        raise UserError(
            f'{mover_branch} is checked out with uncommitted changes at {checkout} — '
            f'commit or stash there first'
        )
    else:  # move the ref and its work tree together
        Git(checkout)('merge', '--ff-only', target_branch)


def _repoint(git: Git, mover_branch: str, target_branch: str) -> None:
    """Move ``mover_branch`` onto ``target_branch``, dropping mover's own commits off its tip.

    Unlike :func:`_fast_forward`, ``mover`` need not be ``target``'s ancestor — only callers that
    have already settled the loss may use this: the zero-diff repoint has proven the trees match
    (nothing is lost content-wise), a follow has proven the mover holds nothing of its own
    (:func:`_nothing_of_its_own`), and ``--force`` puts the discard on the log (and the dropped
    commits stay reachable via reflog).
    """
    checkout = checkout_of(git, mover_branch)
    if checkout is None:  # bare branch — repoint the ref directly
        git('branch', '-f', mover_branch, target_branch)
    elif is_dirty(checkout):
        raise UserError(
            f'{mover_branch} is checked out with uncommitted changes at {checkout} — '
            f'commit or stash there first'
        )
    else:  # move the ref and its work tree together
        Git(checkout)('reset', '--hard', target_branch)


def _tree_match_point(git: Git, mover_branch: str, target_branch: str) -> str | None:
    """The newest target commit whose tree matches the mover's tip — a faithful squash's origin.

    A squash preserves the final tree, so ``mover.tip.tree`` equals the tree of the target commit it
    was squashed from; that commit is the integration point. ``None`` when no target commit's tree
    matches (the mover carries edits of its own, so what's already integrated can't be inferred).
    """
    base = git('merge-base', mover_branch, target_branch).strip()
    mover_tree = git('rev-parse', f'{mover_branch}^{{tree}}').strip()
    for commit in git('rev-list', f'{base}..{target_branch}').split():  # newest first
        if git('rev-parse', f'{commit}^{{tree}}').strip() == mover_tree:
            return commit
    return None


def _watermark_ref(goal: str, mover: str) -> str:
    return f'refs/chimera/synced/{goal}/{mover}'


def _handed_ref(goal: str, mover: str, target: str) -> str:
    """
    Where a sync from ``target`` last left ``mover`` holding only what ``target`` gave it.

    Beside the watermarks, so ``goal rename`` and ``goal finish`` carry and sweep it with them;
    ``@`` cannot occur in an actor, so it never collides with one.
    """
    return f'refs/chimera/synced/{goal}/{mover}{SEP}{target}'


def _marker(git: Git, goal: str, mover: str) -> Path:
    """The transient append-in-progress marker for (goal, mover), in the shared git dir."""
    return _common_dir(git) / 'chimera' / 'appending' / f'{goal}{SEP}{mover}'


def _common_dir(git: Git) -> Path:
    return Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').strip())


def _write_marker(marker: Path, before: str, tip: str) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f'before={before}\ntarget={tip}\n')


def _read_marker(marker: Path) -> tuple[str, str] | None:
    """``(before, target)`` from the marker, or ``None`` when there's no append in flight."""
    if not marker.exists():
        return None
    fields = dict(line.split('=', 1) for line in marker.read_text().splitlines())
    return fields['before'], fields['target']


def _conflicted(checkout: Path) -> bool:
    """A cherry-pick has stopped on a pick (conflict or empty), awaiting --continue/--skip."""
    return Git(checkout).ref_exists('CHERRY_PICK_HEAD')


def _cherry_pick_in_progress(checkout: Path) -> bool:
    """Any cherry-pick mid-flight: a stopped pick, or a live multi-commit sequence.

    ``CHERRY_PICK_HEAD`` alone misses a sequence that died *between* picks (nothing conflicted,
    but the sequencer state remains and blocks the next replay) — check both.
    """
    git = Git(checkout)
    return (
        git.ref_exists('CHERRY_PICK_HEAD')
        or Path(
            git('rev-parse', '--path-format=absolute', '--git-path', 'sequencer').strip()
        ).exists()
    )


def _is_ancestor(git: Git, ancestor: str, descendant: str) -> bool:
    try:
        git('merge-base', '--is-ancestor', ancestor, descendant)
        return True
    except GitError:
        return False
