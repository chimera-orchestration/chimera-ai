import json
import re
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import suppress
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from string import Template
from threading import Event, Thread
from urllib.parse import urlsplit

from giterator import GitError
from loguru import logger

from chimera.agents import Agent, RunError, Tools
from chimera.agents.registry import AgentSpec
from chimera.commands.agent import agent
from chimera.commands.prompt import resolve, review_step as default_step
from chimera.commands.worktree.add import add
from chimera.config import UserError
from chimera.dry import Dry
from chimera.git import Git, remote_slug, repo_slug, sibling_url
from chimera.addresses import Actor
from chimera.worktrees import (
    ACTORS,
    AGENT,
    HUMAN,
    SEP,
    branch,
    checkout_here,
    registered_worktrees,
    worktree_dirs,
    worktree_path,
)

# Prepended to every review prompt, override or default alike, so a project's own
# prompts/review.md can shape *what* to review but never license *publishing* it.
GUARDRAIL = (
    'PRE-HUMAN REVIEW: produce findings for the human reviewer only. Do NOT post anything to '
    'the pull request — no comments, no reviews, no `gh` write commands, and none of a '
    "review skill's own options for posting (such as `--comment`). Publishing is the "
    "human's decision.\n\n"
)

# The JSON gh resolves for us; headRefOid is the authoritative head commit (see _fetch_head).
_PR_FIELDS = (
    'number,headRefOid,headRefName,baseRefName,title,body,url,'
    'isCrossRepository,maintainerCanModify,state,headRepository,headRepositoryOwner'
)

# the forms `pr` may take, as every refusal words them
ACCEPTED = (
    'a PR number (123 or #123) or a PR URL '
    '(https://github.com/<owner>/<repo>/pull/123, scheme optional)'
)

# a github PR page's path; whatever trails the number (/files, /commits/<sha>) is dropped
_GITHUB_PR = re.compile(r'/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)(?:/|$)')

# gh viewerPermission values that carry push access — what a maintainer-edit push requires.
_PUSH_PERMISSIONS = frozenset({'ADMIN', 'MAINTAIN', 'WRITE'})

# kept short: the goal rides in every address, which must stay readable in `ch agent ls`
SLUG_PROMPT = (
    'Name this pull request for a git branch. Its title and description are on stdin. '
    'Reply with only a 2-4 word kebab-case slug saying what it changes: lowercase letters, '
    'digits and hyphens, at most 30 characters, with no "pr" prefix and no PR number.'
)
_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+){1,3}')
_SLUG_MAX = 30
_SLUG_BODY_MAX = 4000  # a title and an opening are plenty to name a PR by
PR_MARKER = 'chimera-pr'  # branch.<b>.chimera-pr = <N>: review made this branch for PR N
_SLUG_TIMEOUT = 60.0  # naming is a courtesy: a stalled model must not stall the review


@dataclass(frozen=True)
class ReviewResult:
    """
    The goal a review stood up (or found), the PR number it reviews, its agent worktree,
    and the prompt its agent was (or, under ``--dry``, would be) launched on.
    """

    goal: str
    number: int
    worktree: Path
    prompt: str | None = None  # None when no agent launches


def review(
    repo: Path,
    worktrees_root: Path,
    project: str,
    prompts_dir: Path,
    pr: str,
    extra: Sequence[str] = (),
    dangerous: bool = False,
    into: Path | None = None,
    launch: bool = True,
    review_step: str | None = None,
    spec: AgentSpec = AgentSpec(),
    context: Callable[[str, str], Path | None] | None = None,
    dry: Dry = Dry(),
) -> ReviewResult:
    """
    Stand a goal up from pull request ``pr`` (:data:`ACCEPTED`) and launch a review agent.

    Resolves the PR through ``gh`` (authoritative ``headRefOid``), wires a tracking ref the
    goal's branches can push back to the PR through where possible (see ``_wire_tracking`` —
    the PR's real branch on origin or its fork, falling back to the read-only
    ``refs/pull/<N>/head``), branches ``<goal>/{human,agent}`` off the verified head with that
    ref as upstream, and launches the agent on a review prompt — the project's
    ``prompts/review.md`` if present, else the packaged default, both behind a no-publish
    guardrail. ``into`` optionally lands the human branch in place (see ``checkout_here``).

    ``review_step`` fills the template's ``$REVIEW`` hole (default: ``spec``'s harness's own
    review skill, see :func:`chimera.commands.prompt.review_step`) —
    the per-run knob for *how* the diff gets reviewed, leaving the surrounding template
    alone. A template with no such hole refuses it rather than dropping it silently.

    The goal is ``pr-<N>-<slug>``, named once by ``spec``'s harness (see :func:`_goal`) —
    or whatever goal for PR ``N`` already exists, reused verbatim.

    ``context`` is a factory keyed by ``(session name, goal)`` — called with the
    *resolved* ``<project>@<goal>@agent`` and goal — both only known here, once ``gh``
    has resolved ``pr``, so a URL argument still lands its context artifact (and the
    ``context: rendered`` log line) under the real session name. Never called without
    ``launch``: no session, nothing to render for.

    ``launch=False`` (CLI ``--no-agent``) stops after the checkout: branches, worktree and
    upstream all stand, but no agent runs — kick one off later with ``ch agent start``. The
    agent-only knobs (``dangerous``, ``extra``) are refused with it: nothing would read them.

    Idempotent: an existing ``<goal>@agent`` worktree is reused, so a re-run only relaunches.
    The goal's branches are logged before/after creation (see ``agent-docs/logging.md``) —
    quiet when nothing changed, so a re-run or ``dry`` lands no ref line.
    """
    if not launch and (dangerous or extra or review_step is not None):
        raise UserError(
            '--no-agent launches no agent, so --dangerous, --review and "-- …" have '
            'nothing to apply to.'
        )
    git = Git(repo)
    if 'origin' not in git('remote').split():
        raise UserError(
            f"project '{project}' has no origin to fetch a PR from — "
            f'publish it first: ch project push <url>'
        )
    meta = _pr_metadata(repo, _pr_argument(git, pr, project))
    _check_pr_repo(git, meta['url'], project)
    number, head_oid = int(str(meta['number'])), str(meta['headRefOid'])
    cache = _slug_cache(git, number)
    goal, tracking = _goal(
        git,
        repo,
        worktrees_root,
        number,
        meta,
        spec,
        cache,
        partial(_wire_tracking, git, repo, meta, dry),
    )
    agent_worktree = worktree_path(worktrees_root, goal, AGENT)
    with git.ref_log(
        'review: refs',
        branch(goal, HUMAN),
        branch(goal, AGENT),
        goal=goal,
        worktree=str(agent_worktree),
    ):
        dry(_ensure_goal, git, repo, worktrees_root, goal, number, head_oid, tracking)
    dry(_forget, cache)  # the goal carries the name from here on
    if into is not None:
        dry(checkout_here, git, branch(goal, HUMAN), into, 'review')
    prompt = None
    if launch:
        name = str(Actor(project, goal, AGENT))
        prompt = _prompt(prompts_dir, meta, goal, project, review_step, agent=spec.agent)
        agent(
            agent_worktree,
            name,
            prompt,
            extra,
            dangerous,
            spec,
            context(name, goal) if context is not None else None,
            dry,
        )
    return ReviewResult(goal, number, agent_worktree, prompt)


def _goal(
    git: Git,
    repo: Path,
    worktrees_root: Path,
    number: int,
    meta: dict[str, object],
    spec: AgentSpec,
    cache: Path,
    wire: Callable[[], str],
) -> tuple[str, str]:
    """
    The goal reviewing PR ``number``, and the tracking ref ``wire`` wired for it: an
    existing goal, else ``pr-<N>-<slug>``, else ``pr-<N>``.

    The two are independent, and each is seconds of waiting on someone else — a model, a
    remote — so a goal that needs naming is named *while* ``wire`` fetches the PR: the
    model's turn then costs a review no wall time unless it outlasts the network. Only the
    run itself leaves this thread: the ``review:`` lines are still logged from it, in order,
    while the harness's own ``agent: run`` line lands wherever the model happens to answer.
    A failure or interrupt — in ``wire`` or while waiting on the model after it — cancels
    the run, waits for the harness to kill it, then raises: no model turn outlives the
    review. A name the model had already given is still cached, so the retry doesn't ask
    again.

    An existing goal wins outright (:func:`_existing_goal`), so a retitled PR never mints a
    second goal and goals named before slugs existed keep working. Otherwise ``spec``'s
    harness names it: its small model, no tools, the PR's title and body on stdin, asked for
    a short kebab-case slug (:data:`SLUG_PROMPT`). A reply that isn't one, or a run that
    fails or overruns :data:`_SLUG_TIMEOUT`, falls back to bare ``pr-<N>`` — a slug is a
    courtesy, never a reason a review can't start. A good slug is cached at ``cache``
    against the exact input it was named from, so a ``--dry`` preview that got one names
    the goal the real run then creates (which consumes the entry); a fallback isn't
    cached, so the real run gets another try. The entry lives until the goal is fully
    stood up, so it also vouches for a goal a run died half-way through making: the next
    run resumes it by name and marks it. A freshly minted name some other goal already
    holds (``ch goal start pr-12-fix-it``, say) is never adopted: that falls back too.
    Each way lands a ``review: goal`` line saying how the name was reached.
    """
    names = _goal_names(git, worktrees_root)
    if (existing := _existing_goal(git, names, number)) is not None:
        logger.bind(goal=existing, named='existing').info('review: goal')
        return existing, wire()
    bare = f'pr-{number}'

    body = str(meta.get('body') or '')[:_SLUG_BODY_MAX]
    fed = f'{meta["title"]}\n\n{body}'.strip()
    key = sha256(f'{SLUG_PROMPT}\n{fed}'.encode()).hexdigest()
    if cache.is_file():
        stored, _, slug = cache.read_text().partition('\n')
        if stored == key:  # review's own name for this PR: a goal by it is one we began
            logger.bind(goal=f'{bare}-{slug}', named='cached', path=str(cache)).info('review: goal')
            return f'{bare}-{slug}', wire()
    agent = spec.agent
    cancel = Event()
    ask: Callable[[], str] = partial(
        agent.run,
        repo,
        'review',
        SLUG_PROMPT,
        input=fed,
        model=agent.small_model,
        tools=Tools.NONE,
        timeout=_SLUG_TIMEOUT,
        strict=True,
        cancel=cancel,
    )
    asked: Future[str] = Future()

    def answer() -> None:
        try:
            asked.set_result(ask())
        except BaseException as error:
            asked.set_exception(error)

    asking = Thread(target=answer, context=copy_context(), daemon=True)
    asking.start()

    def minted() -> str:
        try:
            reply = asked.result()
        except RunError as error:
            logger.bind(goal=bare, named='fallback', error=str(error)).warning('review: goal')
            return bare
        if (slug := _slug(reply, number)) is None:
            logger.bind(goal=bare, named='fallback', reply=reply[:200]).warning('review: goal')
            return bare
        if (goal := f'{bare}-{slug}') in names:  # someone's own goal by that name: never adopt
            logger.bind(goal=bare, named='fallback', taken=goal).warning('review: goal')
            return bare
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(f'{key}\n{slug}')
        except OSError as error:  # the name still stands; only a preview's promise is lost
            logger.bind(error=str(error)).warning('review: slug not cached')
        logger.bind(goal=goal, named='slug').info('review: goal')
        return goal

    try:
        tracking = wire()
        asked.exception()  # wait here, so an interrupt while the model answers is caught too
    except BaseException:
        cancel.set()  # Ctrl-C included: the run must not outlive the review
        asking.join()
        if not asked.exception():  # it had already answered: keep the name for the retry
            minted()
        raise
    return minted(), tracking


def _forget(cache: Path) -> None:
    """
    Drop a cached slug. One that can't be dropped is harmless: its goal now exists, and
    an existing goal is found before the cache is read.
    """
    with suppress(OSError):
        cache.unlink(missing_ok=True)


def _goal_names(git: Git, worktrees_root: Path) -> set[str]:
    """
    Every goal present in the repo: from its ``<goal>/<actor>`` branches or its
    ``<goal>@<actor>`` worktree dirs, so a goal half torn down still counts.
    """
    branches = git('for-each-ref', '--format=%(refname:lstrip=2)', 'refs/heads/').split()
    return {b.split('/', 1)[0] for b in branches if '/' in b} | {
        d.name.split(SEP, 1)[0] for d in worktree_dirs(worktrees_root) if SEP in d.name
    }


def _existing_goal(git: Git, names: set[str], number: int) -> str | None:
    """
    The goal already reviewing PR ``number``: ``pr-<N>``, or a ``pr-<N>-…`` marked as one.

    Bare ``pr-<N>`` counts by name alone — the only name review gave a goal before slugs.
    A ``pr-<N>-…`` goal could equally be someone's own ``ch goal start pr-12-followup``,
    so it counts only when one of its branches carries review's :data:`PR_MARKER` for
    this PR — set on every run, so an interrupted first run is marked by the next, and
    carried along by ``goal rename``. Never a bare prefix match: ``pr-12`` must not claim
    ``pr-123-…``. Should two ever qualify, the first by name is taken, loudly.
    """
    bare = f'pr-{number}'
    marked = {b.split('/', 1)[0] for b, n in _markers(git).items() if n == str(number)}
    found = sorted(
        name for name in names if name == bare or (name.startswith(f'{bare}-') and name in marked)
    )
    if len(found) > 1:
        logger.bind(candidates=found, goal=found[0]).warning('review: several goals for one PR')
    return found[0] if found else None


def _markers(git: Git) -> dict[str, str]:
    """
    Every branch carrying :data:`PR_MARKER`, mapped to the PR number it names.
    """
    try:
        lines = git('config', '--get-regexp', rf'^branch\..*\.{PR_MARKER}$').split('\n')
    except GitError:
        return {}  # no branch carries one
    return {
        key.removeprefix('branch.').removesuffix(f'.{PR_MARKER}'): value
        for key, _, value in (line.partition(' ') for line in lines if line)
    }


def _slug(reply: str, number: int) -> str | None:
    """
    The model's reply as a goal slug, or ``None`` when it isn't one.

    Forgiving about wrapping (whitespace, quotes, backticks, case), strict about shape: 2-4
    kebab-case words of lowercase letters and digits, at most :data:`_SLUG_MAX` characters,
    not echoing the ``pr`` prefix or the number the goal name already carries.
    """
    slug = reply.strip().strip('`\'"').strip().lower()
    words = slug.split('-')
    if len(slug) > _SLUG_MAX or not _SLUG.fullmatch(slug):
        return None
    if words[0] == 'pr' or str(number) in words:
        return None
    return slug


def _slug_cache(git: Git, number: int) -> Path:
    """
    Where :func:`_goal` caches PR ``number``'s slug, in the shared git dir beside
    ``goal pr``'s description cache.
    """
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').strip())
    return common / 'chimera' / 'review' / str(number)


def _pr_argument(git: Git, pr: str, project: str) -> str:
    """
    The one form of ``pr`` handed to ``gh``: a bare number, or a canonical github PR URL.

    ``gh pr view`` reads its argument as a URL only when it carries a scheme, and as a
    *branch name* otherwise — so a link pasted without one (``github.com/o/r/pull/7``) gets
    "no pull requests found for branch". Everything a human might type is therefore settled
    here, before ``gh`` sees it (:data:`ACCEPTED`):

    - ``123`` or ``#123`` → ``123``;
    - a github URL, with or without ``http(s)://`` or ``www.``, whatever trails the number
      (``/files``, ``?query``, ``#fragment``) → ``https://<host>/<owner>/<repo>/pull/<n>``.
      It stays a URL rather than a number so ``gh`` resolves the repo it names and
      ``_check_pr_repo`` can still refuse a foreign one;
    - any other URL — reviewable.io, graphite, … — embeds the same ``owner/repo`` and PR
      number somewhere in its path, and the project's origin already names the repo: finding
      the origin's slug in the path and taking the first numeric segment after it recovers
      the number generically, no per-tool table. One that doesn't name the origin's repo is
      refused — stripping its number anyway would silently review a different repo's PR of
      the same number.

    Anything else — a branch name included — is refused naming those forms.
    """
    text = pr.strip()
    if (number := text.removeprefix('#')).isascii() and number.isdigit():
        return number
    refusal = UserError(f"'{pr}' isn't a pull request — pass {ACCEPTED}.")
    url = urlsplit(text if '://' in text else f'https://{text}')
    host = (url.hostname or '').removeprefix('www.')
    if url.scheme not in ('http', 'https') or '.' not in host:
        raise refusal
    if host == 'github.com' or host.endswith('.github.com'):
        if (named := _GITHUB_PR.match(url.path)) is None:
            raise refusal
        return f'https://{host}/{named["owner"]}/{named["repo"]}/pull/{named["number"]}'
    try:
        origin = git('remote', 'get-url', 'origin').strip()
    except GitError:
        origin = ''
    if not (have := remote_slug(origin)):
        raise UserError(
            f"project '{project}' has no github origin to match {pr} against — "
            f'pass the PR number instead.'
        )
    if number := _number_after_slug(url.path, have):
        logger.bind(url=pr, number=number).info('review: pr number from url')
        return number
    raise UserError(
        f"{pr} doesn't name a PR of {have}, which project '{project}' tracks — "
        f'pass the PR number, or run ch review from the project tracking it (or pass -p).'
    )


def _number_after_slug(path: str, slug: str) -> str | None:
    """The first numeric path segment after an adjacent ``owner/repo`` pair matching ``slug``."""
    segments = path.strip('/').split('/')
    lowered = [s.lower() for s in segments]
    owner, repo = slug.split('/')
    for i in range(len(segments) - 1):
        if (lowered[i], lowered[i + 1]) == (owner, repo):
            for segment in segments[i + 2 :]:
                if segment.isdigit():
                    return segment
    return None


def _pr_metadata(repo: Path, pr: str) -> dict[str, object]:
    """
    The PR's metadata from ``gh pr view``; ``pr`` is a number or a schemed URL
    (:func:`_pr_argument`'s output), never raw input.
    """
    result = subprocess.run(
        ['gh', 'pr', 'view', pr, '--json', _PR_FIELDS],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise UserError(f'gh pr view {pr} failed: {result.stderr.strip()}')
    return json.loads(result.stdout)


def _check_pr_repo(git: Git, url: object, project: str) -> None:
    """Refuse when the PR's repo isn't the project's origin — a URL pointing at a different repo.

    ``ch review`` resolves the project from cwd but takes git refs from *that* project's repo, so
    a URL for another repo would try to fetch a PR ref this origin doesn't have (poisoning nothing
    now, but still failing against the wrong repo). When both the PR URL and the origin carry a
    github identity, a mismatch is refused up front with a clear message instead of a confusing
    fetch failure. Skipped when either side has no comparable identity — a local-path origin, or a
    number-only PR argument whose metadata URL doesn't parse.
    """
    try:
        origin = git('remote', 'get-url', 'origin').strip()
    except GitError:
        return  # no origin to compare against — the fetch itself will surface any problem
    if (
        (want := repo_slug(urlsplit(str(url)).path))
        and (have := remote_slug(origin))
        and want != have
    ):
        raise UserError(
            f"PR is on {want}, but project '{project}' tracks {have} — "
            f'run ch review from the project tracking {want} (or pass -p).'
        )


def _wire_tracking(git: Git, repo: Path, meta: dict[str, object], dry: Dry) -> str:
    """The tracking ref for the goal's branches: the PR's real branch when pushable, else its ref.

    Picks, in order: origin's own head branch (a same-repo PR — write access to origin is write
    access to the PR); the fork's head branch when the PR grants maintainer edits and the viewer
    has write on origin (the fork lands as a named remote — see ``_wire_fork``); else the
    read-only ``refs/pull/<N>/head``, which always exists and outlives a deleted fork or branch.
    A branch tracking the real head is one a human can push back to the PR from — the name
    mismatch (``<goal>/human`` vs the head branch) still makes bare ``git push`` refuse, but
    git's refusal prints the exact ``git push <remote> HEAD:<branch>`` to run, instead of
    silently minting a junk branch. Every choice lands a ``review: tracking`` line, at WARNING
    when it's a degraded fallback.

    The decision itself is read-only (``git ls-remote`` probes, never a fetch) and always runs
    for real, dry or not — only the fetch/config that *acts* on the decision routes through
    ``dry`` — so a preview names the exact same tracking ref the real run would wire, never an
    optimistic guess a real run could then contradict.
    """
    number, head_ref = int(str(meta['number'])), str(meta['headRefName'])
    head_oid, pr_ref = str(meta['headRefOid']), f'origin/pr/{number}'

    def decided(tracking: str, reason: str, degraded: bool = False) -> str:
        line = logger.bind(tracking=tracking, reason=reason)
        (line.warning if degraded else line.info)('review: tracking')
        return tracking

    def fallback(reason: str, degraded: bool = False) -> str:
        dry(_wire_pr_ref, git, number, head_oid, pr_ref)
        return decided(pr_ref, reason, degraded)

    if not meta['isCrossRepository']:
        if _remote_head_oid(git, 'origin', head_ref) != head_oid:
            return fallback('head branch not on origin', degraded=True)
        dry(_fetch_head, git, 'origin', head_ref, f'origin/{head_ref}', head_oid, number)
        return decided(f'origin/{head_ref}', 'same-repo head branch')
    if not meta['maintainerCanModify']:
        return fallback('fork PR without maintainer edits')
    if not _viewer_can_push(repo):
        return fallback('no write access to origin')
    login = _nested(meta, 'headRepositoryOwner', 'login')
    name = _nested(meta, 'headRepository', 'name')
    slug = f'{login}/{name}'
    url = sibling_url(git('remote', 'get-url', 'origin').strip(), slug) if login and name else ''
    if not url:
        return fallback('fork identity unknown', degraded=True)
    if _remote_head_oid(git, url, head_ref) != head_oid:
        return fallback('fork branch not reachable at the expected head', degraded=True)
    _check_remote(git, login, url, slug)  # a colliding remote refuses, under --dry too
    dry(_wire_fork, git, login, url, head_ref, f'{login}/{head_ref}', head_oid, number)
    return decided(f'{login}/{head_ref}', 'maintainer-editable fork')


def _remote_head_oid(git: Git, source: str, head_ref: str) -> str | None:
    """The sha ``source`` has at ``refs/heads/<head_ref>``, or ``None`` if absent/unreachable.

    A read-only probe (``git ls-remote``, by name or URL) that never mutates anything — the
    discovery step ``_wire_tracking`` needs to decide the tracking ref the same way whether or
    not this is a dry run.
    """
    try:
        output = git('ls-remote', source, f'refs/heads/{head_ref}').strip()
    except GitError:
        return None
    return output.split('\t', 1)[0] if output else None


def _nested(meta: dict[str, object], key: str, field: str) -> str:
    """``meta[key][field]`` as a string; '' when the object is missing (a deleted fork)."""
    value = meta.get(key)
    return str(value.get(field) or '') if isinstance(value, dict) else ''


def _viewer_can_push(repo: Path) -> bool:
    """Whether the gh viewer has write access to origin — what a maintainer-edit push requires.

    Failing to ask (gh offline, auth) degrades to False with a warning: the read-only PR ref
    still reviews fine, while a fork branch wired as pushable would just promise a push the
    server will refuse.
    """
    result = subprocess.run(
        ['gh', 'repo', 'view', '--json', 'viewerPermission'],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        logger.bind(stderr=result.stderr.strip()).warning('review: viewer permission unknown')
        return False
    return str(json.loads(result.stdout).get('viewerPermission')) in _PUSH_PERMISSIONS


def _check_remote(git: Git, remote: str, url: str, slug: str) -> None:
    """Refuse when ``remote`` already exists but names something other than the fork.

    An existing remote for the fork — accreted by a previous PR from the same contributor —
    is fine whatever URL shape it uses (ssh where we derived https, say): the slugs match.
    """
    if remote not in git('remote').split():
        return
    existing = git('remote', 'get-url', remote).strip()
    if existing != url and remote_slug(existing) != slug.lower():
        raise UserError(
            f"remote '{remote}' already points at {existing}, not {slug} — "
            f'rename or remove it first'
        )


def _wire_fork(
    git: Git, remote: str, url: str, head_ref: str, tracking: str, head_oid: str, number: int
) -> None:
    """Fetch the fork's head branch as ``tracking`` and, once that succeeds, persist ``remote``.

    Fetching by URL before the remote exists is the crash-safety (``_wire_pr_ref``'s pattern):
    a dead or foreign fork never lands a remote pointing at it. The remote then accretes
    deliberately — never swept, it keeps paying off on the contributor's next PR (an existing
    one has already passed ``_check_remote``, so it's fetched by name and left untouched).
    """
    known = remote in git('remote').split()
    _fetch_head(git, remote if known else url, head_ref, tracking, head_oid, number)
    if not known:
        git('remote', 'add', remote, url)
        logger.bind(remote=remote, url=url).info('review: remote add')


def _fetch_head(
    git: Git, source: str, head_ref: str, tracking: str, head_oid: str, number: int
) -> None:
    """Fetch ``refs/heads/<head_ref>`` from ``source`` as ``tracking``, verified as ``head_oid``.

    Trusts gh's ``headRefOid`` as the source of truth — a mismatch means a stale fetch (or a
    PR that moved mid-command) and is refused; a re-run resolves either.
    """
    git('fetch', source, f'+refs/heads/{head_ref}:refs/remotes/{tracking}')
    _verify(git, number, tracking, head_oid)


def _verify(git: Git, number: int, tracking: str, head_oid: str) -> None:
    if (fetched := git.rev_parse(tracking, short=False)) != head_oid:
        raise UserError(
            f'PR #{number}: fetched {tracking} is {fetched}, but gh reports headRefOid {head_oid}'
        )


def _wire_pr_ref(git: Git, number: int, head_oid: str, tracking: str) -> str:
    """Fetch ``refs/pull/<number>/head`` as ``tracking`` and verify it is ``head_oid``.

    Fetches the PR head into the tracking ref *first* — a targeted fetch that touches no config —
    then persists the fetch refspec (once, idempotent) so the PR head stays a real remote-tracking
    ref ``git status`` compares against on later fetches. Persisting only *after* a clean fetch is
    the crash-safety: a missing or foreign PR ref (the fetch fails) can't leave a dead refspec in
    ``remote.origin.fetch`` that bricks every future ``git fetch`` in the repo. Returns the
    tracking ref name.
    """
    spec = f'+refs/pull/{number}/head:refs/remotes/{tracking}'
    git('fetch', 'origin', spec)  # validate + create the ref without mutating config on failure
    try:
        existing = git('config', '--get-all', 'remote.origin.fetch').splitlines()
    except GitError:
        existing = []  # no fetch refspec configured yet
    if spec not in existing:
        git('config', '--add', 'remote.origin.fetch', spec)
    _verify(git, number, tracking, head_oid)
    return tracking


def _ensure_goal(
    git: Git,
    repo: Path,
    worktrees_root: Path,
    goal: str,
    number: int,
    head_oid: str,
    tracking: str,
) -> None:
    """
    Create ``<goal>/{human,agent}`` at ``head_oid`` tracking ``tracking``; reuse if present.

    Either way each branch is marked as PR ``number``'s (:data:`PR_MARKER`) — every run,
    not only the creating one, so a run interrupted before marking is repaired by the next.
    """
    if worktree_path(worktrees_root, goal, AGENT).resolve() not in registered_worktrees(git):
        add(repo, worktrees_root, goal=goal, actors=ACTORS, frm=head_oid, fetch=False)
        for actor in ACTORS:
            git('branch', f'--set-upstream-to={tracking}', branch(goal, actor))
    markers = _markers(git)
    marked = [
        b
        for b in (branch(goal, actor) for actor in ACTORS)
        if markers.get(b) != str(number) and git.ref_exists(f'refs/heads/{b}')
    ]
    for b in marked:
        git('config', f'branch.{b}.{PR_MARKER}', str(number))
    if marked:
        logger.bind(branches=marked, pr=number).info('review: marked')


def _prompt(
    prompts_dir: Path,
    meta: dict[str, object],
    goal: str,
    project: str,
    review_step: str | None = None,
    *,
    agent: Agent,
) -> str:
    """The review prompt: the no-publish guardrail plus a rendered template.

    Uses the project's ``prompts/review.md`` when present, else the packaged default (see
    :func:`chimera.commands.prompt.resolve`). Rendered with :class:`string.Template` (``$VAR``;
    unknown ``$`` left intact), so a template is plain text with a handful of holes — never a
    logic language.

    An explicit ``review_step`` against a template with no ``$REVIEW`` hole is refused rather
    than dropped: a flag that silently does nothing is the dead end the ``--dry`` preview and
    this refusal both exist to prevent. A template predating the hole is untouched otherwise.
    Unpassed, the step runs ``agent``'s own review skill on the PR.
    """
    template = resolve(prompts_dir, 'review')
    text = template.text
    if review_step is not None and 'REVIEW' not in Template(text).get_identifiers():
        raise UserError(
            f'{template.source} has no $REVIEW hole for --review to fill — '
            f'ch prompt show review prints it, ch prompt init review copies the default'
        )
    return GUARDRAIL + Template(text).safe_substitute(
        PR=meta['number'],
        PR_URL=meta['url'],
        PR_TITLE=meta['title'],
        BASE=meta['baseRefName'],
        GOAL=goal,
        PROJECT=project,
        REVIEW=review_step if review_step is not None else default_step(agent, meta['number']),
    )
