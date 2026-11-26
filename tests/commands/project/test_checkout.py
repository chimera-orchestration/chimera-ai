import os
from pathlib import Path

from giterator import Git
from giterator.testing import Repo
from testfixtures import Replacer, ShouldRaise, TempDir, compare

from chimera.commands.goal.sync import Outcome, sync
from chimera.commands.project.checkout import checkout
from chimera.commands.worktree.add import add
from chimera.config import UserError
from tests.cli import Command, action_logs


def _cli_project(tmpdir: TempDir, repo: Path, replace: Replacer) -> None:
    workspace = tmpdir.makedir('lycia')
    tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
    tmpdir.dump('lycia/myproj/config.yaml', {'kind': 'project', 'repo': str(repo)})
    replace.in_environ('CHIMERA_WORKSPACE', str(workspace))
    os.chdir(workspace / 'myproj')  # the CLI infers the project from cwd


def _head(path: Path) -> str:
    return Git(path)('rev-parse', '--abbrev-ref', 'HEAD').strip()


def _goal(tmpdir: TempDir, repo: Path) -> Path:
    worktrees = tmpdir / 'proj' / 'worktrees'
    add(repo, worktrees, goal='g')
    agent = worktrees / 'g@agent'
    (agent / 'work.txt').write_text('agent work\n')
    Git(agent)('add', 'work.txt')
    Git(agent)('commit', '-q', '-m', 'Agent work')
    return worktrees


def _commit(path: Path, name: str) -> None:
    (path / name).write_text(f'{name}\n')
    Git(path)('add', name)
    Git(path)('commit', '-q', '-m', name)


def test_checkout_defaults_to_the_default_branch(tmpdir: TempDir, bare_repo: Path) -> None:
    path = tmpdir / 'checkout'
    compare(checkout(bare_repo, tmpdir / 'proj' / 'worktrees', path), expected=('main', path))
    compare(Git(path)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='main')


def test_checkout_of_an_explicit_new_branch(tmpdir: TempDir, bare_repo: Path) -> None:
    path = tmpdir / 'checkout'
    compare(
        checkout(bare_repo, tmpdir / 'proj' / 'worktrees', path, branch='feature'),
        expected=('feature', path),
    )
    git = Git(path)
    compare(git('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='feature')
    # a new branch starts where worktree add's base resolution says: the default branch
    compare(
        git.rev_parse('feature', short=False),
        expected=Git(bare_repo).rev_parse('main', short=False),
    )


def test_checkout_of_a_branch_only_on_origin(tmpdir: TempDir) -> None:
    origin = Repo.make(tmpdir / 'origin')
    origin.commit_content('seed')
    repo = tmpdir / 'proj' / 'repo'
    Git(tmpdir.path)('clone', '-q', '--bare', str(origin.path), str(repo))
    Git(repo)('config', 'remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*')
    origin('checkout', '-q', '-b', 'feature')  # pushed after the clone: origin/feature only
    expected = origin.commit_content('remote-feature', short=False)
    origin('checkout', '-q', 'main')  # else the fetch points origin/HEAD at feature
    path = tmpdir / 'checkout'
    compare(
        checkout(repo, tmpdir / 'proj' / 'worktrees', path, branch='feature'),
        expected=('feature', path),
    )
    compare(Git(path).rev_parse('HEAD', short=False), expected=expected)
    compare(
        Git(repo)('for-each-ref', '--format=%(upstream:short)', 'refs/heads/feature').strip(),
        expected='origin/feature',
    )


def test_checkout_refuses_a_path_under_worktrees(tmpdir: TempDir, bare_repo: Path) -> None:
    worktrees = tmpdir / 'proj' / 'worktrees'
    path = worktrees / 'sneaky'
    with ShouldRaise(UserError(f'{path}: use --goal to create a worktree under {worktrees}')):
        checkout(bare_repo, worktrees, path)


def test_project_checkout_cli(
    tmpdir: TempDir, bare_repo: Path, replace: Replacer, command: Command
) -> None:
    _cli_project(tmpdir, bare_repo, replace)
    path = tmpdir / 'checkout'
    command.run('project', 'checkout', str(path)).check(
        output=f'Checked out main at {path}',
        logging=action_logs(
            'project checkout',
            'chimera.commands.project.checkout.checkout',
            {'path': str(path), 'branch': None, 'goal': None, 'offline': False, 'project': None},
        ),
    )
    compare(Git(path)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='main')


def test_project_checkout_cli_branch(
    tmpdir: TempDir, bare_repo: Path, replace: Replacer, command: Command
) -> None:
    _cli_project(tmpdir, bare_repo, replace)
    path = tmpdir / 'checkout'
    main = Git(bare_repo).rev_parse('main', short=False)
    command.run('project', 'checkout', str(path), '--branch', 'feature').check(
        output=f'Checked out feature at {path}',
        logging=action_logs(
            'project checkout',
            'chimera.commands.project.checkout.checkout',
            {
                'path': str(path),
                'branch': 'feature',
                'goal': None,
                'offline': False,
                'project': None,
            },
            middle=[
                {
                    'level': 'INFO',
                    'message': 'worktree add: refs',
                    'git': {'before': {}, 'after': {'feature': main}},
                    'start': 'main',
                }
            ],
        ),
    )
    compare(Git(path)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='feature')


def test_checkout_resolves_a_relative_path_against_the_cwd(
    tmpdir: TempDir, bare_repo: Path
) -> None:
    os.chdir(tmpdir.makedir('caller'))
    checkout(bare_repo, tmpdir / 'proj' / 'worktrees', Path('dashcams'))
    compare(
        Git(tmpdir / 'caller' / 'dashcams')('rev-parse', '--abbrev-ref', 'HEAD').strip(),
        expected='main',
    )
    assert not (bare_repo / 'dashcams').exists()


def test_project_checkout_cli_relative_path_from_elsewhere(
    tmpdir: TempDir, bare_repo: Path, replace: Replacer, command: Command
) -> None:
    _cli_project(tmpdir, bare_repo, replace)
    os.chdir(tmpdir.makedir('caller'))
    path = Path.cwd() / 'dashcams'
    command.run('project', 'checkout', '-p', 'myproj', 'dashcams').check(
        output=f'Checked out main at {path}',
        logging=action_logs(
            'project checkout',
            'chimera.commands.project.checkout.checkout',
            {
                'path': 'dashcams',
                'branch': None,
                'goal': None,
                'offline': False,
                'project': 'myproj',
            },
        ),
    )
    compare(Git(path)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='main')
    assert not (bare_repo / 'dashcams').exists()


class TestGoal:
    def test_creates_the_human_branch_from_the_agent(
        self, tmpdir: TempDir, bare_repo: Path
    ) -> None:
        worktrees = _goal(tmpdir, bare_repo)
        path = tmpdir / 'checkout'
        compare(checkout(bare_repo, worktrees, path, goal='g'), expected=('g/human', path))
        git = Git(bare_repo)
        agent = git.rev_parse('g/agent', short=False)
        compare(_head(path), expected='g/human')
        compare(git.rev_parse('g/human', short=False), expected=agent)
        compare(git.rev_parse('refs/chimera/synced/g/human', short=False), expected=agent)

    def test_a_later_sync_appends_onto_the_checkout(self, tmpdir: TempDir, bare_repo: Path) -> None:
        worktrees = _goal(tmpdir, bare_repo)
        path = tmpdir / 'checkout'
        checkout(bare_repo, worktrees, path, goal='g')
        _commit(path, 'mine.txt')  # human's own edit: diverged, so only a watermark can append
        _commit(worktrees / 'g@agent', 'more.txt')
        compare(sync(bare_repo, 'g').outcome, expected=Outcome.APPENDED)
        assert (path / 'more.txt').exists()

    def test_an_existing_human_branch_is_not_advanced(
        self, tmpdir: TempDir, bare_repo: Path
    ) -> None:
        worktrees = _goal(tmpdir, bare_repo)
        git = Git(bare_repo)
        git('branch', 'g/human', 'main')
        path = tmpdir / 'checkout'
        checkout(bare_repo, worktrees, path, goal='g')
        compare(_head(path), expected='g/human')
        compare(git.rev_parse('g/human', short=False), expected=git.rev_parse('main', short=False))
        compare(git('for-each-ref', 'refs/chimera/'), expected='')

    def test_refuses_a_goal_with_no_agent_branch(self, tmpdir: TempDir, bare_repo: Path) -> None:
        with ShouldRaise(UserError('no branch g/agent to sync from')):
            checkout(bare_repo, tmpdir / 'proj' / 'worktrees', tmpdir / 'checkout', goal='g')

    def test_refuses_branch_with_goal(self, tmpdir: TempDir, bare_repo: Path) -> None:
        with ShouldRaise(UserError('--branch and --goal are mutually exclusive')):
            checkout(bare_repo, tmpdir / 'proj' / 'worktrees', tmpdir / 'checkout', 'main', 'g')


def test_project_checkout_cli_goal(
    tmpdir: TempDir, bare_repo: Path, replace: Replacer, command: Command
) -> None:
    _cli_project(tmpdir, bare_repo, replace)
    _goal(tmpdir, bare_repo)
    os.chdir(tmpdir.makedir('caller'))
    path = Path.cwd() / 'myproj'
    agent = Git(bare_repo).rev_parse('g/agent', short=False)
    command.run('project', 'checkout', '-p', 'myproj', '--goal', 'g').check(
        output=f'Checked out g/human at {path}',
        logging=action_logs(
            'project checkout',
            'chimera.commands.project.checkout.checkout',
            {'path': None, 'branch': None, 'goal': 'g', 'offline': False, 'project': 'myproj'},
            middle=[
                {
                    'level': 'INFO',
                    'message': 'goal sync: refs',
                    'git': {
                        'before': {},
                        'after': {
                            'g/human': agent,
                            'refs/chimera/synced/g/human': agent,
                            'refs/chimera/synced/g/human@agent': agent,
                        },
                    },
                }
            ],
        ),
    )
    compare(_head(path), expected='g/human')
