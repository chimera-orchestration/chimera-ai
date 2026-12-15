import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import asdict, replace as replace_field
from pathlib import Path

import psutil
import pytest
from testfixtures import Replacer, ShouldRaise, TempDir, compare

from chimera.agents import AgentSession
from chimera.agents.claude import Claude
from chimera.config import UserError
from chimera.dry import Dry
from chimera.processes import process_create_time
from chimera.reaper import ENDED, Straggler, left_behind, owned, reap
from tests.cli import full_capture
from tests.spawn import SNAPSHOT, Orphans, orphans, running, task_file, until

ID = '3cbdf6b8-16f6-4dcc-87fe-a808a9c3b8c6'
OTHER = '03228fbf-c344-4338-96f2-86422867f417'
SLEEP = f'{sys.executable} -c import time; time.sleep(60)'


@pytest.fixture
def spawned() -> Iterator[Orphans]:
    with orphans() as spawned:
        yield spawned


@pytest.fixture
def root(tmpdir: TempDir) -> Path:
    return tmpdir.makedir('worktrees/g@agent')


def _straggler(pid: int, cwd: Path, command: str = SLEEP, owner: str = ID) -> Straggler:
    create_time = process_create_time(pid)
    assert create_time is not None
    return Straggler(pid, create_time, owner, cwd.resolve(), command)


def _ignores_sigterm(spawned: Orphans, cwd: Path) -> int:
    ready = cwd / 'ready'
    pid = spawned.spawn(
        [
            sys.executable,
            '-c',
            'import pathlib, signal, sys, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'pathlib.Path(sys.argv[1]).touch()\n'
            'time.sleep(60)',
            str(ready),
        ],
        cwd,
        env={**os.environ, 'CLAUDE_CODE_SESSION_ID': ID},
    )
    assert until(ready.exists), 'never ready'  # the handler is installed before the file appears
    return pid


class TestOwned:
    def test_finds_an_orphan_by_the_session_that_started_it(
        self, root: Path, spawned: Orphans
    ) -> None:
        pid = spawned.sleeper(root, session=ID)
        assert psutil.Process(pid).ppid() != os.getpid()  # reparented, as a stopped one's are
        compare(owned(lambda owner: owner == ID), expected=[_straggler(pid, root)])

    def test_leaves_other_sessions_alone(self, root: Path, spawned: Orphans) -> None:
        spawned.sleeper(root, session=OTHER)
        compare(owned(lambda owner: owner == ID), expected=[])

    def test_bounds_the_search_by_cwd(self, tmpdir: TempDir, root: Path, spawned: Orphans) -> None:
        pid = spawned.sleeper(root, session=ID)
        spawned.sleeper(tmpdir.makedir('elsewhere'), session=ID)
        compare(owned(lambda owner: True, within=[root]), expected=[_straggler(pid, root)])

    def test_takes_the_whole_command_session_under_a_wrapper(
        self, tmpdir: TempDir, root: Path, spawned: Orphans
    ) -> None:
        # the sleep redirects away from the task file: nothing marks it but its session
        wrapper = spawned.wrapped(
            root, tmpdir.path, 'sleep 60 >/dev/null 2>&1', stdout=task_file(tmpdir.path, ID)
        )
        (sleep,) = psutil.Process(wrapper).children()
        compare(
            sorted(owned(lambda owner: owner == ID), key=lambda s: s.pid),
            expected=sorted(
                [
                    _straggler(wrapper, root, ' '.join(psutil.Process(wrapper).cmdline())),
                    _straggler(sleep.pid, root, 'sleep 60'),
                ],
                key=lambda s: s.pid,
            ),
        )

    def test_keeps_to_the_marked_process_in_a_session_no_wrapper_leads(
        self, tmpdir: TempDir, root: Path, spawned: Orphans
    ) -> None:
        # a session claude didn't make may be a terminal's: only the marked process goes
        shell = spawned.spawn(
            ['/bin/sh', '-c', 'sleep 60 >/dev/null 2>&1; true'],
            root,
            stdout=task_file(tmpdir.path, ID),
        )
        compare(
            owned(lambda owner: owner == ID),
            expected=[_straggler(shell, root, '/bin/sh -c sleep 60 >/dev/null 2>&1; true')],
        )

    def test_a_wrapper_holding_two_sessions_work_is_left_to_its_markers(
        self, tmpdir: TempDir, root: Path, spawned: Orphans
    ) -> None:
        python = f'{sys.executable} -c "import time; time.sleep(60)"'
        wrapper = spawned.wrapped(
            root,
            tmpdir.path,
            f'CLAUDE_CODE_SESSION_ID={ID} {python} & CLAUDE_CODE_SESSION_ID={OTHER} {python} & '
            'sleep 60 >/dev/null 2>&1; wait',
            stdout=tmpdir / 'out',
            children=3,
        )
        children = psutil.Process(wrapper).children()
        mine = [c.pid for c in children if c.environ().get('CLAUDE_CODE_SESSION_ID') == ID]
        compare([s.pid for s in owned(lambda owner: owner == ID)], expected=mine)

    def test_an_orphaned_wrapper_belongs_to_a_session_that_has_ended(
        self, tmpdir: TempDir, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        # once claude has cleaned up its task files nothing names the session, but a wrapper
        # only loses its parent when the claude that ran it is gone. Orphans go to pid 1 on
        # macOS; a Linux subreaper would take them instead, so the test decides it
        wrapper = spawned.wrapped(root, tmpdir.path, 'sleep 60', stdout=tmpdir / 'out')
        (sleep,) = psutil.Process(wrapper).children()
        real = psutil.Process.ppid
        replace.on_class(psutil.Process.ppid, lambda self: 1 if self.pid == wrapper else real(self))
        compare(
            sorted(owned(lambda owner: owner == ENDED), key=lambda s: s.pid),
            expected=sorted(
                [
                    _straggler(wrapper, root, ' '.join(psutil.Process(wrapper).cmdline()), ENDED),
                    _straggler(sleep.pid, root, 'sleep 60', ENDED),
                ],
                key=lambda s: s.pid,
            ),
        )

    def test_a_wrapper_its_claude_still_runs_is_nobodys_to_reap(
        self, tmpdir: TempDir, root: Path
    ) -> None:
        snapshot = tmpdir / SNAPSHOT
        snapshot.parent.mkdir(parents=True)
        snapshot.touch()
        script = f". {snapshot} 2>/dev/null || true && eval 'sleep 60' && pwd -P"
        with subprocess.Popen(  # our child: its parent is alive, as a live session's is
            ['/bin/sh', '-c', script], cwd=root, stdout=subprocess.DEVNULL, start_new_session=True
        ) as wrapper:
            try:
                compare(owned(lambda owner: True), expected=[])
            finally:
                os.killpg(wrapper.pid, signal.SIGKILL)  # its own group: the sleep goes too

    def test_never_its_caller(self, root: Path, spawned: Orphans, replace: Replacer) -> None:
        # pytest stands in tmpdir too: claimed by everyone, it must still be spared
        replace.on_class(Claude.owner, lambda self, process: ID)
        pid = spawned.sleeper(root)
        compare([s.pid for s in owned(lambda owner: True)], expected=[pid])

    def test_never_a_spared_pid(self, root: Path, spawned: Orphans) -> None:
        pid = spawned.sleeper(root, session=ID)
        compare(owned(lambda owner: True, spare=[pid, None]), expected=[])

    def test_never_the_callers_own_session(
        self, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        replace.on_class(Claude.session_id_from_env, lambda self: ID)
        spawned.sleeper(root, session=ID)
        compare(owned(lambda owner: True), expected=[])

    def test_skips_a_process_gone_since_the_scan(self, replace: Replacer) -> None:
        with subprocess.Popen(['true']) as child:
            gone = psutil.Process(child.pid)
        replace.in_module(psutil.process_iter, lambda *args, **kw: iter([gone]))
        compare(owned(lambda owner: True), expected=[])


class TestLeftBehind:
    def test_finds_what_a_dead_session_left_running(
        self, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        pid = spawned.sleeper(root, session=ID)
        compare(left_behind(root), expected=[_straggler(pid, root)])

    def test_spares_a_live_sessions_work(
        self, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        session = AgentSession(ID, 'p@@manager', 'busy', root, None, pid=4242)
        replace.on_class(Claude.live, lambda self, cwd=None: [session])
        spawned.sleeper(root, session=ID)
        compare(left_behind(root), expected=[])

    def test_spares_a_humans_shell(self, root: Path, spawned: Orphans, replace: Replacer) -> None:
        replace.on_class(Claude.live, lambda self, cwd=None: [])
        spawned.spawn(['/bin/sh', '-c', 'sleep 60; true'], root)
        compare(left_behind(root), expected=[])

    def test_trusts_nothing_while_a_harness_cannot_be_asked(
        self, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        # an empty registry from a missing claude is not every session having died
        spawned.sleeper(root, session=ID)
        replace.in_environ('PATH', '')
        with full_capture() as log:
            compare(left_behind(root), expected=[])
        log.check(
            {
                'level': 'WARNING',
                'message': 'agent: harness unavailable, leaving stragglers alone',
                'harnesses': ['claude'],
            }
        )


class TestReap:
    def test_terminates_each_and_waits_for_it(self, root: Path, spawned: Orphans) -> None:
        first, second = spawned.sleeper(root, session=ID), spawned.sleeper(root, session=ID)
        found = [_straggler(first, root), _straggler(second, root)]
        with full_capture() as log:
            reap(found, timeout=5)
        assert not running(first)
        assert not running(second)
        log.check(
            {
                'level': 'INFO',
                'message': 'agent: reap',
                'dry': False,
                'stragglers': [{**asdict(s), 'cwd': str(s.cwd)} for s in found],
            }
        )

    def test_dry_signals_nothing(self, root: Path, spawned: Orphans) -> None:
        pid = spawned.sleeper(root, session=ID)
        with full_capture() as log:
            reap([_straggler(pid, root)], Dry(True))
        assert running(pid)
        compare([record['dry'] for record in log.actual()], expected=[True])

    def test_nothing_found_is_nothing_logged(self) -> None:
        with full_capture() as log:
            reap([])
        log.check()

    def test_refuses_once_one_will_not_die(self, root: Path, spawned: Orphans) -> None:
        pid = _ignores_sigterm(spawned, root)
        straggler = _straggler(pid, root, 'python')
        with ShouldRaise(
            UserError(
                f'still running 0.2s after SIGTERM: {straggler} — kill it by hand, then re-run'
            )
        ):
            reap([straggler], timeout=0.2)

    def test_leaves_a_pid_reused_since_the_scan_alone(self, root: Path, spawned: Orphans) -> None:
        pid = spawned.sleeper(root, session=ID)
        with full_capture() as log:
            reap([replace_field(_straggler(pid, root), create_time=1.0)], timeout=5)
        assert running(pid)
        compare(
            [record['message'] for record in log.actual()],
            expected=['agent: reap', 'agent: straggler pid reused, left alone'],
        )

    def test_one_gone_since_the_scan_is_already_reaped(self, root: Path) -> None:
        with subprocess.Popen(['true']) as child:
            gone = Straggler(child.pid, 1.0, ID, root, 'true')
        reap([gone], timeout=5)

    def test_refuses_a_process_that_is_not_ours_to_signal(
        self, root: Path, spawned: Orphans, replace: Replacer
    ) -> None:
        straggler = _straggler(spawned.sleeper(root, session=ID), root)

        real = os.kill

        def deny(pid: int, sig: int) -> None:
            if sig != signal.SIGTERM:
                return real(pid, sig)  # the teardown's SIGKILL still lands
            raise PermissionError(1, 'Operation not permitted')

        replace(target=os.kill, container=os, name='kill', replacement=deny)
        with ShouldRaise(
            UserError(f'{straggler} is not ours to signal — stop it by hand, then re-run')
        ):
            reap([straggler])


def test_a_straggler_reads_as_its_pid_and_an_elided_command(root: Path) -> None:
    compare(str(Straggler(1, 1.0, ID, root, 'sleep 60')), expected='pid 1 (sleep 60)')
    compare(Straggler(1, 1.0, ID, root, 'sleep 60').by, expected='session 3cbdf6b8')
    compare(Straggler(1, 1.0, ENDED, root, 'sleep 60').by, expected='a session that has ended')
    compare(str(Straggler(1, 1.0, ID, root, 'x' * 70)), expected=f'pid 1 ({"x" * 47}…)')
