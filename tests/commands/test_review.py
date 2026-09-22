import json
import os
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from threading import Event
from pathlib import Path
from string import Template

import pytest
from giterator import GitError
from giterator.testing import Repo
from loguru import logger
from testfixtures import LogCapture, Replacer, ShouldRaise, TempDir, compare
from testfixtures.loguru import LoguruSource
from testfixtures.mock import Mock
from testfixtures.popen import MockPopen, PopenBehaviour

import chimera.__main__ as main
from chimera.commands import review as review_mod
from chimera.agents.registry import AgentSpec
from chimera.dry import Dry
from chimera.commands.agent import agent
from chimera.commands.prompt import PACKAGED, review_step
from chimera.commands.review import (
    ACCEPTED,
    GUARDRAIL,
    _PR_FIELDS,
    _check_pr_repo,
    _check_remote,
    _pr_argument,
    _pr_metadata,
    _prompt,
    _viewer_can_push,
    _wire_pr_ref,
    _wire_tracking,
    SLUG_PROMPT,
    ReviewResult,
    _existing_goal,
    _goal_names,
    _markers,
    _slug,
    _slug_cache,
    review,
)
from chimera.config import UserError
from chimera.git import Git, sibling_url
from chimera.commands.worktree.add import add
from chimera.worktrees import ACTORS, worktree_dirs
from chimera.agents import RunError, Tools
from chimera.agents.claude import Claude
from tests.cli import (
    Command,
    HeadlessRun,
    action_logs,
    capture_runs,
    mock_programs,
    register_other_harness,
)


@pytest.fixture(autouse=True)
def _unnamed(replace: Replacer) -> None:
    # no model answers unless a test says otherwise, so goals keep their bare pr-<N> name
    capture_runs(replace, RunError('no model in tests'))


def _origin_with_pr(tmpdir: TempDir, delete_branch: bool = True) -> tuple[Repo, str]:
    """An origin with PR #1's head on ``feature``, mirrored at ``refs/pull/1/head`` as
    GitHub always does. ``delete_branch`` (the default) then drops ``feature`` itself, so the
    head survives only as the PR ref — the common case once a same-repo PR branch is cleaned up.
    """
    origin = Repo.make(tmpdir / 'origin')
    origin.commit_content('seed')
    origin('checkout', '-q', '-b', 'feature')
    head = origin.commit_content('pr-work', short=False)
    origin('checkout', '-q', 'main')
    origin('update-ref', 'refs/pull/1/head', head)
    if delete_branch:
        origin('branch', '-q', '-D', 'feature')
    return origin, head


def _fork_pr(tmpdir: TempDir, delete_branch: bool = False) -> tuple[Repo, Repo, str]:
    """A cross-repo PR #1: ``fork`` carries the head on ``feature``; ``origin`` mirrors it at
    ``refs/pull/1/head`` (as GitHub always does, same-repo or not) without ever hosting the
    branch itself. ``delete_branch`` drops ``feature`` from the fork afterwards, simulating a
    contributor who deleted their branch post-merge — the PR ref is all that is left.
    """
    origin = Repo.make(tmpdir / 'origin')
    origin.commit_content('seed')
    fork = Repo.clone(origin.path, tmpdir / 'fork')
    fork('checkout', '-q', '-b', 'feature')
    head = fork.commit_content('pr-work', short=False)
    origin('fetch', '-q', str(fork.path), '+refs/heads/feature:refs/pull/1/head')
    if delete_branch:
        fork('checkout', '-q', 'main')
        fork('branch', '-q', '-D', 'feature')
    return origin, fork, head


def _packaged() -> str:
    return (PACKAGED / 'review.md').read_text()


def _meta(head: str, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        'number': 1,
        'headRefOid': head,
        'headRefName': 'feature',
        'baseRefName': 'main',
        'title': 'Fix the thing',
        'url': 'https://github.com/o/r/pull/1',
        'isCrossRepository': False,
        'maintainerCanModify': False,
        'state': 'OPEN',
        'headRepositoryOwner': {'login': 'o'},
        'headRepository': {'name': 'r'},
    }
    base.update(overrides)
    return base


def _fork_meta(head: str, **overrides: object) -> dict[str, object]:
    defaults: dict[str, object] = {
        'isCrossRepository': True,
        'maintainerCanModify': True,
        'headRepositoryOwner': {'login': 'alice'},
        'headRepository': {'name': 'fork'},
    }
    defaults.update(overrides)
    return _meta(head, **defaults)


def _stub_meta(replace: Replacer, meta: dict[str, object]) -> None:
    replace.in_module(_pr_metadata, lambda repo, pr: meta, module=review_mod)


_Launch = tuple[Path, str, str | None, Sequence[str], bool, AgentSpec, Path | None, Dry]


def _stub_agent(replace: Replacer) -> list[_Launch]:
    calls: list[_Launch] = []

    def record(
        worktree: Path,
        name: str,
        prompt: str | None = None,
        extra: Sequence[str] = (),
        dangerous: bool = False,
        spec: AgentSpec = AgentSpec(),
        context: Path | None = None,
        dry: Dry = Dry(),
    ) -> None:
        calls.append((worktree, name, prompt, extra, dangerous, spec, context, dry))

    replace.in_module(agent, record, module=review_mod)
    return calls


def _last_prompt(calls: list[_Launch]) -> str | None:
    """
    The prompt the most recent recorded launch was given.
    """
    return calls[-1][2]


def _cloned(tmpdir: TempDir) -> tuple[Path, str]:
    origin, head = _origin_with_pr(tmpdir)
    Git.clone(origin.path, tmpdir / 'clone')
    return tmpdir / 'clone', head


def test_review_builds_the_goal_tracking_the_pr_and_launches(
    tmpdir: TempDir, replace: Replacer
) -> None:
    repo, head = _cloned(tmpdir)
    worktrees = tmpdir / 'wt'
    meta = _meta(head)
    _stub_meta(replace, meta)
    calls = _stub_agent(replace)
    compare(
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
        expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent', _last_prompt(calls)),
    )
    git = Git(repo)
    # both actor branches sit on the verified PR head…
    compare(git.rev_parse('pr-1/agent', short=False), expected=head)
    compare(git.rev_parse('pr-1/human', short=False), expected=head)
    # …and track the PR
    compare(
        git('rev-parse', '--abbrev-ref', 'pr-1/agent@{upstream}').strip(), expected='origin/pr/1'
    )
    compare(
        git('rev-parse', '--abbrev-ref', 'pr-1/human@{upstream}').strip(), expected='origin/pr/1'
    )
    # the agent's worktree is checked out on the PR head, launched on the guardrailed prompt
    compare(Git(worktrees / 'pr-1@agent')('rev-parse', 'HEAD').strip(), expected=head)
    expected_prompt = GUARDRAIL + Template(_packaged()).safe_substitute(
        PR=1,
        PR_URL=meta['url'],
        PR_TITLE=meta['title'],
        BASE='main',
        GOAL='pr-1',
        PROJECT='proj',
        REVIEW=review_step(Claude(), 1),
    )
    compare(
        calls,
        expected=[
            (
                worktrees / 'pr-1@agent',
                'proj@pr-1@agent',
                expected_prompt,
                (),
                False,
                AgentSpec(),
                None,
                Dry(),
            )
        ],
    )


def test_review_keys_the_context_by_the_resolved_session_name(
    tmpdir: TempDir, replace: Replacer
) -> None:
    repo, head = _cloned(tmpdir)
    worktrees = tmpdir / 'wt'
    meta = _meta(head)
    _stub_meta(replace, meta)
    calls = _stub_agent(replace)
    names: list[str] = []

    def factory(name: str, goal: str) -> Path:
        names.append(name)
        return tmpdir / 'ctx.md'

    # a URL argument still keys the context by the goal gh resolves, never the raw argument
    url = 'https://github.com/o/r/pull/1'
    review(repo, worktrees, 'proj', tmpdir / 'prompts', url, context=factory)
    compare(names, expected=['proj@pr-1@agent'])
    expected_prompt = GUARDRAIL + Template(_packaged()).safe_substitute(
        PR=1,
        PR_URL=meta['url'],
        PR_TITLE=meta['title'],
        BASE='main',
        GOAL='pr-1',
        PROJECT='proj',
        REVIEW=review_step(Claude(), 1),
    )
    compare(
        calls,
        expected=[
            (
                worktrees / 'pr-1@agent',
                'proj@pr-1@agent',
                expected_prompt,
                (),
                False,
                AgentSpec(),
                tmpdir / 'ctx.md',
                Dry(),
            )
        ],
    )


def test_review_logs_the_goal_refs(tmpdir: TempDir, replace: Replacer) -> None:
    repo, head = _cloned(tmpdir)
    worktrees = tmpdir / 'wt'
    _stub_meta(replace, _meta(head))
    _stub_agent(replace)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1')
    log.check(
        (
            'review: tracking',
            {'tracking': 'origin/pr/1', 'reason': 'head branch not on origin'},
        ),
        ('review: goal', {'goal': 'pr-1', 'named': 'fallback', 'error': 'no model in tests'}),
        ('review: marked', {'branches': ['pr-1/human', 'pr-1/agent'], 'pr': 1}),
        (
            'review: refs',
            {
                'goal': 'pr-1',
                'git': {'before': {}, 'after': {'pr-1/human': head, 'pr-1/agent': head}},
                'worktree': str(worktrees / 'pr-1@agent'),
            },
        ),
    )


def test_review_is_idempotent(tmpdir: TempDir, replace: Replacer) -> None:
    repo, head = _cloned(tmpdir)
    worktrees = tmpdir / 'wt'
    _stub_meta(replace, _meta(head))
    calls = _stub_agent(replace)
    review(repo, worktrees, 'proj', tmpdir / 'prompts', '1')
    git = Git(repo)
    branches, fetch = git.branches(), git('config', '--get-all', 'remote.origin.fetch')
    compare(
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
        expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent', _last_prompt(calls)),
    )
    compare(git.branches(), expected=branches)  # no new branches on a re-run
    compare(git('config', '--get-all', 'remote.origin.fetch'), expected=fetch)  # refspec added once


class TestGoalName:
    def test_a_new_goal_is_named_by_the_small_model(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head, body='Retries were masking a race.'))
        calls = _stub_agent(replace)
        runs = capture_runs(replace, 'fix-flaky-tests\n')
        named: list[tuple[str, str]] = []

        def factory(name: str, goal: str) -> None:
            named.append((name, goal))

        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', context=factory),
            expected=ReviewResult(
                'pr-1-fix-flaky-tests',
                1,
                worktrees / 'pr-1-fix-flaky-tests@agent',
                _last_prompt(calls),
            ),
        )
        compare(
            runs,
            expected=[
                HeadlessRun(
                    'claude',
                    repo,
                    'review',
                    SLUG_PROMPT,
                    'Fix the thing\n\nRetries were masking a race.',
                    'haiku',
                    Tools.NONE,
                    True,
                    60.0,
                )
            ],
        )
        assert Git(repo).ref_exists('refs/heads/pr-1-fix-flaky-tests/human')
        compare(named, expected=[('proj@pr-1-fix-flaky-tests@agent', 'pr-1-fix-flaky-tests')])

    def test_the_model_names_it_while_the_pr_is_fetched(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        naming, fetching = Event(), Event()
        overlapped: list[bool] = []

        def run(self: Claude, *args: object, **kw: object) -> str:
            naming.set()
            overlapped.append(fetching.wait(5))
            return 'fix-the-thing'

        def wire(git: Git, repo: Path, meta: dict[str, object], dry: Dry) -> str:
            fetching.set()
            overlapped.append(naming.wait(5))
            return _wire_tracking(git, repo, meta, dry)

        replace.on_class(Claude.run, run)
        replace.in_module(_wire_tracking, wire, module=review_mod)
        result = review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(overlapped, expected=[True, True])
        compare(
            result,
            expected=ReviewResult(
                'pr-1-fix-the-thing', 1, tmpdir / 'wt' / 'pr-1-fix-the-thing@agent'
            ),
        )

    def test_a_fetch_that_fails_cancels_the_model_run(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        naming = Event()
        cancelled: list[bool] = []

        def run(self: Claude, *args: object, cancel: Event, **kw: object) -> str:
            naming.set()
            cancelled.append(cancel.wait(5))
            raise RunError('claude run was cancelled')

        def wire(git: Git, repo: Path, meta: dict[str, object], dry: Dry) -> str:
            assert naming.wait(5)
            raise UserError('origin is unreachable')

        replace.on_class(Claude.run, run)
        replace.in_module(_wire_tracking, wire, module=review_mod)
        with ShouldRaise(UserError('origin is unreachable')):
            review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(cancelled, expected=[True])  # told to stop, and waited for, before the raise
        compare(_goal_names(Git(repo), tmpdir / 'wt'), expected=set())

    def test_an_interrupt_after_the_fetch_cancels_the_model_run(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        cancelled: list[bool] = []

        def run(self: Claude, *args: object, cancel: Event, **kw: object) -> str:
            cancelled.append(cancel.wait(5))
            raise RunError('claude run was cancelled')

        def interrupted(self: Future[str], timeout: float | None = None) -> None:
            raise KeyboardInterrupt()

        replace.on_class(Claude.run, run)
        replace.on_class(Future.exception, interrupted)
        with ShouldRaise(KeyboardInterrupt()):
            review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(cancelled, expected=[True])

    def test_a_name_the_model_gave_survives_a_failed_fetch(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        named = Event()

        def run(self: Claude, *args: object, **kw: object) -> str:
            named.set()
            return 'fix-the-thing'

        def wire(git: Git, repo: Path, meta: dict[str, object], dry: Dry) -> str:
            assert named.wait(5)
            raise UserError('origin is unreachable')

        replace.on_class(Claude.run, run)
        with Replacer() as failing:
            failing.in_module(_wire_tracking, wire, module=review_mod)
            with ShouldRaise(UserError('origin is unreachable')):
                review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        runs = capture_runs(replace, 'a-different-name')  # the retry must not ask again
        result = review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(
            result,
            expected=ReviewResult(
                'pr-1-fix-the-thing', 1, tmpdir / 'wt' / 'pr-1-fix-the-thing@agent'
            ),
        )
        compare(runs, expected=[])

    def test_a_name_that_cannot_be_kept_never_hides_the_fetch_failure(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        named = Event()
        (_slug_cache(Git(repo), 1).parent.parent).write_text('in the way of the cache dir')

        def run(self: Claude, *args: object, **kw: object) -> str:
            named.set()
            return 'fix-the-thing'

        def wire(git: Git, repo: Path, meta: dict[str, object], dry: Dry) -> str:
            assert named.wait(5)
            raise UserError('origin is unreachable')

        replace.on_class(Claude.run, run)
        replace.in_module(_wire_tracking, wire, module=review_mod)
        with LogCapture(LoguruSource(('message',), level='WARNING')) as log:
            with ShouldRaise(UserError('origin is unreachable')):
                review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        log.check('review: slug not cached')

    def test_a_name_that_cannot_be_kept_still_names_the_review(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        (_slug_cache(Git(repo), 1).parent.parent).write_text('in the way of the cache dir')
        capture_runs(replace, 'fix-the-thing')
        with LogCapture(LoguruSource(('message',), level='WARNING')) as log:
            result = review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(
            result,
            expected=ReviewResult(
                'pr-1-fix-the-thing', 1, tmpdir / 'wt' / 'pr-1-fix-the-thing@agent'
            ),
        )
        log.check('review: tracking', 'review: slug not cached')

    def test_the_models_run_logs_under_the_commands_context(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))

        def run(self: Claude, *args: object, **kw: object) -> str:
            logger.info('agent: run')
            return 'fix-the-thing'

        replace.on_class(Claude.run, run)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            with logger.contextualize(goal='from-the-command'):
                review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', dry=Dry(True))
        assert ('agent: run', {'goal': 'from-the-command'}) in log.actual()

    def test_the_spec_harness_names_it(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        register_other_harness(replace)
        runs = capture_runs(replace, 'fix-the-thing')
        review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', spec=AgentSpec('other'))
        compare(
            runs,
            expected=[
                HeadlessRun(
                    'other',
                    repo,
                    'review',
                    SLUG_PROMPT,
                    'Fix the thing',
                    'tiny',
                    Tools.NONE,
                    True,
                    60.0,
                )
            ],
        )

    def test_an_unusable_reply_falls_back_to_the_bare_name(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        capture_runs(replace, 'Sure! How about: fix-the-thing')
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            result = review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(result, expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent'))
        log.check(
            (
                'review: tracking',
                {'tracking': 'origin/pr/1', 'reason': 'head branch not on origin'},
            ),
            (
                'review: goal',
                {'goal': 'pr-1', 'named': 'fallback', 'reply': 'Sure! How about: fix-the-thing'},
            ),
            ('review: marked', {'branches': ['pr-1/human', 'pr-1/agent'], 'pr': 1}),
            (
                'review: refs',
                {
                    'goal': 'pr-1',
                    'git': {'before': {}, 'after': {'pr-1/human': head, 'pr-1/agent': head}},
                    'worktree': str(worktrees / 'pr-1@agent'),
                },
            ),
        )

    def test_a_slow_model_is_given_up_on(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        runs = capture_runs(replace, RunError('claude did not finish within 60s'))
        worktrees = tmpdir / 'wt'
        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', launch=False),
            expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent'),
        )
        compare(
            runs,
            expected=[
                HeadlessRun(
                    'claude',
                    repo,
                    'review',
                    SLUG_PROMPT,
                    'Fix the thing',
                    'haiku',
                    Tools.NONE,
                    True,
                    60.0,
                )
            ],
        )

    def test_an_existing_bare_goal_is_reused_without_asking(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        calls = _stub_agent(replace)
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1')  # no model: bare pr-1
        runs = capture_runs(replace, 'fix-the-thing')
        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
            expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent', _last_prompt(calls)),
        )
        compare(runs, expected=[])

    def test_a_retitled_pr_keeps_its_goal(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        calls = _stub_agent(replace)
        capture_runs(replace, 'fix-the-thing')
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1')
        _stub_meta(replace, _meta(head, title='Rework the whole approach'))
        runs = capture_runs(replace, 'rework-the-approach')
        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
            expected=ReviewResult(
                'pr-1-fix-the-thing', 1, worktrees / 'pr-1-fix-the-thing@agent', _last_prompt(calls)
            ),
        )
        compare(runs, expected=[])
        compare(worktree_dirs(worktrees), expected=[worktrees / 'pr-1-fix-the-thing@agent'])

    def test_dry_previews_the_name_the_real_run_creates(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        capture_runs(replace, 'fix-the-thing')
        previewed = review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', dry=Dry(True))
        runs = capture_runs(replace, 'a-different-name')  # a fresh answer would differ
        compare(review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'), expected=previewed)
        compare(runs, expected=[])
        cache = Path(Git(repo)('rev-parse', '--path-format=absolute', '--git-common-dir').strip())
        assert not (cache / 'chimera' / 'review' / '1').exists()  # consumed by the real run

    def test_a_changed_pr_renames_a_preview(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        calls = _stub_agent(replace)
        capture_runs(replace, 'fix-the-thing')
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', dry=Dry(True))
        _stub_meta(replace, _meta(head, title='Rework the whole approach'))
        capture_runs(replace, 'rework-the-approach')
        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
            expected=ReviewResult(
                'pr-1-rework-the-approach',
                1,
                worktrees / 'pr-1-rework-the-approach@agent',
                _last_prompt(calls),
            ),
        )

    def test_a_minted_name_never_adopts_someone_elses_goal(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        _stub_agent(replace)
        git = Git(repo)
        git('branch', 'pr-1-fix-the-thing/agent', 'main')  # ch goal start: their own work
        own = git.rev_parse('pr-1-fix-the-thing/agent', short=False)
        capture_runs(replace, 'fix-the-thing')
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            result = review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', launch=False)
        compare(result, expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent'))
        log.check(
            (
                'review: tracking',
                {'tracking': 'origin/pr/1', 'reason': 'head branch not on origin'},
            ),
            ('review: goal', {'goal': 'pr-1', 'named': 'fallback', 'taken': 'pr-1-fix-the-thing'}),
            ('review: marked', {'branches': ['pr-1/human', 'pr-1/agent'], 'pr': 1}),
            (
                'review: refs',
                {
                    'goal': 'pr-1',
                    'git': {'before': {}, 'after': {'pr-1/human': head, 'pr-1/agent': head}},
                    'worktree': str(worktrees / 'pr-1@agent'),
                },
            ),
        )
        compare(git.rev_parse('pr-1-fix-the-thing/agent', short=False), expected=own)
        compare(_markers(git), expected={'pr-1/human': '1', 'pr-1/agent': '1'})

    def test_an_interrupted_run_is_resumed_and_marked(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        worktrees = tmpdir / 'wt'
        _stub_meta(replace, _meta(head))
        calls = _stub_agent(replace)
        capture_runs(replace, 'fix-the-thing')
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', dry=Dry(True))  # caches it
        add(repo, worktrees, goal='pr-1-fix-the-thing', actors=ACTORS, frm=head, fetch=False)
        runs = capture_runs(replace, 'a-different-name')  # died before marking anything
        compare(
            review(repo, worktrees, 'proj', tmpdir / 'prompts', '1'),
            expected=ReviewResult(
                'pr-1-fix-the-thing', 1, worktrees / 'pr-1-fix-the-thing@agent', _last_prompt(calls)
            ),
        )
        compare(runs, expected=[])
        git = Git(repo)
        compare(_existing_goal(git, _goal_names(git, worktrees), 1), expected='pr-1-fix-the-thing')


def _marked(git_repo: Repo, branch_name: str, number: int) -> None:
    """
    Make ``branch_name``, marked as PR ``number``'s the way review marks its branches.
    """
    git_repo('branch', branch_name)
    git_repo('config', f'branch.{branch_name}.chimera-pr', str(number))


class TestExistingGoal:
    def _existing(self, tmpdir: TempDir, git_repo: Repo) -> str | None:
        git = Git(git_repo.path)
        return _existing_goal(git, _goal_names(git, tmpdir / 'wt'), 12)

    def test_none(self, tmpdir: TempDir, git_repo: Repo) -> None:
        assert self._existing(tmpdir, git_repo) is None

    def test_a_bare_branch_counts_by_name(self, tmpdir: TempDir, git_repo: Repo) -> None:
        git_repo('branch', 'pr-12/human')
        compare(self._existing(tmpdir, git_repo), expected='pr-12')

    def test_a_bare_worktree_with_no_branch(self, tmpdir: TempDir, git_repo: Repo) -> None:
        tmpdir.makedir('wt/pr-12@agent')
        compare(self._existing(tmpdir, git_repo), expected='pr-12')

    def test_a_slugged_goal_marked_for_the_pr(self, tmpdir: TempDir, git_repo: Repo) -> None:
        _marked(git_repo, 'pr-12-fix-it/agent', 12)
        compare(self._existing(tmpdir, git_repo), expected='pr-12-fix-it')

    def test_never_someone_elses_goal_sharing_the_prefix(
        self, tmpdir: TempDir, git_repo: Repo
    ) -> None:
        git_repo('branch', 'pr-12-followup/agent')  # ch goal start: carries no marker
        tmpdir.makedir('wt/pr-12-followup@agent')
        _marked(git_repo, 'pr-12-other/agent', 13)
        assert self._existing(tmpdir, git_repo) is None

    def test_never_a_longer_number(self, tmpdir: TempDir, git_repo: Repo) -> None:
        _marked(git_repo, 'pr-123-fix-it/agent', 12)  # marked, but not named for PR 12
        git_repo('branch', 'pr-123/human')
        tmpdir.makedir('wt/pr-123@agent')
        assert self._existing(tmpdir, git_repo) is None

    def test_a_branch_merely_sharing_the_prefix(self, tmpdir: TempDir, git_repo: Repo) -> None:
        git_repo('branch', 'pr-12')  # no actor: not a goal branch
        assert self._existing(tmpdir, git_repo) is None

    def test_an_ambiguous_branch_name_still_counts(self, tmpdir: TempDir, git_repo: Repo) -> None:
        git_repo('tag', 'pr-12/human')  # makes refname:short print heads/pr-12/human
        git_repo('branch', 'pr-12/human')
        compare(self._existing(tmpdir, git_repo), expected='pr-12')

    def test_several_take_the_first_loudly(self, tmpdir: TempDir, git_repo: Repo) -> None:
        _marked(git_repo, 'pr-12-fix-it/agent', 12)
        git_repo('branch', 'pr-12/human')
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(self._existing(tmpdir, git_repo), expected='pr-12')
        log.check(
            (
                'review: several goals for one PR',
                {'candidates': ['pr-12', 'pr-12-fix-it'], 'goal': 'pr-12'},
            )
        )


class TestSlug:
    @pytest.mark.parametrize(
        'reply, expected',
        [
            ('fix-flaky-tests', 'fix-flaky-tests'),
            ('  `Fix-Flaky-Tests`\n', 'fix-flaky-tests'),
            ('"add-py314-support"', 'add-py314-support'),
            ('one-two-three-four', 'one-two-three-four'),
        ],
    )
    def test_accepts(self, reply: str, expected: str) -> None:
        compare(_slug(reply, 12), expected=expected)

    @pytest.mark.parametrize(
        'reply',
        [
            '',
            'fix',  # one word
            'one-two-three-four-five',
            'extraordinarily-comprehensive-refactor',  # over 30 chars
            'pr-fix-thing',
            'fix-12-thing',  # the number is already in the goal
            'fix_thing',
            'fix thing',
            'fix-thing\nbecause reasons',
            'fix--thing',
            '-fix-thing',
        ],
    )
    def test_refuses(self, reply: str) -> None:
        assert _slug(reply, 12) is None


def test_review_lands_the_human_branch_in_place(tmpdir: TempDir, replace: Replacer) -> None:
    repo, head = _cloned(tmpdir)
    _stub_meta(replace, _meta(head))
    _stub_agent(replace)
    review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', into=repo)
    compare(Git(repo)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='pr-1/human')


def test_review_without_launch_stops_after_the_checkout(tmpdir: TempDir, replace: Replacer) -> None:
    repo, head = _cloned(tmpdir)
    worktrees = tmpdir / 'wt'
    _stub_meta(replace, _meta(head))
    calls = _stub_agent(replace)
    compare(
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', into=repo, launch=False),
        expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent'),
    )
    git = Git(repo)
    # the goal stands ready — branches on the PR head, human landed in place — but no agent ran
    compare(git.rev_parse('pr-1/agent', short=False), expected=head)
    compare(git('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='pr-1/human')
    compare(calls, expected=[])


def test_review_without_launch_refuses_agent_flags(tmpdir: TempDir) -> None:
    refused = UserError(
        '--no-agent launches no agent, so --dangerous, --review and "-- …" have '
        'nothing to apply to.'
    )
    with ShouldRaise(refused):
        review(tmpdir / 'r', tmpdir / 'wt', 'proj', tmpdir / 'p', '1', launch=False, dangerous=True)
    with ShouldRaise(refused):
        review(tmpdir / 'r', tmpdir / 'wt', 'proj', tmpdir / 'p', '1', launch=False, extra=['-c'])


def test_review_refuses_without_an_origin(tmpdir: TempDir, replace: Replacer) -> None:
    repo = Repo.make(tmpdir / 'r')  # no remotes at all
    repo.commit_content('seed')
    worktrees = tmpdir / 'wt'
    unreached = Mock(side_effect=AssertionError('should not be reached'))
    replace.in_module(_pr_metadata, unreached, module=review_mod)  # refusal precedes any gh call
    with ShouldRaise(
        UserError(
            "project 'proj' has no origin to fetch a PR from — "
            'publish it first: ch project push <url>'
        )
    ):
        review(repo.path, worktrees, 'proj', tmpdir / 'prompts', '1')
    assert not worktrees.exists()


def test_prompt_prefers_a_project_override(tmpdir: TempDir) -> None:
    (tmpdir.makedir('prompts') / 'review.md').write_text('Custom review of #$PR in $PROJECT.\n')
    compare(
        _prompt(tmpdir / 'prompts', _meta('deadbeef'), 'pr-1', 'proj', agent=Claude()),
        expected=GUARDRAIL + 'Custom review of #1 in proj.\n',
    )


def test_prompt_uses_the_packaged_default_without_an_override(tmpdir: TempDir) -> None:
    meta = _meta('deadbeef')
    compare(
        _prompt(tmpdir / 'absent', meta, 'pr-1', 'proj', agent=Claude()),
        expected=GUARDRAIL
        + Template(_packaged()).safe_substitute(
            PR=1,
            PR_URL=meta['url'],
            PR_TITLE=meta['title'],
            BASE='main',
            GOAL='pr-1',
            PROJECT='proj',
            REVIEW=review_step(Claude(), 1),
        ),
    )


class TestReviewStep:
    def test_it_fills_the_hole_the_default_step_would(self, tmpdir: TempDir) -> None:
        meta = _meta('deadbeef')
        compare(
            _prompt(
                tmpdir / 'absent', meta, 'pr-1', 'proj', 'Run `/security-review`.', agent=Claude()
            ),
            expected=GUARDRAIL
            + Template(_packaged()).safe_substitute(
                PR=1,
                PR_URL=meta['url'],
                PR_TITLE=meta['title'],
                BASE='main',
                GOAL='pr-1',
                PROJECT='proj',
                REVIEW='Run `/security-review`.',
            ),
        )

    def test_a_project_template_can_take_it_too(self, tmpdir: TempDir) -> None:
        (tmpdir.makedir('prompts') / 'review.md').write_text('#$PR: $REVIEW\n')
        compare(
            _prompt(
                tmpdir / 'prompts',
                _meta('deadbeef'),
                'pr-1',
                'proj',
                'Read it twice.',
                agent=Claude(),
            ),
            expected=GUARDRAIL + '#1: Read it twice.\n',
        )

    def test_a_template_without_the_hole_refuses_rather_than_drop_it(self, tmpdir: TempDir) -> None:
        override = tmpdir.makedir('prompts') / 'review.md'
        override.write_text('Review #$PR, however you like.\n')
        with ShouldRaise(
            UserError(
                f'{override} has no $REVIEW hole for --review to fill — '
                f'ch prompt show review prints it, ch prompt init review copies the default'
            )
        ):
            _prompt(
                tmpdir / 'prompts',
                _meta('deadbeef'),
                'pr-1',
                'proj',
                'Read it twice.',
                agent=Claude(),
            )

    def test_such_a_template_still_renders_without_the_flag(self, tmpdir: TempDir) -> None:
        (tmpdir.makedir('prompts') / 'review.md').write_text('Review #$PR, however you like.\n')
        compare(
            _prompt(tmpdir / 'prompts', _meta('deadbeef'), 'pr-1', 'proj', agent=Claude()),
            expected=GUARDRAIL + 'Review #1, however you like.\n',
        )

    def test_the_default_is_the_spec_harness_own_skill(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        repo, head = _cloned(tmpdir)
        _stub_meta(replace, _meta(head))
        calls = _stub_agent(replace)
        register_other_harness(replace)
        capture_runs(replace, 'fix-the-thing')
        review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', '1', spec=AgentSpec('other'))
        [(_, _, prompt, *_)] = calls
        assert prompt is not None
        assert "1. Run `/audit high 1` to gather the PR's diff" in prompt
        assert '"`audit` is not available here — reviewed by hand"' in prompt

    def test_review_launches_the_agent_on_it(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        meta = _meta(head)
        _stub_meta(replace, meta)
        calls = _stub_agent(replace)
        worktrees = tmpdir / 'wt'
        review(repo, worktrees, 'proj', tmpdir / 'prompts', '1', review_step='Skim it.')
        compare(
            calls,
            expected=[
                (
                    worktrees / 'pr-1@agent',
                    'proj@pr-1@agent',
                    _prompt(tmpdir / 'prompts', meta, 'pr-1', 'proj', 'Skim it.', agent=Claude()),
                    (),
                    False,
                    AgentSpec(),
                    None,
                    Dry(),
                )
            ],
        )


def test_pr_metadata_parses_gh_json(tmpdir: TempDir, replace: Replacer) -> None:
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_command(f'gh pr view 7 --json {_PR_FIELDS}', stdout=b'{"number": 7, "title": "t"}')
    compare(_pr_metadata(tmpdir.path, '7'), expected={'number': 7, 'title': 't'})


def test_pr_metadata_raises_on_gh_failure(tmpdir: TempDir, replace: Replacer) -> None:
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_command(
        f'gh pr view 999 --json {_PR_FIELDS}',
        stderr=b'no pull requests found',
        returncode=1,
    )
    with ShouldRaise(UserError('gh pr view 999 failed: no pull requests found')):
        _pr_metadata(tmpdir.path, '999')


def test_wire_pr_ref_verifies_against_head_oid(tmpdir: TempDir) -> None:
    repo, head = _cloned(tmpdir)
    git = Git(repo)
    compare(_wire_pr_ref(git, 1, head, 'origin/pr/1'), expected='origin/pr/1')
    compare(git.rev_parse('origin/pr/1', short=False), expected=head)


def test_wire_pr_ref_adds_a_refspec_when_none_configured(tmpdir: TempDir) -> None:
    origin, head = _origin_with_pr(tmpdir)
    git = Git(Repo.make(tmpdir / 'r').path)
    git('remote', 'add', 'origin', str(origin.path))
    git('config', '--unset-all', 'remote.origin.fetch')  # no fetch refspec at all
    compare(_wire_pr_ref(git, 1, head, 'origin/pr/1'), expected='origin/pr/1')
    compare(git.rev_parse('origin/pr/1', short=False), expected=head)


def test_wire_pr_ref_leaves_config_clean_when_the_pr_ref_is_missing(tmpdir: TempDir) -> None:
    repo, head = _cloned(tmpdir)
    git = Git(repo)
    before = git('config', '--get-all', 'remote.origin.fetch')
    with ShouldRaise(GitError, match='refs/pull/9/head'):
        _wire_pr_ref(git, 9, head, 'origin/pr/9')  # origin has no PR #9
    # the failed fetch must not have persisted a dead refspec that bricks future fetches
    compare(git('config', '--get-all', 'remote.origin.fetch'), expected=before)
    git('fetch', '--prune', 'origin')  # proves origin is still fetchable


def test_wire_tracking_tracks_the_origin_head_branch_when_reachable(tmpdir: TempDir) -> None:
    origin, head = _origin_with_pr(tmpdir, delete_branch=False)
    repo = tmpdir / 'clone'
    Git.clone(origin.path, repo)
    git = Git(repo)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(git, repo, _meta(head), Dry()), expected='origin/feature')
    compare(git.rev_parse('origin/feature', short=False), expected=head)
    log.check(
        ('review: tracking', {'tracking': 'origin/feature', 'reason': 'same-repo head branch'}),
    )


def test_wire_tracking_falls_back_when_the_head_branch_is_gone(tmpdir: TempDir) -> None:
    repo, head = _cloned(tmpdir)  # _origin_with_pr's default: 'feature' deleted post-merge
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(Git(repo), repo, _meta(head), Dry()), expected='origin/pr/1')
    log.check(
        ('review: tracking', {'tracking': 'origin/pr/1', 'reason': 'head branch not on origin'}),
    )


def test_wire_tracking_falls_back_without_maintainer_edits(
    tmpdir: TempDir, replace: Replacer
) -> None:
    repo, head = _cloned(tmpdir)
    unreached = Mock(side_effect=AssertionError('should not be reached'))
    replace.in_module(_viewer_can_push, unreached, module=review_mod)  # refused before any gh call
    meta = _fork_meta(head, maintainerCanModify=False)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(Git(repo), repo, meta, Dry()), expected='origin/pr/1')
    log.check(
        (
            'review: tracking',
            {'tracking': 'origin/pr/1', 'reason': 'fork PR without maintainer edits'},
        ),
    )


def test_wire_tracking_falls_back_without_push_access(tmpdir: TempDir, replace: Replacer) -> None:
    repo, head = _cloned(tmpdir)
    replace.in_module(_viewer_can_push, lambda repo: False, module=review_mod)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(Git(repo), repo, _fork_meta(head), Dry()), expected='origin/pr/1')
    log.check(
        ('review: tracking', {'tracking': 'origin/pr/1', 'reason': 'no write access to origin'}),
    )


def test_wire_tracking_falls_back_when_fork_identity_unknown(
    tmpdir: TempDir, replace: Replacer
) -> None:
    repo, head = _cloned(tmpdir)
    replace.in_module(_viewer_can_push, lambda repo: True, module=review_mod)
    meta = _fork_meta(head, headRepository=None)  # the fork was deleted after the PR was opened
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(Git(repo), repo, meta, Dry()), expected='origin/pr/1')
    log.check(
        ('review: tracking', {'tracking': 'origin/pr/1', 'reason': 'fork identity unknown'}),
    )


def test_wire_tracking_falls_back_when_the_fork_is_unreachable(
    tmpdir: TempDir, replace: Replacer
) -> None:
    repo, head = _cloned(tmpdir)
    replace.in_module(_viewer_can_push, lambda repo: True, module=review_mod)
    replace.in_module(
        sibling_url, lambda url, slug: str(tmpdir / 'no-such-fork'), module=review_mod
    )
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(Git(repo), repo, _fork_meta(head), Dry()), expected='origin/pr/1')
    log.check(
        (
            'review: tracking',
            {
                'tracking': 'origin/pr/1',
                'reason': 'fork branch not reachable at the expected head',
            },
        ),
    )


def test_wire_tracking_falls_back_when_the_fork_branch_is_gone(
    tmpdir: TempDir, replace: Replacer
) -> None:
    origin, fork, head = _fork_pr(tmpdir, delete_branch=True)
    repo = tmpdir / 'clone'
    Git.clone(origin.path, repo)
    replace.in_module(_viewer_can_push, lambda repo: True, module=review_mod)
    replace.in_module(sibling_url, lambda url, slug: str(fork.path), module=review_mod)
    compare(_wire_tracking(Git(repo), repo, _fork_meta(head), Dry()), expected='origin/pr/1')


def test_wire_tracking_wires_a_named_remote_for_a_pushable_fork(
    tmpdir: TempDir, replace: Replacer
) -> None:
    origin, fork, head = _fork_pr(tmpdir)
    repo = tmpdir / 'clone'
    Git.clone(origin.path, repo)
    git = Git(repo)
    replace.in_module(_viewer_can_push, lambda repo: True, module=review_mod)
    replace.in_module(sibling_url, lambda url, slug: str(fork.path), module=review_mod)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(git, repo, _fork_meta(head), Dry()), expected='alice/feature')
    compare(git('remote', 'get-url', 'alice').strip(), expected=str(fork.path))
    compare(git.rev_parse('alice/feature', short=False), expected=head)
    log.check(
        ('review: remote add', {'remote': 'alice', 'url': str(fork.path)}),
        (
            'review: tracking',
            {'tracking': 'alice/feature', 'reason': 'maintainer-editable fork'},
        ),
    )


def test_wire_tracking_reuses_an_existing_fork_remote(tmpdir: TempDir, replace: Replacer) -> None:
    origin, fork, head = _fork_pr(tmpdir)
    repo = tmpdir / 'clone'
    Git.clone(origin.path, repo)
    git = Git(repo)
    replace.in_module(_viewer_can_push, lambda repo: True, module=review_mod)
    replace.in_module(sibling_url, lambda url, slug: str(fork.path), module=review_mod)
    compare(_wire_tracking(git, repo, _fork_meta(head), Dry()), expected='alice/feature')
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(_wire_tracking(git, repo, _fork_meta(head), Dry()), expected='alice/feature')
    compare(git('remote').split().count('alice'), expected=1)  # accreted once, never duplicated
    log.check(  # no 'review: remote add' the second time — the remote already existed
        (
            'review: tracking',
            {'tracking': 'alice/feature', 'reason': 'maintainer-editable fork'},
        ),
    )


def test_check_remote_allows_a_matching_remote_by_slug(tmpdir: TempDir) -> None:
    git = Git(Repo.make(tmpdir / 'r').path)
    git('remote', 'add', 'alice', 'git@example.com:alice/fork.git')  # ssh where we'd derive https
    assert _check_remote(git, 'alice', 'https://example.com/alice/fork.git', 'alice/fork') is None


def test_check_remote_refuses_a_conflicting_remote(tmpdir: TempDir) -> None:
    git = Git(Repo.make(tmpdir / 'r').path)
    git('remote', 'add', 'alice', 'https://example.com/someone-else/other.git')
    with ShouldRaise(
        UserError(
            "remote 'alice' already points at https://example.com/someone-else/other.git, "
            'not alice/fork — rename or remove it first'
        )
    ):
        _check_remote(git, 'alice', 'https://example.com/alice/fork.git', 'alice/fork')


def test_viewer_can_push_true_for_write_access(tmpdir: TempDir, replace: Replacer) -> None:
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_command(
        'gh repo view --json viewerPermission', stdout=b'{"viewerPermission": "WRITE"}'
    )
    assert _viewer_can_push(tmpdir.path) is True


def test_viewer_can_push_false_for_read_access(tmpdir: TempDir, replace: Replacer) -> None:
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_command(
        'gh repo view --json viewerPermission', stdout=b'{"viewerPermission": "READ"}'
    )
    assert _viewer_can_push(tmpdir.path) is False


def test_viewer_can_push_false_and_warns_when_gh_fails(tmpdir: TempDir, replace: Replacer) -> None:
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_command('gh repo view --json viewerPermission', stderr=b'not logged in', returncode=1)
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        assert _viewer_can_push(tmpdir.path) is False
    log.check(
        ('review: viewer permission unknown', {'stderr': 'not logged in'}),
    )


def _repo_with_origin(tmpdir: TempDir, origin_url: str) -> Git:
    git = Git(Repo.make(tmpdir / 'r').path)
    git('remote', 'add', 'origin', origin_url)
    return git


def test_check_pr_repo_refuses_a_url_for_another_repo(tmpdir: TempDir) -> None:
    git = _repo_with_origin(tmpdir, 'https://github.com/chimera-orchestration/chimera-ai.git')
    with ShouldRaise(
        UserError(
            "PR is on simplistix/giterator, but project 'chimera' tracks "
            'chimera-orchestration/chimera-ai — run ch review from the project '
            'tracking simplistix/giterator (or pass -p).'
        )
    ):
        _check_pr_repo(git, 'https://github.com/simplistix/giterator/pull/2', 'chimera')


def test_check_pr_repo_passes_when_the_scp_origin_matches(tmpdir: TempDir) -> None:
    git = _repo_with_origin(tmpdir, 'git@github.com:simplistix/giterator.git')
    assert _check_pr_repo(git, 'https://github.com/simplistix/giterator/pull/2', 'proj') is None


def test_check_pr_repo_skips_a_local_path_origin(tmpdir: TempDir) -> None:
    git = _repo_with_origin(tmpdir, str(tmpdir / 'somewhere' / 'origin'))
    assert _check_pr_repo(git, 'https://github.com/simplistix/giterator/pull/2', 'proj') is None


def test_check_pr_repo_skips_without_an_origin(tmpdir: TempDir) -> None:
    assert _check_pr_repo(Git(Repo.make(tmpdir / 'r').path), 'https://x/o/r/pull/1', 'p') is None


def test_check_pr_repo_skips_an_unparseable_pr_url(tmpdir: TempDir) -> None:
    git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
    assert _check_pr_repo(git, '', 'proj') is None  # number-only PR: no comparable URL


class TestPrArgument:
    def test_number_passes_through(self, tmpdir: TempDir) -> None:
        compare(_pr_argument(Git(Repo.make(tmpdir / 'r').path), '21368', 'proj'), expected='21368')

    def test_github_url_passes_through(self, tmpdir: TempDir) -> None:
        url = 'https://github.com/o/r/pull/7'
        compare(
            _pr_argument(_repo_with_origin(tmpdir, 'https://github.com/o/r.git'), url, 'proj'),
            expected=url,
        )

    @pytest.mark.parametrize('pr', ['123', '#123', ' 123 '])
    def test_number_forms_yield_the_number(self, tmpdir: TempDir, pr: str) -> None:
        compare(_pr_argument(Git(Repo.make(tmpdir / 'r').path), pr, 'proj'), expected='123')

    @pytest.mark.parametrize(
        'pr',
        [
            'https://github.com/o/r/pull/123',
            'http://github.com/o/r/pull/123',
            'github.com/o/r/pull/123',
            'www.github.com/o/r/pull/123',
            'https://www.github.com/o/r/pull/123',
            'GitHub.com/o/r/pull/123',
            'github.com/o/r/pull/123/',
            'github.com/o/r/pull/123/files',
            'github.com/o/r/pull/123/commits/0123abc',
            'github.com/o/r/pull/123?diff=split',
            'https://github.com/o/r/pull/123/files?w=1#diff-abc',
            'github.com/o/r/pull/123#issuecomment-9',
        ],
    )
    def test_github_url_forms_yield_one_canonical_url(self, tmpdir: TempDir, pr: str) -> None:
        # no origin at all: a github URL names its own repo
        compare(
            _pr_argument(Git(Repo.make(tmpdir / 'r').path), pr, 'proj'),
            expected='https://github.com/o/r/pull/123',
        )

    def test_owner_and_repo_keep_their_case(self, tmpdir: TempDir) -> None:
        compare(
            _pr_argument(
                Git(Repo.make(tmpdir / 'r').path),
                'github.com/Tesseract-Energy/monorepo/pull/40625',
                'proj',
            ),
            expected='https://github.com/Tesseract-Energy/monorepo/pull/40625',
        )

    def test_schemeless_review_tool_url_yields_the_number(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
        compare(_pr_argument(git, 'reviewable.io/reviews/o/r/123', 'proj'), expected='123')

    @pytest.mark.parametrize(
        'pr',
        [
            '',
            'my-branch',
            'feature/thing',
            '#abc',
            '12a',
            'github.com/o/r',
            'github.com/o/r/issues/123',
            'https://github.com/o/r/pull/',
            'ssh://github.com/o/r/pull/123',
        ],
    )
    def test_anything_else_refuses_naming_the_accepted_forms(
        self, tmpdir: TempDir, pr: str
    ) -> None:
        git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
        with ShouldRaise(UserError(f"'{pr}' isn't a pull request — pass {ACCEPTED}.")):
            _pr_argument(git, pr, 'proj')

    def test_schemeless_url_reaches_gh_as_a_url(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo, head = _cloned(tmpdir)
        meta = _meta(head)
        Popen = mock_programs(
            replace, gh=lambda argv, **kw: PopenBehaviour(stdout=json.dumps(meta).encode())
        )
        compare(
            review(
                repo,
                tmpdir / 'wt',
                'proj',
                tmpdir / 'prompts',
                'github.com/o/r/pull/1',
                launch=False,
            ),
            expected=ReviewResult('pr-1', 1, tmpdir / 'wt' / 'pr-1@agent'),
        )
        compare(
            Popen.ran('gh'),
            expected=[['gh', 'pr', 'view', 'https://github.com/o/r/pull/1', '--json', _PR_FIELDS]],
        )

    def test_reviewable_url_yields_the_number(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, 'git@github.com:Tesseract-Energy/python_monorepo.git')
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _pr_argument(
                    git,
                    'https://reviewable.io/reviews/Tesseract-Energy/python_monorepo/21368',
                    'proj',
                ),
                expected='21368',
            )
        log.check(
            (
                'review: pr number from url',
                {
                    'url': 'https://reviewable.io/reviews/Tesseract-Energy/python_monorepo/21368',
                    'number': '21368',
                },
            ),
        )

    def test_number_needs_not_trail_the_url(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
        compare(
            _pr_argument(git, 'https://app.graphite.dev/github/pr/o/r/123/fix-the-thing', 'proj'),
            expected='123',
        )

    def test_url_for_another_repo_refuses(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
        url = 'https://reviewable.io/reviews/other/repo/5'
        with ShouldRaise(
            UserError(
                f"{url} doesn't name a PR of o/r, which project 'proj' tracks — "
                f'pass the PR number, or run ch review from the project tracking it (or pass -p).'
            )
        ):
            _pr_argument(git, url, 'proj')

    def test_url_with_no_number_after_the_slug_refuses(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, 'https://github.com/o/r.git')
        url = 'https://reviewable.io/reviews/o/r'
        with ShouldRaise(UserError, match='pass the PR number'):
            _pr_argument(git, url, 'proj')

    def test_no_origin_refuses(self, tmpdir: TempDir) -> None:
        url = 'https://reviewable.io/reviews/o/r/5'
        with ShouldRaise(
            UserError(
                f"project 'proj' has no github origin to match {url} against — "
                f'pass the PR number instead.'
            )
        ):
            _pr_argument(Git(Repo.make(tmpdir / 'r').path), url, 'proj')

    def test_local_path_origin_refuses(self, tmpdir: TempDir) -> None:
        git = _repo_with_origin(tmpdir, str(tmpdir / 'somewhere' / 'origin'))
        url = 'https://reviewable.io/reviews/o/r/5'
        with ShouldRaise(
            UserError(
                f"project 'proj' has no github origin to match {url} against — "
                f'pass the PR number instead.'
            )
        ):
            _pr_argument(git, url, 'proj')

    def test_review_routes_urls_through_extraction(self, tmpdir: TempDir) -> None:
        repo, _ = _cloned(tmpdir)  # a local-path origin: no slug to match a review-tool URL
        url = 'https://reviewable.io/reviews/o/r/1'
        with ShouldRaise(
            UserError(
                f"project 'proj' has no github origin to match {url} against — "
                f'pass the PR number instead.'
            )
        ):
            review(repo, tmpdir / 'wt', 'proj', tmpdir / 'prompts', url)


def test_wire_pr_ref_refuses_a_mismatched_head(tmpdir: TempDir) -> None:
    repo, head = _cloned(tmpdir)
    wrong = '0' * 40
    with ShouldRaise(
        UserError(f'PR #1: fetched origin/pr/1 is {head}, but gh reports headRefOid {wrong}')
    ):
        _wire_pr_ref(Git(repo), 1, wrong, 'origin/pr/1')


def _project_dir(tmpdir: TempDir, repo: Repo) -> Path:
    tmpdir.dump('project/config.yaml', {'kind': 'project', 'repo': str(repo.path)})
    os.chdir(tmpdir / 'project')  # the CLI infers the project (and its name) from cwd
    return tmpdir / 'project'


def test_review_dry_wires_nothing(tmpdir: TempDir, replace: Replacer) -> None:
    clone, head = _cloned(tmpdir)
    _stub_meta(replace, _meta(head))
    calls = _stub_agent(replace)
    worktrees = tmpdir / 'wt'
    with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
        compare(
            review(clone, worktrees, 'proj', tmpdir / 'prompts', '1', dry=Dry(True)),
            expected=ReviewResult('pr-1', 1, worktrees / 'pr-1@agent', _last_prompt(calls)),
        )
    git = Git(clone)
    assert not worktrees.exists()  # no worktree dir
    assert not git.ref_exists('origin/pr/1')  # tracking ref never fetched
    compare(  # and no PR refspec persisted alongside the clone's default one
        git('config', '--get-all', 'remote.origin.fetch').splitlines(),
        expected=['+refs/heads/*:refs/remotes/origin/*'],
    )
    log.check(  # the tracking decision is read-only and still runs (and logs) under --dry…
        ('review: tracking', {'tracking': 'origin/pr/1', 'reason': 'head branch not on origin'}),
        ('review: goal', {'goal': 'pr-1', 'named': 'fallback', 'error': 'no model in tests'}),
    )  # …but nothing mutated, so no 'review: refs' line follows it


def test_review_cli(tmpdir: TempDir, git_repo: Repo, replace: Replacer, command: Command) -> None:
    _project_dir(tmpdir, git_repo)
    calls: list[object] = []

    def record(
        repo: Path,
        worktrees: Path,
        project: str,
        prompts: Path,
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
        rendered = context('project@pr-1@agent', 'pr-1') if context is not None else None
        calls.append((project, pr, list(extra), dangerous, into, launch, spec, rendered))
        return ReviewResult('pr-1', 1, worktrees / 'pr-1@agent')

    replace(target=review, container=main, name='_review', replacement=record)
    expected = Path.cwd() / 'worktrees' / 'pr-1@agent'
    command.run('review', '1', '--', '--model', 'opus').check(
        output=f'Reviewing 1 in {expected}',
        logging=action_logs(
            'review',
            'chimera.commands.review.review',
            {
                'pr': '1',
                'dangerous': False,
                'review_step': None,
                'no_agent': False,
                'harness': None,
                'model': None,
                'dry': False,
                'project': None,
            },
        ),
    )
    compare(
        calls,
        expected=[
            (
                'project',
                '1',
                ['--model', 'opus'],
                False,
                Path.cwd(),
                True,
                AgentSpec(),
                None,
            )
        ],
    )
    calls.clear()
    command.run('review', '1', '--no-agent').check(
        output=f'Prepared review of 1 in {expected}\n'
        f'ch agent start -g pr-1 launches an agent there; '
        f'ch review 1 runs the standard review',
        logging=action_logs(
            'review',
            'chimera.commands.review.review',
            {
                'pr': '1',
                'dangerous': False,
                'review_step': None,
                'no_agent': True,
                'harness': None,
                'model': None,
                'dry': False,
                'project': None,
            },
        ),
    )
    compare(
        calls,
        expected=[
            (
                'project',
                '1',
                [],
                False,
                Path.cwd(),
                False,
                AgentSpec(),
                None,
            )
        ],
    )


def _dry_review_cli(tmpdir: TempDir, git_repo: Repo, replace: Replacer, command: Command):
    project = _project_dir(tmpdir, git_repo)
    calls: list[object] = []

    def record(
        repo: Path,
        worktrees: Path,
        project_name: str,
        prompts: Path,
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
        calls.append(dry)
        return ReviewResult('pr-1', 1, worktrees / 'pr-1@agent', 'GUARDRAIL\n\n1. Run it.\n')

    replace(target=review, container=main, name='_review', replacement=record)
    return project, calls


def test_review_cli_no_agent_hints_name_the_slugged_goal(
    tmpdir: TempDir, git_repo: Repo, replace: Replacer, command: Command
) -> None:
    _project_dir(tmpdir, git_repo)
    goal = 'pr-1234-fix-flaky-review-tests'
    worktree = tmpdir / 'project' / 'worktrees' / f'{goal}@agent'
    replace(
        target=review,
        container=main,
        name='_review',
        replacement=lambda *args, **kw: ReviewResult(goal, 1234, worktree),
    )
    command.run('review', '1234', '--no-agent').check(
        output=f'Prepared review of 1234 in {worktree}\n'
        f'ch agent start -g {goal} launches an agent there; '
        f'ch review 1234 runs the standard review',
        logging=action_logs(
            'review',
            'chimera.commands.review.review',
            {
                'pr': '1234',
                'dangerous': False,
                'review_step': None,
                'no_agent': True,
                'harness': None,
                'model': None,
                'dry': False,
                'project': None,
            },
        ),
    )


def test_review_cli_url_and_number_share_the_context_artifact(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    clone, head = _cloned(tmpdir)  # review needs an origin, even under --dry
    ws = tmpdir.makedir('lycia')
    tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(clone)})
    tmpdir.write('lycia/proj/principles/style.md', 'Be terse.\n')
    os.chdir(ws / 'proj')
    _stub_meta(replace, _meta(head))
    _stub_agent(replace)
    compare(command.run('review', '1', '--dry').return_code, expected=0)
    [artifact] = (ws / 'state' / 'context').iterdir()
    assert artifact.name.startswith('proj@pr-1@agent-')
    url_run = command.run('review', 'https://github.com/o/r/pull/1', '--dry')
    compare(url_run.return_code, expected=0)
    # the URL form lands on the very same artifact the number form rendered
    compare(sorted((ws / 'state' / 'context').iterdir()), expected=[artifact])


def test_review_cli_dry_with_packaged_template(
    tmpdir: TempDir, git_repo: Repo, replace: Replacer, command: Command
) -> None:
    project, calls = _dry_review_cli(tmpdir, git_repo, replace, command)
    expected = Path.cwd() / 'worktrees' / 'pr-1@agent'
    command.run('review', '1', '--dry').check(
        output='\n'.join(
            [
                f'Would review 1 in {expected}',
                'harness: claude',
                'address: project@pr-1@agent',
                'memory: (harness default)',
                f'prompt: review template ({PACKAGED / "review.md"} (packaged)) + guardrail',
                '---',
                'GUARDRAIL',
                '',
                '1. Run it.',
                '---',
                'context: (none)',
            ]
        ),
        logging=action_logs(
            'review',
            'chimera.commands.review.review',
            {
                'pr': '1',
                'dangerous': False,
                'review_step': None,
                'no_agent': False,
                'harness': None,
                'model': None,
                'dry': True,
                'project': None,
            },
        ),
    )
    compare(calls, expected=[Dry(True)])


def test_review_cli_dry_names_the_project_template(
    tmpdir: TempDir, git_repo: Repo, replace: Replacer, command: Command
) -> None:
    project, calls = _dry_review_cli(tmpdir, git_repo, replace, command)
    override = project / 'prompts' / 'review.md'
    override.parent.mkdir(parents=True)
    override.write_text('Review $PR carefully.\n')
    expected = Path.cwd() / 'worktrees' / 'pr-1@agent'
    command.run('review', '1', '--dry').check(
        output='\n'.join(
            [
                f'Would review 1 in {expected}',
                'harness: claude',
                'address: project@pr-1@agent',
                'memory: (harness default)',
                f'prompt: review template ({Path.cwd() / "prompts" / "review.md"}) + guardrail',
                '---',
                'GUARDRAIL',
                '',
                '1. Run it.',
                '---',
                'context: (none)',
            ]
        ),
        logging=action_logs(
            'review',
            'chimera.commands.review.review',
            {
                'pr': '1',
                'dangerous': False,
                'review_step': None,
                'no_agent': False,
                'harness': None,
                'model': None,
                'dry': True,
                'project': None,
            },
        ),
    )
    compare(calls, expected=[Dry(True)])
