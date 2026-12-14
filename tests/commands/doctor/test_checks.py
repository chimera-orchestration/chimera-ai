import shutil
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any
import subprocess
from pathlib import Path

import psutil
import pytest
import yaml
from giterator.testing import Repo
from testfixtures import LogCapture, Replacer, TempDir, compare, not_there
from testfixtures.loguru import LoguruSource
from testfixtures.popen import MockPopen, shell_join

from chimera.commands.doctor import checks as doctor_checks
from chimera.agents import AgentSession, RunError, Tools
from chimera.agents.claude import Claude
from chimera.archive import (
    ACTIVE,
    Archive,
    ArchiveSession,
    Event,
    events_orphaned,
    needs_migration,
)
from chimera.git import Git
from chimera.commands.doctor.checks import (
    OpenSessionCheck,
    OrphanedProcessCheck,
    _persona,
    ArchiveSchemaCheck,
    HarnessContractCheck,
    WorkspaceDirsCheck,
    BgIsolationCheck,
    CaptainCheck,
    ChimeraUpToDateCheck,
    ClaudeHooksCheck,
    FblogCheck,
    GitignoreCheck,
    InertBranchCheck,
    LegacyWorktreeSeparatorCheck,
    OccupancyWarningCheck,
    OrphanedWorktreeCheck,
    ProjectConfigCheck,
    ReviewSkillCheck,
    RuntimeStateDirCheck,
    ShellCompletionCheck,
    StaleHumanWorktreeCheck,
    WorkspaceCommitCheck,
    WorkspaceConfigCheck,
    WorkspaceEnvCheck,
    WorktreeBranchCheck,
    commit_message,
)
from chimera.commands.doctor.core import Check, Exclusions, Finding
from chimera.commands.hook import install as hook_install
from chimera.commands.init import TEMPLATE
from chimera.config import UserError
from chimera.reaper import Straggler
from tests.cli import HeadlessRun, capture_runs, full_capture, register_other_harness
from tests.test_archive import legacy_archive, legacy_row, orphan_events
from chimera.worktrees import is_dirty, registered_worktrees
from tests.spawn import Orphans, orphans, running


def _ws(tmpdir: TempDir):
    ws = tmpdir.makedir('lycia')
    (ws / 'processes').mkdir()
    (ws / 'roles').mkdir()
    shutil.copy(TEMPLATE / '.gitignore', ws / '.gitignore')  # a healthy workspace
    return ws


def _project(tmpdir, ws, repo_path, *, name='proj', kind=None):
    project = ws / name
    data = {} if kind is None else {'kind': kind}
    data['repo'] = str(repo_path)
    tmpdir.dump(project / 'config.yaml', data)
    (project / 'worktrees').mkdir()
    return project


def _human_worktree(repo, project, goal, *, ahead=False, dirty=False):
    worktree = project / 'worktrees' / f'{goal}-human'
    Git(repo.path)('worktree', 'add', '-b', f'{goal}/human', str(worktree), 'main')
    if ahead:
        Repo(worktree).commit_content('work')
    if dirty:
        (worktree / 'scratch.txt').write_text('wip')
    return worktree


def _run(check: Check, ws, fix: bool = False, exclude: Exclusions | None = None) -> list[Finding]:
    return list(check.run(ws, fix, exclude if exclude is not None else Exclusions()))


def _config(path):
    return yaml.safe_load((path / 'config.yaml').read_text())


def _env_finding(ws, where: str) -> Finding:
    """The workspace-env finding text — where: the '… is not set'/'… not this workspace' clause."""
    return Finding(
        'workspace-env',
        f'$CHIMERA_WORKSPACE {where} — '
        'add to your shell profile (~/.zshrc, ~/.bashrc, ~/.profile):\n'
        f'    export CHIMERA_WORKSPACE="{ws}"',
        resolved=False,
        fixable=False,
    )


class TestWorkspaceConfig:
    def test_missing_reports_without_writing(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(
            _run(WorkspaceConfigCheck(), ws),
            expected=[
                Finding(
                    'workspace-config', f'{ws}/config.yaml missing', resolved=False, fixable=True
                )
            ],
        )
        assert not (ws / 'config.yaml').exists()  # report only, nothing written

    def test_missing_fixed(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(
            _run(WorkspaceConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'workspace-config', f'{ws}/config.yaml missing', resolved=True, fixable=True
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace'})

    def test_legacy_keeps_other_keys(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'name': 'lycia'})
        compare(
            _run(WorkspaceConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'workspace-config',
                    f'{ws}/config.yaml missing kind: workspace',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace', 'name': 'lycia'})

    def test_excluded_fix_reports_without_writing(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(
            _run(WorkspaceConfigCheck(), ws, fix=True, exclude=Exclusions(('workspace-config',))),
            expected=[
                Finding(
                    'workspace-config', f'{ws}/config.yaml missing', resolved=False, fixable=True
                )
            ],
        )
        assert not (ws / 'config.yaml').exists()  # the excluded fix never ran

    def test_already_current_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        compare(_run(WorkspaceConfigCheck(), ws), expected=[])

    def test_wrong_kind_not_fixable(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'project'})
        compare(
            _run(WorkspaceConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'workspace-config',
                    f'{ws}/config.yaml has kind: project at the workspace root',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'project'})  # left untouched

    def test_with_repo_is_not_stamped(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'repo': '/some/repo'})  # a project config, not a root
        compare(
            _run(WorkspaceConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'workspace-config',
                    f'{ws}/config.yaml looks like a project (has repo:), not a workspace root',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        compare(_config(ws), expected={'repo': '/some/repo'})  # never gets kind: workspace


class TestGitignore:
    def test_current_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(GitignoreCheck(), _ws(tmpdir)), expected=[])

    def test_missing_entry_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / '.gitignore').write_text('*.lock\nservices-running.jsonl\n*/repo/\n*/worktrees/\n')
        compare(
            _run(GitignoreCheck(), ws),
            expected=[
                Finding(
                    'gitignore',
                    f"{ws / '.gitignore'} missing 'state/'",
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_excluded_entry_not_written(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        gitignore = ws / '.gitignore'
        gitignore.write_text('*.lock\nservices-running.jsonl\n*/worktrees/\n')
        compare(
            _run(GitignoreCheck(), ws, fix=True, exclude=Exclusions(('*/repo/',))),
            expected=[
                Finding('gitignore', f"{gitignore} missing 'state/'", resolved=True, fixable=True),
                Finding(
                    'gitignore', f"{gitignore} missing '*/repo/'", resolved=False, fixable=True
                ),
            ],
        )
        compare(  # the excluded entry stays missing; the other was appended
            gitignore.read_text(),
            expected='*.lock\nservices-running.jsonl\n*/worktrees/\nstate/\n',
        )

    def test_missing_entry_appended_after_an_unterminated_final_line(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / '.gitignore').write_text('*.lock\nservices-running.jsonl\n*/repo/\n*/worktrees/')
        compare(
            _run(GitignoreCheck(), ws, fix=True),
            expected=[
                Finding(
                    'gitignore',
                    f"{ws / '.gitignore'} missing 'state/'",
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(
            (ws / '.gitignore').read_text(),
            expected='*.lock\nservices-running.jsonl\n*/repo/\n*/worktrees/\nstate/\n',
        )

    def test_keeps_unrelated_custom_entries(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / '.gitignore').write_text('.DS_Store\n')  # the user's own, none of ours
        _run(GitignoreCheck(), ws, fix=True)
        compare(
            (ws / '.gitignore').read_text(),
            expected='.DS_Store\n*.lock\nservices-running.jsonl\nstate/\n*/repo/\n*/worktrees/\n',
        )

    def test_absent_file_created(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / '.gitignore').unlink()
        compare(
            _run(GitignoreCheck(), ws, fix=True),
            expected=[
                Finding(
                    'gitignore',
                    f'{ws / ".gitignore"} missing {entry!r}',
                    resolved=True,
                    fixable=True,
                )
                for entry in (
                    '*.lock',
                    'services-running.jsonl',
                    'state/',
                    '*/repo/',
                    '*/worktrees/',
                )
            ],
        )
        compare(
            (ws / '.gitignore').read_text(),
            expected='*.lock\nservices-running.jsonl\nstate/\n*/repo/\n*/worktrees/\n',
        )


NOON = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


class TestHarnessContract:
    # everything chimera knows about a harness is observed, not promised, so it will
    # drift — and drift nobody notices is the expensive kind

    def _archive(self, tmpdir: TempDir, *sessions: ArchiveSession) -> Path:
        ws = _ws(tmpdir)
        with Archive.open(ws / 'state' / 'archive.db') as store:
            for session in sessions:
                store.record_session(session)
        return ws

    def _session(self, native_id: str, **kw: Any) -> ArchiveSession:
        return ArchiveSession(
            platform='claude',
            native_id=native_id,
            status='startup',
            started_at=NOON,
            **kw,
        )

    def test_no_archive_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(HarnessContractCheck(), _ws(tmpdir)), expected=[])

    def test_a_legacy_archive_defers_to_the_schema_check(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'state').mkdir(parents=True)
        legacy_archive(ws / 'state' / 'archive.db')
        compare(_run(HarnessContractCheck(), ws), expected=[])

    def test_a_well_formed_session_is_silent(self, tmpdir: TempDir) -> None:
        ws = self._archive(tmpdir, self._session('uuid-1', transcript=Path('/t/uuid-1.jsonl')))
        compare(_run(HarnessContractCheck(), ws), expected=[])

    def test_a_transcript_that_stopped_naming_its_session_is_reported(
        self, tmpdir: TempDir
    ) -> None:
        # identity anchors on the stem; if that stops holding, resume hands out ids the
        # harness no longer knows
        ws = self._archive(tmpdir, self._session('uuid-1', transcript=Path('/t/other.jsonl')))
        [finding] = _run(HarnessContractCheck(), ws)
        assert 'transcript is named other' in finding.message
        assert not finding.fixable  # a harness changed under us; that is a human's to read

    def test_a_branch_with_nothing_to_inherit_from_is_reported(self, tmpdir: TempDir) -> None:
        ws = self._archive(
            tmpdir, self._session('fork', cwd=Path('/wt'), transcript=Path('/t/fork.jsonl'))
        )
        with Archive.open(ws / 'state' / 'archive.db') as store:
            store.record_event(Event(at=NOON, kind='branched', platform='claude', native_id='fork'))
        [finding] = _run(HarnessContractCheck(), ws)
        assert 'can have inherited nothing' in finding.message

    def test_a_branch_beside_its_parent_is_silent(self, tmpdir: TempDir) -> None:
        ws = self._archive(
            tmpdir,
            self._session('parent', cwd=Path('/wt'), transcript=Path('/t/parent.jsonl')),
            self._session('fork', cwd=Path('/wt'), transcript=Path('/t/fork.jsonl')),
        )
        with Archive.open(ws / 'state' / 'archive.db') as store:
            store.record_event(Event(at=NOON, kind='branched', platform='claude', native_id='fork'))
        compare(_run(HarnessContractCheck(), ws), expected=[])

    def test_it_logs_the_versions_it_saw(self, tmpdir: TempDir, full_logs: LogCapture) -> None:
        # a session recorded under a build sessions.md has never validated is the alarm
        ws = self._archive(
            tmpdir,
            self._session(
                'uuid-1',
                transcript=Path('/t/uuid-1.jsonl'),
                harness_version='claude-code_2-1-220_agent',
            ),
        )
        _run(HarnessContractCheck(), ws)
        full_logs.check_present(
            {
                'level': 'INFO',
                'message': 'doctor: harness contract checked',
                'sessions': 1,
                'versions': ['claude-code_2-1-220_agent'],
            }
        )


class TestArchiveSchema:
    def test_no_archive_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(ArchiveSchemaCheck(), _ws(tmpdir)), expected=[])

    def test_a_current_archive_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        Archive.open(ws / 'state' / 'archive.db').close()
        compare(_run(ArchiveSchemaCheck(), ws), expected=[])

    def test_a_legacy_archive_is_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        path = ws / 'state' / 'archive.db'
        path.parent.mkdir(parents=True)
        legacy_archive(path)
        compare(
            _run(ArchiveSchemaCheck(), ws),
            expected=[
                Finding(
                    'archive-schema',
                    f'{path} predates the trimmed session schema',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert needs_migration(path)  # reported only — nothing touched without --fix

    def test_fix_migrates_it(self, tmpdir: TempDir, full_logs: LogCapture) -> None:
        ws = _ws(tmpdir)
        path = ws / 'state' / 'archive.db'
        path.parent.mkdir(parents=True)
        legacy_archive(path, [legacy_row('a', manager='chimera', name='p@g@agent')])
        [finding] = _run(ArchiveSchemaCheck(), ws, fix=True)
        assert finding.resolved
        assert not needs_migration(path)
        with Archive.open(path) as store:
            compare([s.address for s in store.sessions()], expected=['p@g@agent'])
        full_logs.check_present(
            {
                'level': 'INFO',
                'message': 'doctor: archive rebuilt',
                'path': str(path),
                'sessions': 1,
            }
        )
        # the migration must leave the timeline writable, not merely intact
        with Archive.open(path) as store:
            store.record_event(Event(at=NOON, kind=ACTIVE, platform='claude', native_id='a'))

    def test_the_persona_is_read_from_either_config_shape(self) -> None:
        # captain: is a name or a mapping carrying one; anything else means no chat row
        # is recognised as the captain's — never an exception out of the repair command
        compare(_persona({'captain': 'pegasus'}), expected='pegasus')
        compare(_persona({'captain': {'name': 'pegasus', 'model': 'opus'}}), expected='pegasus')
        for odd in ({'captain': {'model': 'opus'}}, {'captain': 42}, {}, None):
            assert _persona(odd) is None

    def test_events_pointing_at_a_dropped_table_are_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        path = ws / 'state' / 'archive.db'
        path.parent.mkdir(parents=True)
        orphan_events(path)
        compare(
            _run(ArchiveSchemaCheck(), ws),
            expected=[
                Finding(
                    'archive-schema',
                    f'{path} has events pointing at a dropped table',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert events_orphaned(path)  # reported only — nothing touched without --fix

    def test_fix_rebuilds_orphaned_events(self, tmpdir: TempDir, full_logs: LogCapture) -> None:
        ws = _ws(tmpdir)
        path = ws / 'state' / 'archive.db'
        path.parent.mkdir(parents=True)
        orphan_events(path)
        [finding] = _run(ArchiveSchemaCheck(), ws, fix=True)
        assert finding.resolved
        assert not events_orphaned(path)
        with Archive.open(path) as store:
            compare([e.kind for e in store.events()], expected=['startup'])
            store.record_event(Event(at=NOON, kind=ACTIVE, platform='claude', native_id='a'))
        full_logs.check_present(
            {
                'level': 'INFO',
                'message': 'doctor: archive rebuilt',
                'path': str(path),
                'events': 1,
            }
        )


class TestOpenSessions:
    # repair belongs in the repair command: reconciliation only ever ran as a side effect
    # of a lister, so anyone reaching for `ch doctor` when something looked wrong skipped
    # it. A real workspace carried 57 open rows of 271, 50 of them long dead.

    def _archived(self, ws: Path, native_id: str) -> None:
        with Archive.open(ws / 'state' / 'archive.db') as store:
            store.record_session(
                ArchiveSession(
                    platform='claude',
                    native_id=native_id,
                    status='startup',
                    started_at=NOON,
                    workspace=ws.name,
                )
            )

    def test_no_archive_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(OpenSessionCheck(), _ws(tmpdir)), expected=[])

    def test_an_open_session_no_harness_reports_is_reported(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        self._archived(ws, 'ghost')
        replace.on_class(Claude.sessions, lambda self: [])
        compare(
            _run(OpenSessionCheck(), ws),
            expected=[
                Finding(
                    'open-sessions',
                    '1 archived sessions are open that no harness reports',
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_fix_closes_it(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        self._archived(ws, 'ghost')
        replace.on_class(Claude.sessions, lambda self: [])
        [finding] = _run(OpenSessionCheck(), ws, fix=True)
        assert finding.resolved
        with Archive.open(ws / 'state' / 'archive.db') as store:
            compare([s.status for s in store.sessions()], expected=['reconciled'])

    def test_a_live_session_is_left_alone(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        self._archived(ws, 'working')
        replace.on_class(
            Claude.sessions, lambda self: [AgentSession('working', 'n', 'idle', ws, None)]
        )
        compare(_run(OpenSessionCheck(), ws, fix=True), expected=[])

    def test_an_unavailable_harness_closes_nothing(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # inherited from reconcile: an empty registry we could not consult is not an
        # empty machine, and this check must not be the thing that forgets that
        ws = _ws(tmpdir)
        self._archived(ws, 'ghost')
        replace.on_class(Claude.sessions, lambda self: [])
        replace.in_environ('PATH', '')
        [finding] = _run(OpenSessionCheck(), ws, fix=True)
        assert not finding.resolved
        with Archive.open(ws / 'state' / 'archive.db') as store:
            compare([s.status for s in store.sessions()], expected=['startup'])

    def test_an_archive_awaiting_migration_is_left_to_the_schema_check(
        self, tmpdir: TempDir
    ) -> None:
        ws = _ws(tmpdir)
        path = ws / 'state' / 'archive.db'
        path.parent.mkdir(parents=True)
        legacy_archive(path, [legacy_row('a')])
        compare(_run(OpenSessionCheck(), ws), expected=[])  # cannot even be read yet


class TestStateDir:
    def test_current_layout_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'state').mkdir()
        compare(_run(RuntimeStateDirCheck(), ws), expected=[])

    def test_legacy_logs_migrated_to_state(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        logs = ws / 'logs'
        (logs / 'context').mkdir(parents=True)  # the whole dir moves
        (logs / 'chimera.jsonl').write_text('{}\n')
        compare(
            _run(RuntimeStateDirCheck(), ws, fix=True),
            expected=[
                Finding(
                    'state-dir',
                    'legacy logs/ → state/ (chimera.jsonl → log.jsonl)',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        assert not logs.exists()
        assert (ws / 'state' / 'log.jsonl').exists()
        assert (ws / 'state' / 'context').is_dir()
        assert not (ws / 'state' / 'chimera.jsonl').exists()

    def test_legacy_logs_without_a_log_file(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'logs' / 'context').mkdir(parents=True)  # context only, no chimera.jsonl
        _run(RuntimeStateDirCheck(), ws, fix=True)
        assert (ws / 'state' / 'context').is_dir()
        assert not (ws / 'state' / 'log.jsonl').exists()

    def test_legacy_logs_reported_without_fix(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'logs').mkdir()
        compare(
            _run(RuntimeStateDirCheck(), ws),
            expected=[
                Finding(
                    'state-dir',
                    'legacy logs/ → state/ (chimera.jsonl → log.jsonl)',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert (ws / 'logs').is_dir()  # untouched without --fix

    def test_logs_collision_is_reported_not_clobbered(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'logs').mkdir()
        (ws / 'state').mkdir()
        compare(
            _run(RuntimeStateDirCheck(), ws, fix=True),
            expected=[
                Finding(
                    'state-dir',
                    f'legacy logs/ and state/ both exist under {ws} — merge by hand',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        assert (ws / 'logs').is_dir()  # left for a human

    def test_legacy_comms_migrated_to_state_mail(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'comms' / 'pegasus' / 'new').mkdir(parents=True)
        compare(
            _run(RuntimeStateDirCheck(), ws, fix=True),
            expected=[
                Finding('state-dir', 'legacy comms/ → state/mail/', resolved=True, fixable=True)
            ],
        )
        assert not (ws / 'comms').exists()
        assert (ws / 'state' / 'mail' / 'pegasus' / 'new').is_dir()

    def test_comms_collision_is_reported_not_clobbered(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        (ws / 'comms').mkdir()
        (ws / 'state' / 'mail').mkdir(parents=True)
        compare(
            _run(RuntimeStateDirCheck(), ws, fix=True),
            expected=[
                Finding(
                    'state-dir',
                    f'legacy comms/ and state/mail/ both exist under {ws} — merge by hand',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        assert (ws / 'comms').is_dir()


class TestWorkspaceEnv:
    def test_unset_reports_export_line(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        replace.in_environ('CHIMERA_WORKSPACE', not_there)
        compare(_run(WorkspaceEnvCheck(), ws), expected=[_env_finding(ws, 'is not set')])

    def test_set_to_this_workspace_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        replace.in_environ('CHIMERA_WORKSPACE', str(ws))
        compare(_run(WorkspaceEnvCheck(), ws), expected=[])

    def test_pointing_elsewhere_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        other = tmpdir.makedir('other')
        replace.in_environ('CHIMERA_WORKSPACE', str(other))
        compare(
            _run(WorkspaceEnvCheck(), ws),
            expected=[_env_finding(ws, f'is {other}, not this workspace')],
        )


class TestWorkspaceDirs:
    def test_current_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(WorkspaceDirsCheck(), _ws(tmpdir)), expected=[])

    def test_missing_dir_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        shutil.rmtree(ws / 'roles')
        compare(
            _run(WorkspaceDirsCheck(), ws),
            expected=[
                Finding('workspace-dirs', f'{ws / "roles"} missing', resolved=False, fixable=True)
            ],
        )

    def test_missing_dir_fixed(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        shutil.rmtree(ws / 'roles')
        compare(
            _run(WorkspaceDirsCheck(), ws, fix=True),
            expected=[
                Finding('workspace-dirs', f'{ws / "roles"} missing', resolved=True, fixable=True)
            ],
        )
        tmpdir.compare(['.gitkeep'], path=ws / 'roles')  # tracked once workspace-clean commits

    def test_excluded_not_created(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        shutil.rmtree(ws / 'roles')
        compare(
            _run(WorkspaceDirsCheck(), ws, fix=True, exclude=Exclusions(('workspace-dirs',))),
            expected=[
                Finding('workspace-dirs', f'{ws / "roles"} missing', resolved=False, fixable=True)
            ],
        )
        assert not (ws / 'roles').exists()


def _no_captain(ws, *, resolved: bool = False) -> Finding:
    return Finding(
        'captain',
        f'{ws}/config.yaml has no captain: — the workspace has never named its captain persona',
        resolved=resolved,
        fixable=True,
    )


def _no_directives(ws) -> Finding:
    return Finding(
        'captain',
        f'{ws / "roles" / "captain"} has no *.md directive files for the captain role',
        resolved=False,
        fixable=False,
    )


class TestCaptain:
    def test_missing_config_reported_without_writing(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(_run(CaptainCheck(), ws), expected=[_no_captain(ws)])
        assert not (ws / 'config.yaml').exists()

    def test_missing_config_fixed(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(_run(CaptainCheck(), ws, fix=True), expected=[_no_captain(ws, resolved=True)])
        compare(_config(ws), expected={'captain': 'captain'})

    def test_missing_key_keeps_other_keys(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        compare(_run(CaptainCheck(), ws, fix=True), expected=[_no_captain(ws, resolved=True)])
        compare(_config(ws), expected={'kind': 'workspace', 'captain': 'captain'})

    def test_excluded_fix_not_written(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(
            _run(CaptainCheck(), ws, fix=True, exclude=Exclusions(('captain',))),
            expected=[_no_captain(ws)],
        )
        assert not (ws / 'config.yaml').exists()

    def test_named_captain_with_no_directive_dir_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace', 'captain': 'pegasus'})
        compare(_run(CaptainCheck(), ws, fix=True), expected=[_no_directives(ws)])  # unfixable
        assert not (ws / 'roles' / 'captain').exists()

    def test_named_captain_with_empty_directive_dir_reported(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace', 'captain': 'pegasus'})
        (ws / 'roles' / 'captain').mkdir()
        compare(_run(CaptainCheck(), ws), expected=[_no_directives(ws)])

    def test_directives_only_in_a_subdir_still_reported(self, tmpdir: TempDir) -> None:
        # The launch render reads roles dirs non-recursively, so a nested *.md
        # injects nothing — the check must not count it as a directive.
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace', 'captain': 'pegasus'})
        drafts = ws / 'roles' / 'captain' / 'drafts'
        drafts.mkdir(parents=True)
        (drafts / 'old.md').write_text('# stale\n')
        compare(_run(CaptainCheck(), ws), expected=[_no_directives(ws)])

    def test_named_captain_with_directives_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace', 'captain': 'pegasus'})
        directives = ws / 'roles' / 'captain'
        directives.mkdir()
        (directives / 'directives.md').write_text('# Pegasus\n')
        compare(_run(CaptainCheck(), ws), expected=[])

    def test_dict_form_captain_config_counts_as_named(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(
            'lycia/config.yaml',
            {'kind': 'workspace', 'captain': {'name': 'pegasus', 'model': 'opus'}},
        )
        compare(_run(CaptainCheck(), ws), expected=[_no_directives(ws)])


class TestOccupancyWarning:
    def test_absent_key_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace'})
        compare(_run(OccupancyWarningCheck(), ws), expected=[])

    def test_no_config_at_all_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        compare(_run(OccupancyWarningCheck(), ws), expected=[])

    def test_no_hooks_block_is_silent(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/config.yaml', {'kind': 'workspace', 'captain': 'pegasus'})
        compare(_run(OccupancyWarningCheck(), ws), expected=[])

    def test_stray_key_reported_without_fix(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(
            'lycia/config.yaml', {'kind': 'workspace', 'hooks': {'occupancy_warning': False}}
        )
        compare(
            _run(OccupancyWarningCheck(), ws),
            expected=[
                Finding(
                    'occupancy-warning',
                    f'{ws}/config.yaml has a stray hooks.occupancy_warning — no longer read',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace', 'hooks': {'occupancy_warning': False}})

    def test_fix_strips_the_key_and_the_now_empty_hooks_block(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(
            'lycia/config.yaml',
            {'kind': 'workspace', 'captain': 'pegasus', 'hooks': {'occupancy_warning': True}},
        )
        compare(
            _run(OccupancyWarningCheck(), ws, fix=True),
            expected=[
                Finding(
                    'occupancy-warning',
                    f'{ws}/config.yaml has a stray hooks.occupancy_warning — no longer read',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace', 'captain': 'pegasus'})

    def test_fix_keeps_other_hooks_keys(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(
            'lycia/config.yaml',
            {'kind': 'workspace', 'hooks': {'occupancy_warning': True, 'other': 'kept'}},
        )
        compare(
            _run(OccupancyWarningCheck(), ws, fix=True),
            expected=[
                Finding(
                    'occupancy-warning',
                    f'{ws}/config.yaml has a stray hooks.occupancy_warning — no longer read',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace', 'hooks': {'other': 'kept'}})

    def test_excluded_fix_not_written(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(
            'lycia/config.yaml', {'kind': 'workspace', 'hooks': {'occupancy_warning': True}}
        )
        compare(
            _run(OccupancyWarningCheck(), ws, fix=True, exclude=Exclusions(('occupancy-warning',))),
            expected=[
                Finding(
                    'occupancy-warning',
                    f'{ws}/config.yaml has a stray hooks.occupancy_warning — no longer read',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(_config(ws), expected={'kind': 'workspace', 'hooks': {'occupancy_warning': True}})


class TestProjectConfig:
    def test_legacy_upgraded(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        compare(
            _run(ProjectConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'project-config',
                    f'{project}/config.yaml missing kind: project',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(_config(project), expected={'kind': 'project', 'repo': str(git_repo.path)})

    def test_already_current_is_silent(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        _project(tmpdir, ws, git_repo.path, kind='project')
        compare(_run(ProjectConfigCheck(), ws), expected=[])

    def test_wrong_kind_with_repo_fixed(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(
            tmpdir, ws, git_repo.path, kind='workspace'
        )  # repo: proves it's a project
        compare(
            _run(ProjectConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'project-config',
                    f'{project}/config.yaml has kind: workspace but repo: marks it a project',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(_config(project), expected={'kind': 'project', 'repo': str(git_repo.path)})

    def test_unexpected_kind_without_repo_not_fixable(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        project = ws / 'weird'
        tmpdir.dump('lycia/weird/config.yaml', {'kind': 'bogus'})  # no repo to disambiguate
        compare(
            _run(ProjectConfigCheck(), ws, fix=True),
            expected=[
                Finding(
                    'project-config',
                    f'{project}/config.yaml has unexpected kind: bogus',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_no_kind_no_repo_not_fixable(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        project = ws / 'weird'
        tmpdir.dump('lycia/weird/config.yaml', {'something': 'else'})
        compare(
            _run(ProjectConfigCheck(), ws),
            expected=[
                Finding(
                    'project-config',
                    f'{project}/config.yaml has no kind and no repo',
                    resolved=False,
                    fixable=False,
                )
            ],
        )


class TestStaleHumanWorktree:
    def test_clean_removed_branch_survives(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _human_worktree(git_repo, project, 'g1')
        compare(
            _run(StaleHumanWorktreeCheck(), ws, fix=True),
            expected=[
                Finding(
                    'human-worktrees',
                    f'stale human worktree {worktree}',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        tmpdir.compare(path='lycia/proj/worktrees', expected=())
        compare(Git(git_repo.path).branches(), expected=['g1/human', 'main'])

    def test_clean_report_only_leaves_it(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _human_worktree(git_repo, project, 'g1')
        compare(
            _run(StaleHumanWorktreeCheck(), ws),
            expected=[
                Finding(
                    'human-worktrees',
                    f'stale human worktree {worktree}',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        tmpdir.compare(['g1-human'], path='lycia/proj/worktrees', recursive=False)

    def test_dirty_left_in_place(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _human_worktree(git_repo, project, 'g2', dirty=True)
        compare(
            _run(StaleHumanWorktreeCheck(), ws, fix=True),
            expected=[
                Finding(
                    'human-worktrees',
                    f'{worktree} has uncommitted changes — left in place',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        tmpdir.compare(['g2-human'], path='lycia/proj/worktrees', recursive=False)

    def test_unmerged_left_in_place(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _human_worktree(git_repo, project, 'g3', ahead=True)
        compare(
            _run(StaleHumanWorktreeCheck(), ws, fix=True),
            expected=[
                Finding(
                    'human-worktrees',
                    f'{worktree} has unmerged commits — left in place',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        tmpdir.compare(['g3-human'], path='lycia/proj/worktrees', recursive=False)

    def test_skips_project_without_a_live_repo(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/ref/config.yaml', {'kind': 'project'})  # no repo
        compare(_run(StaleHumanWorktreeCheck(), ws), expected=[])

    def test_ignores_unregistered_dir(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        (project / 'worktrees' / 'leftover-human').mkdir()  # looks human, not a worktree
        compare(_run(StaleHumanWorktreeCheck(), ws, fix=True), expected=[])


def _legacy_worktree(repo, project, goal, actor='agent', *, dirty=False):
    worktree = project / 'worktrees' / f'{goal}-{actor}'  # old dash-joined dir name
    Git(repo.path)('worktree', 'add', '-b', f'{goal}/{actor}', str(worktree), 'main')
    if dirty:
        (worktree / 'scratch.txt').write_text('wip')
    return worktree


class TestLegacyWorktreeSeparator:
    def test_migrated(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _legacy_worktree(git_repo, project, 'my-goal')
        compare(
            _run(LegacyWorktreeSeparatorCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-separator',
                    'legacy worktree my-goal-agent → my-goal@agent',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        canonical = (project / 'worktrees' / 'my-goal@agent').resolve()
        tmpdir.compare(['my-goal@agent'], path='lycia/proj/worktrees', recursive=False)  # renamed
        compare(
            registered_worktrees(Git(git_repo.path)),
            expected={git_repo.path.resolve(), canonical},
        )

    def test_report_only_leaves_it(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _legacy_worktree(git_repo, project, 'my-goal')
        compare(
            _run(LegacyWorktreeSeparatorCheck(), ws),
            expected=[
                Finding(
                    'worktree-separator',
                    'legacy worktree my-goal-agent → my-goal@agent',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        tmpdir.compare(
            ['my-goal-agent'], path='lycia/proj/worktrees', recursive=False
        )  # left as-is

    def test_preserves_uncommitted_work(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _legacy_worktree(git_repo, project, 'my-goal', dirty=True)
        _run(LegacyWorktreeSeparatorCheck(), ws, fix=True)
        compare(
            (project / 'worktrees' / 'my-goal@agent' / 'scratch.txt').read_text(), expected='wip'
        )

    def test_migrates_non_human_actors(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _legacy_worktree(git_repo, project, 'g', actor='reviewer')
        compare(
            _run(LegacyWorktreeSeparatorCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-separator',
                    'legacy worktree g-reviewer → g@reviewer',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        tmpdir.compare(['g@reviewer'], path='lycia/proj/worktrees', recursive=False)

    def test_ignores_human_worktrees(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _human_worktree(git_repo, project, 'g')  # the human-worktrees check owns these
        compare(_run(LegacyWorktreeSeparatorCheck(), ws), expected=[])

    def test_skips_already_canonical(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = project / 'worktrees' / 'g@agent'
        Git(git_repo.path)('worktree', 'add', '-b', 'g/agent', str(worktree), 'main')
        compare(_run(LegacyWorktreeSeparatorCheck(), ws, fix=True), expected=[])

    def test_skips_project_without_a_live_repo(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, ws / 'proj' / 'repo')  # repo path doesn't exist
        (project / 'worktrees' / 'g-agent').mkdir()
        compare(_run(LegacyWorktreeSeparatorCheck(), ws), expected=[])

    def test_ignores_non_goal_actor_branch(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = project / 'worktrees' / 'sidequest'
        Git(git_repo.path)(
            'worktree', 'add', '-b', 'sidequest', str(worktree), 'main'
        )  # no goal/actor
        compare(_run(LegacyWorktreeSeparatorCheck(), ws, fix=True), expected=[])

    def test_skips_stale_registration(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _legacy_worktree(git_repo, project, 'g')
        shutil.rmtree(worktree)  # registered but the dir is gone — can't read its branch
        compare(_run(LegacyWorktreeSeparatorCheck(), ws), expected=[])

    def test_ignores_nested_prefix_branch(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = project / 'worktrees' / 'old-goal@A'
        Git(git_repo.path)('worktree', 'add', '-b', 'parked/new-goal/A', str(worktree), 'main')
        compare(_run(LegacyWorktreeSeparatorCheck(), ws, fix=True), expected=[])
        tmpdir.compare(['old-goal@A'], path='lycia/proj/worktrees', recursive=False)


def _agent_worktree(repo, project, goal, actor='agent'):
    worktree = project / 'worktrees' / f'{goal}@{actor}'
    Git(repo.path)('worktree', 'add', '-b', f'{goal}/{actor}', str(worktree), 'main')
    return worktree.resolve()  # the check reports the resolved path (from registered_worktrees)


def _flip(worktree, to='stray'):
    Git(worktree)('checkout', '-b', to)  # a GUI parks the worktree on the wrong branch


class TestWorktreeBranch:
    def test_correct_branch_is_silent(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _agent_worktree(git_repo, project, 'g')
        compare(_run(WorktreeBranchCheck(), ws), expected=[])

    def test_wrong_branch_fixed(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        seed = Git(git_repo.path).rev_parse('main', short=False)  # both branches sit at seed
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(WorktreeBranchCheck(), ws, fix=True),
                expected=[
                    Finding(
                        'worktree-branch',
                        f'{worktree} is on stray, expected g/agent',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        compare(Git(worktree)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='g/agent')
        log.check(
            (
                'worktree-branch: refs',
                {
                    'worktree': str(worktree),
                    'git': {'before': {'stray': seed}, 'after': {'g/agent': seed}},
                },
            )
        )

    def test_wrong_branch_report_only(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        compare(
            _run(WorktreeBranchCheck(), ws),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on stray, expected g/agent',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(Git(worktree)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='stray')

    def test_dirty_left_in_place(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        (worktree / 'scratch.txt').write_text('wip')
        compare(
            _run(WorktreeBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on stray, expected g/agent — uncommitted changes, left in place',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        compare(Git(worktree)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='stray')

    def test_leftover_worktree_removed(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree, to='parked/g/agent')
        git = Git(git_repo.path)
        git('branch', '-D', 'g/agent')  # the goal is finished; the work lives on parked/…
        sha = git.rev_parse('parked/g/agent', short=False)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(WorktreeBranchCheck(), ws, fix=True),
                expected=[
                    Finding(
                        'worktree-branch',
                        f'{worktree} is on parked/g/agent, but branch g/agent is gone '
                        '— leftover worktree',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        tmpdir.compare(path='lycia/proj/worktrees', expected=())
        assert 'parked/g/agent' in git.branches()  # the work survives
        log.check(
            (
                'worktree-branch: removed',
                {'worktree': str(worktree), 'branch': 'parked/g/agent', 'sha': sha},
            )
        )

    def test_leftover_worktree_report_only(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        Git(git_repo.path)('branch', '-D', 'g/agent')
        compare(
            _run(WorktreeBranchCheck(), ws),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on stray, but branch g/agent is gone — leftover worktree',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        tmpdir.compare(['g@agent'], path='lycia/proj/worktrees', recursive=False)  # left as-is

    def test_leftover_dirty_left_in_place(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        Git(git_repo.path)('branch', '-D', 'g/agent')
        (worktree / 'scratch.txt').write_text('wip')
        compare(
            _run(WorktreeBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on stray, but branch g/agent is gone '
                    '— uncommitted changes, left in place',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        compare((worktree / 'scratch.txt').read_text(), expected='wip')

    def test_leftover_detached_left_in_place(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        Git(worktree)('checkout', '--detach')
        Git(git_repo.path)('branch', '-D', 'g/agent')  # HEAD may be the commits' only anchor
        compare(
            _run(WorktreeBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on HEAD, but branch g/agent is gone — detached, left in place',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        tmpdir.compare(['g@agent'], path='lycia/proj/worktrees', recursive=False)

    def test_detached_head_fixed(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        Git(worktree)('checkout', '--detach')
        compare(
            _run(WorktreeBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on HEAD, expected g/agent',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(Git(worktree)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='g/agent')

    def test_excluded_worktree_left_alone(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        compare(
            _run(WorktreeBranchCheck(), ws, fix=True, exclude=Exclusions((str(worktree),))),
            expected=[
                Finding(
                    'worktree-branch',
                    f'{worktree} is on stray, expected g/agent',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(Git(worktree)('rev-parse', '--abbrev-ref', 'HEAD').strip(), expected='stray')

    def test_ignores_human_actor(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _flip(_agent_worktree(git_repo, project, 'g', actor='human'))  # humans aren't policed
        compare(_run(WorktreeBranchCheck(), ws), expected=[])

    def test_ignores_dir_without_separator(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        Git(git_repo.path)(
            'worktree', 'add', '-b', 'sidequest', str(project / 'worktrees' / 'sidequest'), 'main'
        )
        compare(_run(WorktreeBranchCheck(), ws), expected=[])

    def test_skips_stale_registration(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = _agent_worktree(git_repo, project, 'g')
        _flip(worktree)
        shutil.rmtree(worktree)  # registered but gone — can't read its branch
        compare(_run(WorktreeBranchCheck(), ws), expected=[])

    def test_skips_project_without_a_live_repo(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        _project(tmpdir, ws, ws / 'proj' / 'repo')  # repo path doesn't exist
        compare(_run(WorktreeBranchCheck(), ws), expected=[])


def _cloned_project(tmpdir, ws):
    """A project whose repo is a clone of an origin (so `main` is pushed)."""
    origin = Repo.make(tmpdir / 'origin')
    origin.commit_content('seed')
    local = Repo.clone(origin.path, tmpdir / 'repo')
    return local, _project(tmpdir, ws, local.path)


def _bare_branch(repo, ref, base='main'):
    Git(repo.path)('branch', '--no-track', ref, base)


class TestInertBranch:
    def test_pushed_branch_deleted(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        repo, project = _cloned_project(tmpdir, ws)
        _agent_worktree(repo, project, 'g')  # makes 'g' a known goal
        _bare_branch(repo, 'g/human')  # sits at main, which is on origin/main
        seed = Git(repo.path).rev_parse('g/human', short=False)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(InertBranchCheck(), ws, fix=True),
                expected=[
                    Finding(
                        'inert-branches',
                        'g/human points at an already-integrated commit — inert',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        assert 'g/human' not in set(Git(repo.path).branches())
        log.check(('inert-branches: refs', {'git': {'before': {'g/human': seed}, 'after': {}}}))

    def test_report_only_leaves_it(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        repo, project = _cloned_project(tmpdir, ws)
        _agent_worktree(repo, project, 'g')
        _bare_branch(repo, 'g/human')
        compare(
            _run(InertBranchCheck(), ws),
            expected=[
                Finding(
                    'inert-branches',
                    'g/human points at an already-integrated commit — inert',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert 'g/human' in set(Git(repo.path).branches())

    def test_excluded_branch_reported_but_kept(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        repo, project = _cloned_project(tmpdir, ws)
        _agent_worktree(repo, project, 'g')
        _bare_branch(repo, 'g/human')
        compare(
            _run(InertBranchCheck(), ws, fix=True, exclude=Exclusions(('g/human',))),
            expected=[
                Finding(
                    'inert-branches',
                    'g/human points at an already-integrated commit — inert',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert 'g/human' in set(Git(repo.path).branches())

    def test_ancestor_of_local_default_deleted_without_a_remote(
        self, tmpdir: TempDir, git_repo: Repo
    ) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)  # no origin at all
        _agent_worktree(git_repo, project, 'g')
        _bare_branch(git_repo, 'g/human')  # == main tip → ancestor of local main
        compare(
            _run(InertBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'inert-branches',
                    'g/human points at an already-integrated commit — inert',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        assert 'g/human' not in set(Git(git_repo.path).branches())

    def test_branch_with_unique_unpushed_work_kept(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _agent_worktree(git_repo, project, 'g')
        temp = project / 'worktrees' / 'g@human'  # commit on human, then drop the worktree
        Git(git_repo.path)('worktree', 'add', '-b', 'g/human', str(temp), 'main')
        Repo(temp).commit_content('unpushed human work')
        Git(git_repo.path)('worktree', 'remove', str(temp))  # g/human now bare and ahead of main
        compare(_run(InertBranchCheck(), ws), expected=[])  # unique work, not integrated → kept

    def test_checked_out_branch_left_alone(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _agent_worktree(git_repo, project, 'g')
        Git(git_repo.path)('worktree', 'add', '-b', 'g/human', str(tmpdir / 'human'), 'main')
        compare(_run(InertBranchCheck(), ws), expected=[])  # checked out → never force-deleted

    def test_agent_branch_never_flagged(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        _agent_worktree(git_repo, project, 'g')  # only g/agent, sitting at main
        compare(_run(InertBranchCheck(), ws), expected=[])

    def test_custom_actor_flagged(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        repo, project = _cloned_project(tmpdir, ws)
        _agent_worktree(repo, project, 'g')
        _bare_branch(repo, 'g/reviewer')  # not human-specific
        compare(
            _run(InertBranchCheck(), ws, fix=True),
            expected=[
                Finding(
                    'inert-branches',
                    'g/reviewer points at an already-integrated commit — inert',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        assert 'g/reviewer' not in set(Git(repo.path).branches())

    def test_ignores_a_branch_whose_goal_has_no_agent_worktree(
        self, tmpdir: TempDir, git_repo: Repo
    ) -> None:
        ws = _ws(tmpdir)
        _project(tmpdir, ws, git_repo.path)
        _bare_branch(git_repo, 'g/human')  # no g@agent worktree → 'g' isn't a known goal
        compare(_run(InertBranchCheck(), ws), expected=[])

    def test_skips_project_without_a_live_repo(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        _project(tmpdir, ws, ws / 'proj' / 'repo')  # repo path doesn't exist
        compare(_run(InertBranchCheck(), ws), expected=[])


class TestOrphanedWorktree:
    def test_registration_pruned(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = project / 'worktrees' / 'gone@agent'
        Git(git_repo.path)('worktree', 'add', '-b', 'gone/agent', str(worktree), 'main')
        shutil.rmtree(worktree)  # registration is now stale
        compare(
            _run(OrphanedWorktreeCheck(), ws, fix=True),
            expected=[
                Finding(
                    'orphaned-worktrees',
                    f'stale worktree registration for {worktree.resolve()}',
                    resolved=True,
                    fixable=True,
                )
            ],
        )
        compare(registered_worktrees(Git(git_repo.path)), expected={git_repo.path.resolve()})

    def test_registration_report_only_keeps_it(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        worktree = project / 'worktrees' / 'gone@agent'
        Git(git_repo.path)('worktree', 'add', '-b', 'gone/agent', str(worktree), 'main')
        shutil.rmtree(worktree)
        compare(
            _run(OrphanedWorktreeCheck(), ws),
            expected=[
                Finding(
                    'orphaned-worktrees',
                    f'stale worktree registration for {worktree.resolve()}',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(
            registered_worktrees(Git(git_repo.path)),
            expected={git_repo.path.resolve(), worktree.resolve()},
        )

    def test_leftover_dir_reported(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        project = _project(tmpdir, ws, git_repo.path)
        leftover = project / 'worktrees' / 'random'  # a dir that was never a git worktree
        leftover.mkdir()
        compare(
            _run(OrphanedWorktreeCheck(), ws),
            expected=[
                Finding(
                    'orphaned-worktrees',
                    f'{leftover} is not a registered worktree',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_none_when_clean(self, tmpdir: TempDir, git_repo: Repo) -> None:
        ws = _ws(tmpdir)
        _project(tmpdir, ws, git_repo.path)
        compare(_run(OrphanedWorktreeCheck(), ws), expected=[])

    def test_skips_project_without_a_live_repo(self, tmpdir: TempDir) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump('lycia/ref/config.yaml', {'kind': 'project'})
        compare(_run(OrphanedWorktreeCheck(), ws), expected=[])


class TestChimeraRepoDiscovery:
    def test_finds_the_nearest_checkout(self, tmpdir: TempDir) -> None:
        repo = tmpdir.makedir('repo')
        (repo / '.git').mkdir()
        nested = tmpdir.makedir('repo/src/pkg')
        compare(doctor_checks.chimera_repo(nested / 'checks.py'), expected=repo.resolve())

    def test_none_without_a_checkout(self, tmpdir: TempDir) -> None:
        nested = tmpdir.makedir('a/b/c')
        assert doctor_checks.chimera_repo(nested / 'checks.py') is None


def _chimera_clone(tmpdir: TempDir, replace: Replacer) -> tuple[Repo, Git]:
    """An origin repo and a clone wired together like a real dev checkout, patched in."""
    origin = Repo.make(tmpdir / 'origin')
    origin.commit_content('seed')
    local = Git.clone(origin, tmpdir / 'local')
    replace.in_module(doctor_checks.chimera_repo, lambda: local.path)
    return origin, local


class TestChimeraUpToDate:
    def test_no_checkout_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        replace.in_module(doctor_checks.chimera_repo, lambda: None)
        compare(_run(ChimeraUpToDateCheck(), _ws(tmpdir)), expected=[])

    def test_no_remote_is_silent(self, tmpdir: TempDir, replace: Replacer, git_repo: Repo) -> None:
        replace.in_module(doctor_checks.chimera_repo, lambda: git_repo.path)  # no origin at all
        compare(_run(ChimeraUpToDateCheck(), _ws(tmpdir)), expected=[])

    def test_logs_the_checkout_location(self, tmpdir: TempDir, replace: Replacer) -> None:
        _origin, local = _chimera_clone(tmpdir, replace)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            _run(ChimeraUpToDateCheck(), _ws(tmpdir))
        log.check(('chimera-up-to-date: checkout', {'repo': str(local.path)}))

    def test_logs_no_checkout_found(self, tmpdir: TempDir, replace: Replacer) -> None:
        replace.in_module(doctor_checks.chimera_repo, lambda: None)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            _run(ChimeraUpToDateCheck(), _ws(tmpdir))
        log.check(('chimera-up-to-date: checkout', {'repo': None}))

    def test_up_to_date_no_deploy_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        _chimera_clone(tmpdir, replace)
        compare(_run(ChimeraUpToDateCheck(), _ws(tmpdir)), expected=[])

    def test_deploy_matching_main_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        _origin, local = _chimera_clone(tmpdir, replace)
        local('branch', 'deploy', 'main')
        compare(_run(ChimeraUpToDateCheck(), _ws(tmpdir)), expected=[])

    def test_main_ahead_of_origin_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        _origin, local = _chimera_clone(tmpdir, replace)
        local('commit', '--allow-empty', '-m', 'unpushed')  # local has work origin lacks
        # origin is an ancestor of local — nothing to catch up, and not a divergence
        compare(_run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True), expected=[])

    def test_main_behind_origin_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        origin.commit_content('remote-ahead')  # local hasn't fetched this yet
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} main is behind origin/main',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        # the check's own `git fetch` ran even without --fix — origin/main is now current
        compare(
            local.rev_parse('origin/main', short=False),
            expected=origin.rev_parse('main', short=False),
        )

    def test_main_behind_origin_fast_forwarded(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        local('checkout', '-b', 'other')  # main isn't checked out here — branch -f can move it
        original = local.rev_parse('main', short=False)
        origin.commit_content('remote-ahead')
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
                expected=[
                    Finding(
                        'chimera-up-to-date',
                        f'{local.path} main fast-forwarded to origin/main',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        new_sha = origin.rev_parse('main', short=False)
        compare(local.rev_parse('main', short=False), expected=new_sha)
        log.check(
            ('chimera-up-to-date: checkout', {'repo': str(local.path)}),
            (
                'chimera-up-to-date: refs',
                {'git': {'before': {'main': original}, 'after': {'main': new_sha}}},
            ),
        )

    def test_main_behind_blocked_by_checkout_here(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        original = local.rev_parse('main', short=False)
        origin.commit_content('remote-ahead')  # local stays on main — branch -f refuses
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} main is behind origin/main — '
                    'could not fast-forward, branch checked out elsewhere',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(local.rev_parse('main', short=False), expected=original)  # left in place

    def test_main_diverged_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        origin.commit_content('remote-only')
        local('commit', '--allow-empty', '-m', 'local-only')  # local and origin now diverge
        diverged = local.rev_parse('main', short=False)
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} main has diverged from origin/main — needs a human to merge',
                    resolved=False,
                    fixable=False,
                )
            ],
        )
        compare(local.rev_parse('main', short=False), expected=diverged)  # untouched

    def test_deploy_mismatch_report_only(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        first = origin.rev_parse('main', short=False)
        origin.commit_content('second')
        local('fetch', 'origin')
        local('checkout', 'origin/main', '-B', 'main')  # local main now matches origin again
        local('branch', 'deploy', first)  # deploy lags behind
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} deploy does not point at main',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(local.rev_parse('deploy', short=False), expected=first)  # left in place

    def test_deploy_mismatch_fixed(self, tmpdir: TempDir, replace: Replacer) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        first = origin.rev_parse('main', short=False)
        second = origin.commit_content('second', short=False)
        local('fetch', 'origin')
        local('checkout', 'origin/main', '-B', 'main')
        local('branch', 'deploy', first)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
                expected=[
                    Finding(
                        'chimera-up-to-date',
                        f'{local.path} deploy repointed to main',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        compare(local.rev_parse('deploy', short=False), expected=second)
        log.check(
            ('chimera-up-to-date: checkout', {'repo': str(local.path)}),
            (
                'chimera-up-to-date: refs',
                {'git': {'before': {'deploy': first}, 'after': {'deploy': second}}},
            ),
        )

    def test_deploy_checked_out_clean_fast_forwarded(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        first = origin.rev_parse('main', short=False)
        origin.commit_content('second')
        local('fetch', 'origin')
        local('checkout', 'origin/main', '-B', 'main')
        local('branch', 'deploy', first)
        local('worktree', 'add', str(tmpdir / 'deploy-wt'), 'deploy')  # deploy is checked out
        second = local.rev_parse('main', short=False)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
                expected=[
                    Finding(
                        'chimera-up-to-date',
                        f'{local.path} deploy repointed to main',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        compare(local.rev_parse('deploy', short=False), expected=second)  # ff'd in its checkout
        log.check(
            ('chimera-up-to-date: checkout', {'repo': str(local.path)}),
            (
                'chimera-up-to-date: refs',
                {'git': {'before': {'deploy': first}, 'after': {'deploy': second}}},
            ),
        )

    def test_deploy_checked_out_dirty_left_in_place(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        first = origin.rev_parse('main', short=False)
        origin.commit_content('second')
        local('fetch', 'origin')
        local('checkout', 'origin/main', '-B', 'main')
        local('branch', 'deploy', first)
        local('worktree', 'add', str(tmpdir / 'deploy-wt'), 'deploy')
        (tmpdir / 'deploy-wt' / 'scratch.txt').write_text('wip')  # checkout has uncommitted work
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} deploy does not point at main — could not repoint; its '
                    'checkout has uncommitted changes or has diverged from main, needs a human',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(local.rev_parse('deploy', short=False), expected=first)  # left in place

    def test_deploy_checked_out_diverged_left_in_place(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        origin, local = _chimera_clone(tmpdir, replace)
        first = origin.rev_parse('main', short=False)
        origin.commit_content('second')
        local('fetch', 'origin')
        local('checkout', 'origin/main', '-B', 'main')
        local('worktree', 'add', '-b', 'deploy', str(tmpdir / 'deploy-wt'), first)
        Repo(tmpdir / 'deploy-wt').commit_content('deploy-only')  # deploy now diverges from main
        diverged = Git(tmpdir / 'deploy-wt').rev_parse('deploy', short=False)
        compare(
            _run(ChimeraUpToDateCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'chimera-up-to-date',
                    f'{local.path} deploy does not point at main — could not repoint; its '
                    'checkout has uncommitted changes or has diverged from main, needs a human',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        compare(local.rev_parse('deploy', short=False), expected=diverged)  # left in place

    def test_advance_checkout_none_when_branch_not_checked_out(self, tmpdir: TempDir) -> None:
        repo = Repo.make(tmpdir / 'r')
        repo.commit_content('seed')
        repo('branch', 'deploy')  # exists, but no worktree has it checked out
        assert doctor_checks._advance_checkout(Git(repo.path), 'deploy', 'main') is None


def _shell_home(tmpdir: TempDir, replace: Replacer, shell: str):
    home = tmpdir.makedir('home')
    replace.in_environ('HOME', str(home))
    replace.in_environ('SHELL', f'/bin/{shell}')
    return home


class TestShellCompletion:
    def test_unknown_shell_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        _shell_home(tmpdir, replace, 'fish')
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_no_shell_is_silent(self, tmpdir: TempDir) -> None:
        # conftest clears $SHELL — nothing to verify
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_zsh_installed_script_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        home = _shell_home(tmpdir, replace, 'zsh')
        (home / '.zfunc').mkdir()
        (home / '.zfunc' / '_ch').write_text('#compdef ch')
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_zsh_eval_line_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        home = _shell_home(tmpdir, replace, 'zsh')
        (home / '.zshrc').write_text('eval "$(env _CH_COMPLETE=source_zsh ch)"\n')
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_zsh_missing_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        home = _shell_home(tmpdir, replace, 'zsh')
        (home / '.zshrc').write_text('# no completion here\n')
        compare(
            _run(ShellCompletionCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'shell-completion',
                    'tab completion for ch is not installed for zsh — '
                    'run `ch --install-completion`, or add to ~/.zshrc:\n'
                    '    eval "$(env _CH_COMPLETE=source_zsh ch)"',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_bash_installed_script_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        home = _shell_home(tmpdir, replace, 'bash')
        (home / '.bash_completions').mkdir()
        (home / '.bash_completions' / 'ch.sh').write_text('complete')
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_bash_eval_line_in_profile_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        home = _shell_home(tmpdir, replace, 'bash')
        (home / '.bash_profile').write_text('eval "$(env _CH_COMPLETE=source_bash ch)"\n')
        compare(_run(ShellCompletionCheck(), _ws(tmpdir)), expected=[])

    def test_bash_missing_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        _shell_home(tmpdir, replace, 'bash')
        compare(
            _run(ShellCompletionCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'shell-completion',
                    'tab completion for ch is not installed for bash — '
                    'run `ch --install-completion`, or add to ~/.bashrc:\n'
                    '    eval "$(env _CH_COMPLETE=source_bash ch)"',
                    resolved=False,
                    fixable=False,
                )
            ],
        )


_FBLOG_MISSING = "fblog (ch logtail's renderer) is not installed"


def _no_fblog(replace: Replacer, brew: str | None) -> None:
    replace.in_module(doctor_checks.fblog_installed, lambda: False)
    replace.in_module(shutil.which, lambda name: brew)


class TestFblog:
    def test_fblog_installed_reads_the_path(self, replace: Replacer) -> None:
        found: dict[str, str | None] = {'fblog': '/opt/homebrew/bin/fblog'}
        replace.in_module(shutil.which, lambda name: found[name])
        assert doctor_checks.fblog_installed()
        found['fblog'] = None
        assert not doctor_checks.fblog_installed()

    def test_installed_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        replace.in_module(doctor_checks.fblog_installed, lambda: True)
        compare(_run(FblogCheck(), _ws(tmpdir)), expected=[])

    def test_missing_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        _no_fblog(replace, brew='/opt/homebrew/bin/brew')
        compare(
            _run(FblogCheck(), _ws(tmpdir)),
            expected=[Finding('fblog', _FBLOG_MISSING, resolved=False, fixable=True)],
        )

    def test_missing_without_brew(self, tmpdir: TempDir, replace: Replacer) -> None:
        _no_fblog(replace, brew=None)
        compare(
            _run(FblogCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'fblog',
                    f'{_FBLOG_MISSING} and brew is not available to install it — '
                    'see https://github.com/brocode/fblog',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_fix_installs(self, tmpdir: TempDir, replace: Replacer) -> None:
        _no_fblog(replace, brew='/opt/homebrew/bin/brew')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_command(shell_join(['brew', 'install', 'fblog']))
        compare(
            _run(FblogCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'fblog', 'fblog installed (brew install fblog)', resolved=True, fixable=True
                )
            ],
        )

    def test_fix_brew_failure_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        _no_fblog(replace, brew='/opt/homebrew/bin/brew')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_command(
            shell_join(['brew', 'install', 'fblog']),
            stderr=b'Error: no bottle\n',
            returncode=1,
        )
        compare(
            _run(FblogCheck(), _ws(tmpdir), fix=True),
            expected=[
                Finding(
                    'fblog',
                    f'{_FBLOG_MISSING}; `brew install fblog` failed:\nError: no bottle',
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_excluded_is_not_fixed(self, tmpdir: TempDir, replace: Replacer) -> None:
        _no_fblog(replace, brew='/opt/homebrew/bin/brew')
        # nothing registered: a real attempt to install would raise, not silently succeed
        replace.in_module(subprocess.Popen, MockPopen())
        compare(
            _run(FblogCheck(), _ws(tmpdir), fix=True, exclude=Exclusions(('fblog',))),
            expected=[Finding('fblog', _FBLOG_MISSING, resolved=False, fixable=True)],
        )


def _git_ws(tmpdir: TempDir) -> Repo:
    """A healthy workspace that is also its own committed git repo (``.path`` is the root)."""
    repo = Repo.make(tmpdir / 'lycia')
    (repo.path / 'processes').mkdir()
    shutil.copy(TEMPLATE / '.gitignore', repo.path / '.gitignore')
    repo('add', '-A')
    repo('commit', '-m', 'seed')
    return repo


class TestWorkspaceClean:
    def test_not_a_git_repo_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(WorkspaceCommitCheck(), _ws(tmpdir)), expected=[])

    def test_clean_repo_is_silent(self, tmpdir: TempDir) -> None:
        compare(_run(WorkspaceCommitCheck(), _git_ws(tmpdir).path), expected=[])

    def test_dirty_reported_without_fix(self, tmpdir: TempDir) -> None:
        ws = _git_ws(tmpdir).path
        (ws / 'knowledge.md').write_text('a jotting')
        compare(
            _run(WorkspaceCommitCheck(), ws),
            expected=[
                Finding(
                    'workspace-clean',
                    f'{ws} has uncommitted changes',
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert is_dirty(ws)  # reported only, nothing committed

    def test_fix_stages_commits_and_logs(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo = _git_ws(tmpdir)
        ws = repo.path
        (ws / 'knowledge.md').write_text('a jotting')  # untracked content makes the ws dirty
        replace.in_module(doctor_checks.commit_message, lambda ws, diff: 'Add a knowledge note')
        head = repo('rev-parse', '--abbrev-ref', 'HEAD').strip()
        before = repo.rev_parse(head, short=False)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(
                _run(WorkspaceCommitCheck(), ws, fix=True),
                expected=[
                    Finding(
                        'workspace-clean',
                        f'{ws} committed: Add a knowledge note',
                        resolved=True,
                        fixable=True,
                    )
                ],
            )
        assert not is_dirty(ws)
        compare(repo('log', '-1', '--format=%s').strip(), expected='Add a knowledge note')
        log.check(
            (
                'workspace-clean: refs',
                {
                    'git': {
                        'before': {head: before},
                        'after': {head: repo.rev_parse(head, short=False)},
                    }
                },
            )
        )

    def test_fix_falls_back_when_no_model_answers(self, tmpdir: TempDir, replace: Replacer) -> None:
        repo = _git_ws(tmpdir)
        (repo.path / 'knowledge.md').write_text('a jotting')
        capture_runs(replace, RunError('no claude'))
        compare(
            _run(WorkspaceCommitCheck(), repo.path, fix=True),
            expected=[
                Finding(
                    'workspace-clean',
                    f'{repo.path} committed: Snapshot workspace changes',
                    resolved=True,
                    fixable=True,
                )
            ],
        )


class TestCommitMessage:
    def test_asks_the_small_model_with_no_tools(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        runs = capture_runs(replace, 'Tidy the notes\n')
        compare(commit_message(ws, 'a staged diff'), expected='Tidy the notes')
        compare(
            runs,
            expected=[
                HeadlessRun(
                    'claude',
                    ws,
                    'workspace-clean',
                    doctor_checks._COMMIT_PROMPT,
                    'a staged diff',
                    'haiku',
                    Tools.NONE,
                    True,
                    60.0,
                )
            ],
        )

    def test_follows_the_workspace_harness(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(ws / 'config.yaml', {'kind': 'workspace', 'agent': {'harness': 'other'}})
        register_other_harness(replace)
        runs = capture_runs(replace, 'Tidy the notes')
        commit_message(ws, 'a staged diff')
        compare(
            runs,
            expected=[
                HeadlessRun(
                    'other',
                    ws,
                    'workspace-clean',
                    doctor_checks._COMMIT_PROMPT,
                    'a staged diff',
                    'tiny',
                    Tools.NONE,
                    True,
                    60.0,
                )
            ],
        )

    def test_unknown_harness_falls_back(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(ws / 'config.yaml', {'kind': 'workspace', 'agent': {'harness': 'ghost'}})
        runs = capture_runs(replace, 'Tidy the notes')
        compare(commit_message(ws, 'a staged diff'), expected='Snapshot workspace changes')
        compare(runs, expected=[])

    def test_empty_reply_falls_back(self, tmpdir: TempDir, replace: Replacer) -> None:
        capture_runs(replace, '  \n')
        compare(commit_message(_ws(tmpdir), 'a staged diff'), expected='Snapshot workspace changes')

    def test_failed_run_falls_back(self, tmpdir: TempDir, replace: Replacer) -> None:
        capture_runs(replace, RunError('claude exited 1'))
        compare(commit_message(_ws(tmpdir), 'a staged diff'), expected='Snapshot workspace changes')


class TestClaudeHooks:
    def test_settings_path_is_under_the_claude_home(self) -> None:
        assert hook_install.settings_path() == Path.home() / '.claude' / 'settings.json'

    def test_current_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / 'settings.json'
        hook_install.write(settings, hook_install.merge({}))  # already installed
        replace.in_module(hook_install.settings_path, lambda: settings)
        compare(_run(ClaudeHooksCheck(), _ws(tmpdir)), expected=[])

    def test_missing_hooks_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'  # absent
        replace.in_module(hook_install.settings_path, lambda: settings)
        compare(
            _run(ClaudeHooksCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'claude-hooks',
                    f'{settings} missing chimera hooks: SessionStart, SessionEnd, UserPromptSubmit',
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_fix_installs_them(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        replace.in_module(hook_install.settings_path, lambda: settings)
        [finding] = _run(ClaudeHooksCheck(), _ws(tmpdir), fix=True)
        assert finding.resolved
        assert hook_install.missing_hooks(hook_install.read(settings)) == []

    def test_fix_preserves_a_users_own_hooks_and_settings(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        hook_install.write(
            settings,
            {
                'model': 'opus',
                'hooks': {
                    'SessionStart': [{'hooks': [{'type': 'command', 'command': 'echo mine'}]}]
                },
            },
        )
        replace.in_module(hook_install.settings_path, lambda: settings)
        _run(ClaudeHooksCheck(), _ws(tmpdir), fix=True)
        data = hook_install.read(settings)
        assert data['model'] == 'opus'  # unrelated settings preserved
        starts = [h['command'] for entry in data['hooks']['SessionStart'] for h in entry['hooks']]
        assert starts == ['echo mine', 'ch hook session-start']  # user's survives, ours appended

    def test_fix_is_idempotent(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        replace.in_module(hook_install.settings_path, lambda: settings)
        ws = _ws(tmpdir)
        _run(ClaudeHooksCheck(), ws, fix=True)
        compare(_run(ClaudeHooksCheck(), ws, fix=True), expected=[])  # nothing left to do

    def _superseded(self, tmpdir: TempDir, replace: Replacer) -> Path:
        """Settings from before `ch hook deliver`: the drain-based injection installed."""
        settings = tmpdir.path / '.claude' / 'settings.json'
        installed = hook_install.merge({})
        installed['hooks']['UserPromptSubmit'] = [
            {'hooks': [{'type': 'command', 'command': 'ch msg drain --inject'}]}
        ]
        hook_install.write(settings, installed)
        replace.in_module(hook_install.settings_path, lambda: settings)
        return settings

    def test_sweep_leaves_an_entry_without_commands_alone(self) -> None:
        # not command-shaped, so it can't be a stale chimera hook — kept verbatim
        settings = hook_install.merge({'hooks': {'Stop': [{'matcher': 'foo'}]}})
        compare(settings['hooks']['Stop'], expected=[{'matcher': 'foo'}])

    def test_superseded_hook_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = self._superseded(tmpdir, replace)
        compare(
            _run(ClaudeHooksCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'claude-hooks',
                    f'{settings} missing chimera hooks: UserPromptSubmit; '
                    'superseded chimera hooks: ch msg drain --inject',
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_fix_sweeps_the_superseded_hook(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = self._superseded(tmpdir, replace)
        [finding] = _run(ClaudeHooksCheck(), _ws(tmpdir), fix=True)
        assert finding.resolved
        data = hook_install.read(settings)
        prompts = [
            h['command'] for entry in data['hooks']['UserPromptSubmit'] for h in entry['hooks']
        ]
        compare(prompts, expected=['ch hook deliver'])  # replaced, not doubled

    def test_fix_sweep_preserves_a_users_hook_sharing_the_event(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        hook_install.write(
            settings,
            {
                'hooks': {
                    'UserPromptSubmit': [
                        {
                            'hooks': [
                                {'type': 'command', 'command': 'echo mine'},
                                {'type': 'command', 'command': 'ch msg drain --inject'},
                            ]
                        }
                    ]
                }
            },
        )
        replace.in_module(hook_install.settings_path, lambda: settings)
        _run(ClaudeHooksCheck(), _ws(tmpdir), fix=True)
        data = hook_install.read(settings)
        prompts = [
            h['command'] for entry in data['hooks']['UserPromptSubmit'] for h in entry['hooks']
        ]
        compare(prompts, expected=['echo mine', 'ch hook deliver'])


class TestBgIsolation:
    def test_current_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / 'settings.json'
        hook_install.write(settings, {'worktree': {'bgIsolation': 'none'}})
        replace.in_module(hook_install.settings_path, lambda: settings)
        compare(_run(BgIsolationCheck(), _ws(tmpdir)), expected=[])

    def test_missing_reported(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'  # absent
        replace.in_module(hook_install.settings_path, lambda: settings)
        compare(
            _run(BgIsolationCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'bg-isolation',
                    f'{settings} missing worktree.bgIsolation: "none"',
                    resolved=False,
                    fixable=True,
                )
            ],
        )

    def test_worktree_set_to_the_claude_default_is_still_reported(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # "worktree" is Claude's own default value, not chimera's — still a finding
        settings = tmpdir.path / '.claude' / 'settings.json'
        hook_install.write(settings, {'worktree': {'bgIsolation': 'worktree'}})
        replace.in_module(hook_install.settings_path, lambda: settings)
        [finding] = _run(BgIsolationCheck(), _ws(tmpdir))
        assert not finding.resolved

    def test_fix_sets_it(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        replace.in_module(hook_install.settings_path, lambda: settings)
        [finding] = _run(BgIsolationCheck(), _ws(tmpdir), fix=True)
        assert finding.resolved
        compare(hook_install.read(settings), expected={'worktree': {'bgIsolation': 'none'}})

    def test_fix_preserves_a_users_own_settings(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        hook_install.write(settings, {'model': 'opus', 'worktree': {'baseRef': 'head'}})
        replace.in_module(hook_install.settings_path, lambda: settings)
        _run(BgIsolationCheck(), _ws(tmpdir), fix=True)
        compare(
            hook_install.read(settings),
            expected={'model': 'opus', 'worktree': {'baseRef': 'head', 'bgIsolation': 'none'}},
        )

    def test_fix_is_idempotent(self, tmpdir: TempDir, replace: Replacer) -> None:
        settings = tmpdir.path / '.claude' / 'settings.json'
        replace.in_module(hook_install.settings_path, lambda: settings)
        ws = _ws(tmpdir)
        _run(BgIsolationCheck(), ws, fix=True)
        compare(_run(BgIsolationCheck(), ws, fix=True), expected=[])  # nothing left to do


def _offering(replace: Replacer, *offered: str) -> list[Path]:
    """
    Make the harness answer :meth:`~chimera.agents.Agent.skills` with ``offered``; the
    cwds it was asked in come back.
    """
    asked: list[Path] = []

    def skills(self: Claude, cwd: Path) -> frozenset[str]:
        asked.append(cwd)
        return frozenset(offered)

    replace.on_class(Claude.skills, skills)
    return asked


class TestReviewSkill:
    def test_an_offered_skill_is_silent(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        asked = _offering(replace, 'clear', 'code-review')
        compare(_run(ReviewSkillCheck(), ws), expected=[])
        compare(asked, expected=[ws])

    def test_a_skill_gone_from_the_harness_is_reported(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        _offering(replace, 'clear', 'review')
        compare(
            _run(ReviewSkillCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'review-skill',
                    'claude no longer offers code-review, the skill ch review runs by default '
                    '— set Claude.review_skill to its current review skill',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_follows_the_workspace_harness(self, tmpdir: TempDir, replace: Replacer) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(ws / 'config.yaml', {'kind': 'workspace', 'agent': {'harness': 'other'}})
        register_other_harness(replace)
        _offering(replace, 'code-review')
        compare(
            _run(ReviewSkillCheck(), ws),
            expected=[
                Finding(
                    'review-skill',
                    'other no longer offers audit, the skill ch review runs by default '
                    '— set OtherHarness.review_skill to its current review skill',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_a_harness_that_cannot_answer_is_reported(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        def skills(self: Claude, cwd: Path) -> frozenset[str]:
            raise RunError('claude exited 1')

        replace.on_class(Claude.skills, skills)
        compare(
            _run(ReviewSkillCheck(), _ws(tmpdir)),
            expected=[
                Finding(
                    'review-skill',
                    'could not ask claude which skills it offers: claude exited 1',
                    resolved=False,
                    fixable=False,
                )
            ],
        )

    def test_an_absent_harness_is_skipped(self, tmpdir: TempDir, replace: Replacer) -> None:
        replace.in_environ('PATH', '')
        asked = _offering(replace)
        with LogCapture(LoguruSource(('message', 'extra'), level='INFO')) as log:
            compare(_run(ReviewSkillCheck(), _ws(tmpdir)), expected=[])
        compare(asked, expected=[])
        log.check(('doctor: review skill not checked', {'harness': 'claude'}))

    def test_a_workspace_config_naming_no_known_harness_is_left_to_its_check(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        tmpdir.dump(ws / 'config.yaml', {'kind': 'workspace', 'agent': {'harness': 'ghost'}})
        asked = _offering(replace)
        compare(_run(ReviewSkillCheck(), ws), expected=[])
        compare(asked, expected=[])


STOPPED_ID = '3cbdf6b8-16f6-4dcc-87fe-a808a9c3b8c6'


@pytest.fixture
def spawned() -> Iterator[Orphans]:
    with orphans() as spawned:
        yield spawned


def _left_behind(pid: int, cwd: Path) -> str:
    process = psutil.Process(pid)
    straggler = Straggler(
        pid, process.create_time(), STOPPED_ID, cwd.resolve(), ' '.join(process.cmdline())
    )
    return f'{straggler} is still running in {straggler.cwd}, left by session 3cbdf6b8'


class TestOrphanedProcesses:
    def _worktree(self, tmpdir: TempDir, ws: Path) -> Path:
        tmpdir.dump(ws / 'proj' / 'config.yaml', {'kind': 'project', 'repo': str(ws / 'repo')})
        return tmpdir.makedir(ws / 'proj' / 'worktrees' / 'g@agent')

    def test_nothing_claimed_is_silent(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        spawned.spawn(['/bin/sh', '-c', 'sleep 60; true'], self._worktree(tmpdir, ws))
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        compare(_run(OrphanedProcessCheck(), ws, fix=True), expected=[])

    def test_reports_what_a_dead_session_left_running(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        worktree = self._worktree(tmpdir, ws)
        pid = spawned.sleeper(worktree, session=STOPPED_ID)
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        compare(
            _run(OrphanedProcessCheck(), ws),
            expected=[
                Finding(
                    'orphaned-processes',
                    _left_behind(pid, worktree),
                    resolved=False,
                    fixable=True,
                )
            ],
        )
        assert running(pid)

    def test_fix_reaps_it_even_once_its_worktree_is_gone(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        worktree = self._worktree(tmpdir, ws)
        pid = spawned.sleeper(worktree, session=STOPPED_ID)
        message = _left_behind(pid, worktree)
        shutil.rmtree(worktree)
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        compare(
            _run(OrphanedProcessCheck(), ws, fix=True),
            expected=[Finding('orphaned-processes', message, resolved=True, fixable=True)],
        )
        assert not running(pid)

    def test_an_excluded_one_is_left_running(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        pid = spawned.sleeper(self._worktree(tmpdir, ws), session=STOPPED_ID)
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        [finding] = _run(OrphanedProcessCheck(), ws, fix=True, exclude=Exclusions((f'pid {pid}',)))
        assert not finding.resolved
        assert running(pid)

    def test_one_that_will_not_die_stays_unresolved(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        pid = spawned.sleeper(self._worktree(tmpdir, ws), session=STOPPED_ID)
        replace.on_class(Claude.live, lambda self, cwd=None: [])

        def stubborn(stragglers: Any) -> None:
            raise UserError('still running')

        replace.in_module(doctor_checks.reap, stubborn, module=doctor_checks)
        with full_capture() as log:
            [finding] = _run(OrphanedProcessCheck(), ws, fix=True)
        assert not finding.resolved
        log.check(
            {
                'level': 'ERROR',
                'message': 'doctor: straggler not reaped',
                'pid': pid,
                'error': 'still running',
            }
        )

    def test_a_live_sessions_work_is_left_alone(
        self, tmpdir: TempDir, spawned: Orphans, replace: Replacer
    ) -> None:
        ws = _ws(tmpdir)
        worktree = self._worktree(tmpdir, ws)
        spawned.sleeper(worktree, session=STOPPED_ID)
        session = AgentSession(STOPPED_ID, 'proj@g@agent', 'busy', worktree, None, pid=4242)
        replace.on_class(Claude.live, lambda self, cwd=None: [session])
        compare(_run(OrphanedProcessCheck(), ws, fix=True), expected=[])
