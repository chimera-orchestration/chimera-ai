import os
from datetime import datetime, timezone
from hashlib import sha256
from collections.abc import Iterable
from pathlib import Path

from testfixtures import Replacer, ShouldRaise, TempDir, compare

from chimera.addresses import Captain, Manager
from chimera.agent_env import ROLE_CAPTAIN, ROLE_MANAGER
from chimera.agents import AgentSession
from chimera.archive import Archive, ArchiveSession
from chimera.agents.claude import Claude
from chimera.commands.agent import Case, NothingToResumeError, Revival
from chimera.commands.chat import ChatAlreadyLiveError, GoalHasAgentError, chat, chat_target
from chimera.config import ProjectConfig, UserError
from chimera.context import Project, Scope
from chimera.dry import Dry
from chimera.prime import REPLACEMENT_OPENING, prime, replacement
from tests.cli import (
    Command,
    action_logs,
    capture_launches,
    context_sources,
    launched,
    launching,
    memory_args,
    SESSION_ID,
    sources_lines,
)

# the role's prime is the identity block of every chat launch context
CAPTAIN_TEXT = f'# Role: captain\n\n{prime(ROLE_CAPTAIN, persona="pegasus", workspace="lycia")}'
MANAGER_TEXT = f'# Role: manager\n\n{prime(ROLE_MANAGER, project="proj")}'


def _project_obj(directory: Path) -> Project:
    return Project(directory, ProjectConfig(kind='project', repo=Path('/r')))


def _archived_chat(
    workspace: Path, native_id: str, address: str, transcript: Path | None = None
) -> ArchiveSession:
    """A chat session recorded under ``address`` — what a migration leaves behind."""
    session = ArchiveSession(
        platform='claude',
        native_id=native_id,
        status='other',
        started_at=datetime(2026, 7, 17, 9, 0, tzinfo=timezone.utc),
        address=address,
        transcript=transcript,
        workspace=workspace.name,
    )
    with Archive.open(workspace / 'state' / 'archive.db') as store:
        store.record_session(session)
    return session


def _lost_chat(workspace: Path, address: str) -> ArchiveSession:
    """
    A chat recorded under ``address`` whose transcript the harness has since pruned.
    """
    return _archived_chat(workspace, 'uuid-pruned', address, workspace / 'gone.jsonl')


def _stub(replace: Replacer, live: Iterable[AgentSession] = ()) -> list[object]:
    replace.on_class(Claude.live, lambda self, cwd=None: list(live))
    return capture_launches(replace)


class TestChatTarget:
    def test_workspace_scope_is_the_captain(self, tmpdir: TempDir) -> None:
        ws = tmpdir.makedir('lycia')
        compare(chat_target(Scope(ws, None, None), 'pegasus'), expected=(ws, 'pegasus'))

    def test_project_scope(self, tmpdir: TempDir) -> None:
        ws = tmpdir.makedir('lycia')
        project = _project_obj(ws / 'proj')
        compare(
            chat_target(Scope(ws, project, None), 'pegasus'),
            expected=(ws / 'proj', 'proj@@manager'),
        )

    def test_project_chat_name_carries_the_manager_role(self, tmpdir: TempDir) -> None:
        # the session name carries the role at every layer; a project chat is its manager
        ws = tmpdir.makedir('lycia')
        _, name = chat_target(Scope(ws, _project_obj(ws / 'proj'), None), 'pegasus')
        compare(name, expected=str(Manager(project='proj')))

    def test_goal_scope_refuses(self, tmpdir: TempDir) -> None:
        ws = tmpdir.makedir('lycia')
        project = _project_obj(ws / 'proj')
        with ShouldRaise(GoalHasAgentError('g', 'proj')):
            chat_target(Scope(ws, project, 'g'), 'pegasus')

    def test_explicit_goal_refuses_even_without_a_project(self, tmpdir: TempDir) -> None:
        ws = tmpdir.makedir('lycia')
        with ShouldRaise(GoalHasAgentError('g')):
            chat_target(Scope(ws, None, None), 'pegasus', goal='g')


class TestChat:
    def test_launches_alongside_live_sessions(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = tmpdir.makedir('lycia')
        # another session is live in the same cwd — chat launches anyway (not exclusive)
        calls = _stub(replace, live=[AgentSession('x', 'other', 'idle', ws, None)])
        assert chat(ws, 'pegasus') is None  # no note: nothing to report
        compare(calls, expected=[(['claude', '--session-id', SESSION_ID, '--name', 'pegasus'], ws)])

    def test_resume_refuses_when_the_archive_has_never_seen_it(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # never by name: a name claude can't match opens its interactive picker, which a
        # background resume then sits in forever — see chimera.commands.agent.resume_target
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        calls = _stub(replace)
        with ShouldRaise(NothingToResumeError('@@captain', 'no session recorded')):
            chat(ws, str(Captain()), resume=True)
        compare(calls, expected=[])  # never launched

    def test_resume_revives_by_archived_id_not_by_name(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # a chat went by registry name alone, which the address grammar change would have
        # stranded: it looked for @@captain, a name no session ever carried, while the row
        # sat right there under the address the migration had just given it. `agent
        # resume` has always resolved through the archive; a chat is no different
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        _archived_chat(ws, 'uuid-the-captains-last-session', str(Captain()))
        calls = _stub(replace)
        chat(ws, str(Captain()), resume=True)
        compare(
            calls,
            expected=[
                (
                    ['claude', '--resume', 'uuid-the-captains-last-session', '--name', '@@captain']
                    + memory_args(ws, '@@captain'),
                    ws,
                )
            ],
        )

    def test_a_replacement_chat_claims_its_address(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        lost = _lost_chat(ws, str(Captain()))
        calls = _stub(replace)
        revival = Revival(Case.LOST, 'the transcript of uuid-pruned is gone', lost=(lost,))
        chat(ws, str(Captain()), 'pick up', resume=True, revival=revival)
        compare(
            calls,
            expected=[
                (
                    [
                        'claude',
                        '--bg',
                        '--name',
                        '@@captain',
                        *memory_args(ws, '@@captain'),
                        'pick up',
                    ],
                    ws,
                )
            ],
        )
        with Archive.open(ws / 'state' / 'archive.db') as store:
            claim = store.claim_launch('claude', ws, now=datetime.now(timezone.utc))
        assert claim is not None
        compare(claim.address, expected='@@captain')

    def test_a_replacement_chat_given_no_prompt_opens_on_the_default(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        lost = _lost_chat(ws, str(Captain()))
        calls = _stub(replace)
        revival = Revival(Case.LOST, 'the transcript of uuid-pruned is gone', lost=(lost,))
        chat(ws, str(Captain()), resume=True, revival=revival)
        compare(
            calls,
            expected=[
                (
                    [
                        'claude',
                        '--session-id',
                        SESSION_ID,
                        '--name',
                        '@@captain',
                        *memory_args(ws, '@@captain'),
                        REPLACEMENT_OPENING,
                    ],
                    ws,
                )
            ],
        )
        with Archive.open(ws / 'state' / 'archive.db') as store:
            claim = store.claim_launch('claude', ws, now=datetime.now(timezone.utc))
        assert claim is not None
        compare(claim.address, expected='@@captain')

    def test_captain_and_manager_get_their_own_memory(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # the field case: one workspace repo, so both seats shared one MEMORY.md
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        project = tmpdir.makedir('lycia/proj')
        calls = _stub(replace)
        chat(ws, str(Captain()))
        chat(project, 'proj@@manager')
        compare(
            calls,
            expected=[
                (
                    ['claude', '--session-id', SESSION_ID, '--name', '@@captain']
                    + memory_args(ws, '@@captain'),
                    ws,
                ),
                (
                    ['claude', '--session-id', SESSION_ID, '--name', 'proj@@manager']
                    + memory_args(ws, 'proj@@manager'),
                    project,
                ),
            ],
        )

    def test_refuses_when_the_chat_itself_is_live(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = tmpdir.makedir('lycia')
        calls = _stub(replace, live=[AgentSession('x', 'pegasus', 'idle', ws, None)])
        with ShouldRaise(ChatAlreadyLiveError('pegasus')):
            chat(ws, 'pegasus')
        with ShouldRaise(ChatAlreadyLiveError('pegasus')):  # resume can't attach either
            chat(ws, 'pegasus', resume=True)
        compare(calls, expected=[])  # never launched

    def test_dry_reports_the_live_chat_instead_of_refusing(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        replace.in_environ('CHIMERA_WORKSPACE', str(tmpdir / 'lycia'))
        ws = tmpdir.path / 'lycia'
        captain = str(Captain())
        _archived_chat(ws, 'uuid-captain', captain)  # so the resume has something to preview
        calls = _stub(replace, live=[AgentSession('x', captain, 'idle', ws, None)])
        note = "note: chat '@@captain' is already live — a real launch would refuse"
        compare(chat(ws, captain, dry=Dry(True)), expected=note)
        compare(chat(ws, captain, resume=True, dry=Dry(True)), expected=note)
        compare(calls, expected=[])  # previewed, never launched

    def test_extra_bypass_flags_refused_under_an_ai_agent(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        ws = tmpdir.makedir('lycia')
        replace.in_environ('CLAUDECODE', '1')
        calls = _stub(replace)
        with ShouldRaise(
            UserError(
                '--dangerously-skip-permissions: not available when chimera is driven '
                'by an AI agent'
            )
        ):
            chat(ws, 'pegasus', extra=['--dangerously-skip-permissions'])
        compare(calls, expected=[])  # never launched

    def test_background_prompt_and_context(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = tmpdir.makedir('lycia')
        calls = _stub(replace)
        chat(ws, 'pegasus', 'plan the week', context=ws / 'ctx.md')
        expected = [
            'claude',
            '--bg',
            '--name',
            'pegasus',
            '--append-system-prompt-file',
            str(ws / 'ctx.md'),
            'plan the week',
        ]
        compare(calls, expected=[(expected, ws)])


def _workspace(tmpdir: TempDir, replace: Replacer, config: dict[str, object]) -> Path:
    ws = tmpdir.makedir('lycia')
    tmpdir.dump('lycia/config.yaml', config)
    replace.in_environ('CHIMERA_WORKSPACE', str(ws))
    os.chdir(ws)
    return ws


def test_chat_cli_launches_the_captain(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(
        tmpdir, replace, {'kind': 'workspace', 'captain': {'name': 'pegasus', 'model': 'opus'}}
    )
    directive = tmpdir.write(ws / 'roles' / 'captain' / 'directives.md', 'Direct the work.\n')
    calls = _stub(replace)
    run = command.run('chat')
    text = f'{CAPTAIN_TEXT}\n\n<!-- {directive.resolve()} (workspace) -->\nDirect the work.'
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'@@captain-{digest[:8]}.md'
    compare(context.read_text(), expected=text)
    sources = context_sources(ws, 'captain')
    sources[str(ws / 'roles' / 'captain' / '*.md')] = [str(directive)]
    claude_cmd = [
        'claude',
        '--session-id',
        SESSION_ID,
        '--name',
        '@@captain',
        '--model',
        'opus',
        '--append-system-prompt-file',
        str(context),
        *memory_args(ws, '@@captain'),
    ]
    run.check(
        output=f'Launched chat @@captain in {ws}',
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': False,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': '@@captain',
                'path': str(context),
                'sha256': digest,
                'sources': sources,
                'message': 'context: rendered',
            },
            launching(claude_cmd, ws),
            launched(claude_cmd, ws),
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(calls, expected=[(claude_cmd, ws)])


def test_chat_cli_project_scope(tmpdir: TempDir, replace: Replacer, command: Command) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    project = ws / 'proj'
    project.mkdir()
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(project)})
    os.chdir(project)
    project = Path.cwd()  # resolves symlinks like the wrapper
    calls = _stub(replace)
    # role directives lead every chimera-launched session's context — the manager's too
    digest = sha256(MANAGER_TEXT.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'proj@@manager-{digest[:8]}.md'
    claude_cmd = [
        'claude',
        '--session-id',
        SESSION_ID,
        '--name',
        'proj@@manager',
        '--append-system-prompt-file',
        str(context),
        *memory_args(ws, 'proj@@manager'),
    ]
    command.run('chat').check(
        output=f'Launched chat proj@@manager in {project}',
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': False,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': 'proj@@manager',
                'path': str(context),
                'sha256': digest,
                'sources': context_sources(ws, 'manager', pinned=project),
                'message': 'context: rendered',
            },
            launching(claude_cmd, project),
            launched(claude_cmd, project),
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(context.read_text(), expected=MANAGER_TEXT)
    compare(calls, expected=[(claude_cmd, project)])


def test_chat_cli_manager_layers_project_role_directives(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    generic = tmpdir.write(ws / 'roles' / 'manager' / 'all.md', 'Keep goals moving.\n')
    project = ws / 'proj'
    persona = tmpdir.write(
        project / 'roles' / 'manager' / 'own.md', 'Watch the datacenter feeds.\n'
    )
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(project)})
    os.chdir(project)
    _stub(replace)
    # workspace directives (every manager) lead, the project's own persona follows
    text = (
        f'{MANAGER_TEXT}\n\n'
        f'<!-- {generic.resolve()} (workspace) -->\nKeep goals moving.\n\n'
        f'<!-- {persona.resolve()} (project) -->\nWatch the datacenter feeds.'
    )
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'proj@@manager-{digest[:8]}.md'
    sources = context_sources(ws, 'manager', pinned=Path.cwd())
    sources[str(ws / 'roles' / 'manager' / '*.md')] = [str(generic)]
    sources[str(Path.cwd() / 'roles' / 'manager' / '*.md')] = [str(persona.resolve())]
    manager_cmd = [
        'claude',
        '--session-id',
        SESSION_ID,
        '--name',
        'proj@@manager',
        '--append-system-prompt-file',
        str(context),
        *memory_args(ws, 'proj@@manager'),
    ]
    command.run('chat').check(
        output=f'Launched chat proj@@manager in {Path.cwd()}',
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': False,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': 'proj@@manager',
                'path': str(context),
                'sha256': digest,
                'sources': sources,
                'message': 'context: rendered',
            },
            launching(manager_cmd, Path.cwd()),
            launched(manager_cmd, Path.cwd()),
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(context.read_text(), expected=text)


def test_chat_cli_goal_scope_refuses(tmpdir: TempDir, replace: Replacer, command: Command) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace'})
    project = ws / 'proj'
    worktree = project / 'worktrees' / 'g@agent'
    worktree.mkdir(parents=True)
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(project)})
    os.chdir(worktree)
    calls = _stub(replace)
    message = (
        'a goal has its agent — ch agent resume -g g talks to it; '
        'ch chat from the proj dir for a side conversation'
    )
    command.run('chat').check(
        output=f'Error: {message}',
        return_code=1,
        logging=action_logs(
            'chat',
            'chimera.commands.chat.chat',
            {
                'prompt': None,
                'resume': False,
                'dangerous': False,
                'fresh': False,
                'harness': None,
                'model': None,
                'dry': False,
                'project': None,
                'goal': None,
            },
            error=f'GoalHasAgentError: {message}',
        ),
    )
    compare(calls, expected=[])  # never launched


def test_chat_cli_explicit_goal_never_launches_the_captain(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    calls = _stub(replace)
    message = (
        'a goal has its agent — ch agent resume -g ghost talks to it; '
        'ch chat from the <project> dir for a side conversation'
    )
    command.run('chat', '-g', 'ghost').check(
        output=f'Error: {message}',
        return_code=1,
        logging=action_logs(
            'chat',
            'chimera.commands.chat.chat',
            {
                'prompt': None,
                'resume': False,
                'dangerous': False,
                'fresh': False,
                'harness': None,
                'model': None,
                'dry': False,
                'project': None,
                'goal': 'ghost',
            },
            error=f'GoalHasAgentError: {message}',
        ),
    )
    compare(calls, expected=[])  # never launched


def test_chat_cli_resume(tmpdir: TempDir, replace: Replacer, command: Command) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    _archived_chat(ws, 'uuid-captain', str(Captain()))
    calls = _stub(replace)
    run = command.run('chat', '--resume')
    # even without a roles/captain dir the prime renders, so context is injected
    text = CAPTAIN_TEXT
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'@@captain-{digest[:8]}.md'
    compare(context.read_text(), expected=text)
    claude_cmd = [
        'claude',
        '--resume',
        'uuid-captain',
        '--name',
        '@@captain',
        '--append-system-prompt-file',
        str(context),
        *memory_args(ws, '@@captain'),
    ]
    run.check(
        output=f'Resumed chat @@captain in {ws}',
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': True,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': False,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'platform': 'claude',
                'native_id': 'uuid-captain',
                'address': '@@captain',
                'message': 'agent resume: archived session',
            },
            {
                'level': 'INFO',
                'session': '@@captain',
                'path': str(context),
                'sha256': digest,
                'sources': context_sources(ws, 'captain'),
                'message': 'context: rendered',
            },
            # no `agent: launching` — a resume records no launch to be claimed
            launched(claude_cmd, ws),
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(calls, expected=[(claude_cmd, ws)])


def test_chat_cli_resume_fresh_previews_a_briefed_manager(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(ws / 'proj')})
    os.chdir(ws / 'proj')
    lost = _lost_chat(ws, 'proj@@manager')
    calls = _stub(replace)
    project = (ws / 'proj').resolve()
    brief = replacement(ROLE_MANAGER, 'proj@@manager', [lost], project / 'knowledge')
    text = f'{MANAGER_TEXT}\n\n{brief}'
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'proj@@manager-{digest[:8]}.md'
    why = (
        'the transcript of uuid-pruned is gone, and agentsview is not on the PATH to recover'
        ' it from'
    )
    run = command.run('chat', '--resume', '--fresh', '--dry')
    compare(
        run.output.captured.strip(),
        expected='\n'.join(
            [
                f'Would start a fresh chat proj@@manager in {project}: {why}',
                f'case: lost — {why}',
                'harness: claude',
                'address: proj@@manager',
                f'memory: {ws / "state" / "memory" / "proj@@manager"}',
                f'prompt: (default) {REPLACEMENT_OPENING}',
                *sources_lines(context_sources(ws, 'manager', pinned=project)),
                f'context: {context}',
                '---',
                text,
            ]
        ),
    )
    compare(calls, expected=[])  # nothing launched


def test_chat_cli_resume_without_fresh_refuses_what_nothing_holds(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    _lost_chat(ws, str(Captain()))
    calls = _stub(replace)
    run = command.run('chat', '--resume', '--dry')
    compare(
        run.output.captured.strip(),
        expected=(
            'Error: nothing to resume for @@captain: the transcript of uuid-pruned is gone, and'
            ' agentsview is not on the PATH to recover it from — start fresh with'
            ' ch chat --resume --fresh'
        ),
    )
    compare(calls, expected=[])


def test_chat_cli_fresh_needs_resume(tmpdir: TempDir, replace: Replacer, command: Command) -> None:
    _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    calls = _stub(replace)
    run = command.run('chat', '--fresh')
    compare(
        run.output.captured.strip(),
        expected='Error: --fresh qualifies --resume: a chat without it is already fresh',
    )
    compare(run.return_code, expected=1)
    compare(calls, expected=[])


def test_chat_cli_dry_previews_without_launching(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    calls = _stub(replace)
    text = CAPTAIN_TEXT
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'@@captain-{digest[:8]}.md'
    command.run('chat', '--dry').check(
        output='\n'.join(
            [
                f'Would launch chat @@captain in {ws}',
                'harness: claude',
                'address: @@captain',
                f'memory: {ws / "state" / "memory" / "@@captain"}',
                'prompt: (interactive)',
                *sources_lines(context_sources(ws, 'captain')),
                f'context: {context}',
                '---',
                text,
            ]
        ),
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': True,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': '@@captain',
                'path': str(context),
                'sha256': digest,
                'sources': context_sources(ws, 'captain'),
                'message': 'context: rendered',
            },
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(calls, expected=[])  # nothing launched


def test_chat_cli_dry_previews_beside_the_live_chat(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    calls = _stub(replace, live=[AgentSession('x', str(Captain()), 'idle', ws, None)])
    text = CAPTAIN_TEXT
    digest = sha256(text.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'@@captain-{digest[:8]}.md'
    command.run('chat', '--dry').check(
        output='\n'.join(
            [
                f'Would launch chat @@captain in {ws}',
                "note: chat '@@captain' is already live — a real launch would refuse",
                'harness: claude',
                'address: @@captain',
                f'memory: {ws / "state" / "memory" / "@@captain"}',
                'prompt: (interactive)',
                *sources_lines(context_sources(ws, 'captain')),
                f'context: {context}',
                '---',
                text,
            ]
        ),
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': True,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': '@@captain',
                'path': str(context),
                'sha256': digest,
                'sources': context_sources(ws, 'captain'),
                'message': 'context: rendered',
            },
            {'level': 'WARNING', 'session': '@@captain', 'message': 'chat: already live'},
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(calls, expected=[])  # nothing launched


def test_chat_cli_dry_project_scope_leads_with_the_manager_role(
    tmpdir: TempDir, replace: Replacer, command: Command
) -> None:
    ws = _workspace(tmpdir, replace, {'kind': 'workspace', 'captain': 'pegasus'})
    project = ws / 'proj'
    project.mkdir()
    tmpdir.dump('lycia/proj/config.yaml', {'kind': 'project', 'repo': str(project)})
    os.chdir(project)
    project = Path.cwd()  # resolves symlinks like the wrapper
    calls = _stub(replace)
    digest = sha256(MANAGER_TEXT.encode()).hexdigest()
    context = ws / 'state' / 'context' / f'proj@@manager-{digest[:8]}.md'
    command.run('chat', '--dry').check(
        output='\n'.join(
            [
                f'Would launch chat proj@@manager in {project}',
                'harness: claude',
                'address: proj@@manager',
                f'memory: {ws / "state" / "memory" / "proj@@manager"}',
                'prompt: (interactive)',
                *sources_lines(context_sources(ws, 'manager', pinned=project)),
                f'context: {context}',
                '---',
                MANAGER_TEXT,
            ]
        ),
        logging=[
            {
                'level': 'INFO',
                'command': 'chat',
                'phase': 'start',
                'function': 'chimera.commands.chat.chat',
                'params': {
                    'prompt': None,
                    'resume': False,
                    'dangerous': False,
                    'fresh': False,
                    'harness': None,
                    'model': None,
                    'dry': True,
                    'project': None,
                    'goal': None,
                },
            },
            {
                'level': 'INFO',
                'session': 'proj@@manager',
                'path': str(context),
                'sha256': digest,
                'sources': context_sources(ws, 'manager', pinned=project),
                'message': 'context: rendered',
            },
            {'level': 'INFO', 'command': 'chat', 'phase': 'end'},
        ],
    )
    compare(calls, expected=[])  # nothing launched
