import json
import os
import signal
import subprocess
import sys
import time
from threading import Event, Timer
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from uuid import UUID

import psutil
import pytest
from testfixtures import LogCapture, Replacer, ShouldRaise, TempDir, compare
from testfixtures.popen import MockPopen, PopenBehaviour, Raises

from chimera import agents
from chimera.agents import Agent, AgentSession, RunError, Tools
from chimera.agents.claude import (
    ALLOW_BYPASS,
    ENV_FILE_VAR,
    READONLY_TOOLS,
    SKILLS_REQUEST,
    Claude,
    _Cancelled,
    _output,
    _stop,
    _print_args,
    _session_args,
    _warn_missing_binary,
    session_summary,
)
from chimera.config import UserError
from chimera.processes import process_create_time
from tests.spawn import Orphans, orphans, task_file, until


def _registry(replace: Replacer, payload: str) -> MockPopen:
    """Stub the ``claude agents --json`` subprocess with a fixed payload."""
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default(stdout=payload.encode())
    return Popen


def test_reported_queries_claude_by_cwd(tmpdir: TempDir, replace: Replacer) -> None:
    worktree = tmpdir.makedir('wt')
    Popen = _registry(replace, '[{"sessionId": "x", "status": "idle", "pid": 4242}]')
    compare(
        Claude().reported(worktree),
        expected=[
            AgentSession(id='x', name='x', status='idle', cwd=Path('.'), summary=None, pid=4242)
        ],
    )
    compare(
        Popen.all_calls[0].args[0],
        expected=['claude', 'agents', '--json', '--cwd', str(worktree)],
    )


def test_reported_unscoped_queries_everywhere(replace: Replacer) -> None:
    Popen = _registry(replace, '[{"sessionId": "x", "status": "idle", "pid": 4242}]')
    compare(
        Claude().reported(),
        expected=[
            AgentSession(id='x', name='x', status='idle', cwd=Path('.'), summary=None, pid=4242)
        ],
    )
    # no --cwd → every project
    compare(Popen.all_calls[0].args[0], expected=['claude', 'agents', '--json'])


def test_reported_parses_the_full_registry_record(replace: Replacer) -> None:
    full = 'abc12345-9f80-4c8e-b3d7-1234567890ab'
    _registry(
        replace,
        '[{"id": "abc12345", "sessionId": "%s", "status": "busy", "pid": 4242,'
        ' "kind": "interactive", "startedAt": 1781247747055,'
        ' "name": "proj@g@agent", "cwd": "/work/proj"}]' % full,
    )
    compare(
        Claude().reported(),
        expected=[
            AgentSession(
                # the full sessionId (the transcript UUID) beats claude's short handle
                id=full,
                name='proj@g@agent',
                status='busy',
                cwd=Path('/work/proj'),
                summary=None,
                pid=4242,
                kind='interactive',
                started=datetime.fromtimestamp(1781247747055 / 1000),
            )
        ],
    )


def test_reported_tolerates_missing_fields(replace: Replacer) -> None:
    # a session without status/cwd (e.g. a foreground session) must not crash the listing;
    # status falls back to state, then '?'
    _registry(replace, '[{"sessionId": "lonely", "state": "working", "pid": 4242}]')
    compare(
        Claude().reported(),
        expected=[
            AgentSession(
                id='lonely', name='lonely', status='working', cwd=Path('.'), summary=None, pid=4242
            )
        ],
    )


def test_reported_marks_the_degraded_pidless_remnant_stale(replace: Replacer) -> None:
    # the degraded shape claude's registry reports briefly after a killed pid is pruned:
    # marked at the source (claude-registry knowledge), never silently dropped
    _registry(replace, '[{"kind": "background", "startedAt": 1781247747055, "name": "x"}]')
    compare(
        Claude().reported(),
        expected=[
            AgentSession(
                id='?',
                name='x',
                status='?',
                cwd=Path('.'),
                summary=None,
                kind='background',
                started=datetime.fromtimestamp(1781247747055 / 1000),
                stale='no pid in the registry entry (degraded remnant)',
            )
        ],
    )
    compare(Claude().live(), expected=[])  # …and live() is what filters it


def _raising(error: Exception):
    """A MockPopen ``behaviour`` callable that raises ``error`` at construction time —
    the same point a real ``Popen`` would raise (e.g. binary not found)."""

    def behaviour(command: str, stdin: object) -> NoReturn:
        raise error

    return behaviour


@pytest.fixture()
def missing_binary(replace: Replacer) -> Iterator[None]:
    """A machine with no claude at all: the registry subprocess can't even spawn."""
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default(
        behaviour=_raising(FileNotFoundError(2, 'No such file or directory', 'claude'))
    )
    _warn_missing_binary.cache_clear()  # the once-per-process guard, reset either side
    yield
    _warn_missing_binary.cache_clear()


def test_reported_without_the_binary_is_no_sessions(
    missing_binary: None, full_logs: LogCapture
) -> None:
    compare(Claude().reported(), expected=[])
    full_logs.check(
        {'level': 'WARNING', 'message': 'agent: claude binary not found, reporting no sessions'}
    )


def test_missing_binary_warns_once_per_process(
    tmpdir: TempDir, missing_binary: None, full_logs: LogCapture
) -> None:
    harness = Claude()
    compare(harness.reported(), expected=[])
    compare(harness.reported(tmpdir.makedir('wt')), expected=[])  # a sweep asks per worktree…
    [entry] = full_logs.actual()  # …but the log gets one line, not one per call
    compare(entry['message'], expected='agent: claude binary not found, reporting no sessions')


def test_liveness_tiers_compose_over_the_missing_binary(missing_binary: None) -> None:
    compare(Claude().checked(), expected=[])
    compare(Claude().live(), expected=[])


def test_reported_with_a_failing_binary_still_raises(replace: Replacer) -> None:
    # present-but-broken is not "not installed": that needs attention, never an empty answer
    error = subprocess.CalledProcessError(1, ['claude', 'agents', '--json'])
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default(behaviour=_raising(error))
    with ShouldRaise(error):
        Claude().reported()


def _dead(pid: int, sig: int) -> None:
    raise ProcessLookupError


def _foreign(pid: int, sig: int) -> None:
    raise PermissionError


def test_live_filters_out_an_entry_whose_pid_has_died(tmpdir: TempDir, replace: Replacer) -> None:
    worktree = tmpdir.makedir('wt')
    _registry(replace, '[{"sessionId": "x", "status": "idle", "pid": 999999}]')
    replace.in_module(os.kill, _dead, module=os)
    compare(Claude().live(worktree), expected=[])
    compare(  # checked() keeps the corpse, marked, for surfacing
        Claude().checked(worktree),
        expected=[
            AgentSession(
                id='x',
                name='x',
                status='idle',
                cwd=Path('.'),
                summary=None,
                pid=999999,
                stale='claimed pid 999999 is not running',
            )
        ],
    )


def test_live_keeps_an_entry_whose_pid_belongs_to_another_user(
    tmpdir: TempDir, replace: Replacer
) -> None:
    worktree = tmpdir.makedir('wt')
    _registry(replace, '[{"sessionId": "x", "status": "idle", "pid": 1}]')
    replace.in_module(os.kill, _foreign, module=os)
    # a foreign process is opaque both ways: signalling it is denied and its creation
    # time is unreadable, so there is no pair to check and the claim stands
    replace.in_module(process_create_time, lambda pid: None, module=agents)
    compare(
        Claude().live(worktree),
        expected=[
            AgentSession(id='x', name='x', status='idle', cwd=Path('.'), summary=None, pid=1)
        ],
    )


def _launched(replace: Replacer) -> MockPopen:
    """Stub the launch subprocess; the argv/env it ran with lands in ``Popen.all_calls``."""
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default()
    return Popen


def test_launch_is_on_record_before_the_session_ends(
    tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
) -> None:
    # the line lands while the session runs, not once it exits — a foreground session
    # blocks in _launch for as long as the human keeps talking to it
    worktree = tmpdir.makedir('wt')
    _launched(replace)
    Claude().start(worktree, 'proj@g@agent')
    [entry] = full_logs.actual()
    compare(entry['message'], expected='agent: launched')
    compare(entry['argv'][:1] + entry['argv'][3:], expected=['claude', '--name', 'proj@g@agent'])
    compare(entry['cwd'], expected=str(worktree))
    assert entry['pid']


def test_launch_that_exits_nonzero_raises(tmpdir: TempDir, replace: Replacer) -> None:
    # a failed launch must not read as a successful one
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default(returncode=2)
    Popen.set_default(returncode=2)
    with ShouldRaise(subprocess.CalledProcessError) as raised:
        Claude().start(tmpdir.makedir('wt'), 'n')
    compare(raised.raised.returncode, expected=2)


_ENVELOPE = (
    '{"type": "result", "result": "the report", "session_id": "abc-123",'
    ' "total_cost_usd": 0.014, "duration_ms": 1969}'
)

_READONLY = [
    '--tools=Read,Grep,Glob,Bash',
    f'--allowedTools={",".join(READONLY_TOOLS)}',
    '--strict-mcp-config',
    '--permission-mode=dontAsk',
    '--setting-sources=user',
]


def _printed(replace: Replacer, stdout: str = _ENVELOPE) -> MockPopen:
    """Stub the print-mode subprocess; the argv/cwd/env it ran with lands in ``all_calls``."""
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    Popen.set_default(stdout=stdout.encode())
    return Popen


def _ready(process: subprocess.Popen[str], ready: Path) -> None:
    """
    Wait for a child to touch ``ready``: it has installed its signal handling by then.
    """
    became = until(lambda: ready.exists() or process.poll() is not None, timeout=10)
    assert became, 'the child never became ready'
    assert ready.exists(), 'the child exited before it was ready'


class TestStopRun:
    def test_asks_first_so_the_harness_can_close_its_session(self, tmpdir: TempDir) -> None:
        with subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(5)'], text=True
        ) as process:
            _stop(process)
        compare(process.returncode, expected=-signal.SIGTERM)

    def test_kills_a_process_that_ignores_the_request(self, tmpdir: TempDir) -> None:
        ready = tmpdir / 'ready'
        deaf = (
            'import signal, sys, time, pathlib\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'pathlib.Path(sys.argv[1]).touch()\n'
            'time.sleep(5)\n'
        )
        with subprocess.Popen([sys.executable, '-c', deaf, str(ready)], text=True) as process:
            _ready(process, ready)
            _stop(process, grace=0.2)
        compare(process.returncode, expected=-signal.SIGKILL)

    def test_a_process_with_a_lot_to_say_on_its_way_out_is_not_killed(
        self, tmpdir: TempDir
    ) -> None:
        ready = tmpdir / 'ready'
        chatty = (
            'import signal, sys, time, pathlib\n'
            'def leave(*_):\n'
            "    sys.stdout.write('x' * 2_000_000)\n"
            '    sys.stdout.flush()\n'
            '    sys.exit(0)\n'
            'signal.signal(signal.SIGTERM, leave)\n'
            'pathlib.Path(sys.argv[1]).touch()\n'
            'time.sleep(5)\n'
        )
        with subprocess.Popen(
            [sys.executable, '-c', chatty, str(ready)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            _ready(process, ready)
            _stop(process, grace=3)
        compare(process.returncode, expected=0)

    def test_a_descendant_holding_the_pipes_does_not_cost_the_whole_grace(
        self, tmpdir: TempDir
    ) -> None:
        ready = tmpdir / 'ready'
        parent = (
            'import subprocess, sys, time, pathlib\n'
            "held = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            'pathlib.Path(sys.argv[1]).write_text(str(held.pid))\n'
            'time.sleep(30)\n'
        )
        with subprocess.Popen(
            [sys.executable, '-c', parent, str(ready)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            _ready(process, ready)
            try:
                began = time.monotonic()
                _stop(process, grace=10)
                took = time.monotonic() - began
            finally:
                os.kill(int(ready.read_text()), signal.SIGKILL)
        compare(process.returncode, expected=-signal.SIGTERM)
        assert took < 5, took


class TestRun:
    def test_readonly_argv_result_and_log(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        worktree = tmpdir.makedir('wt')
        Popen = _printed(replace)
        compare(
            Claude().run(worktree, 'proj@errand-abc123@agent', 'report on X'), expected='the report'
        )
        root = Popen.all_calls[0]
        compare(
            root.args[0],
            expected=['claude', '-p', '--output-format', 'json', *_READONLY, 'report on X'],
        )
        compare(root.kwargs['cwd'], expected=worktree)
        full_logs.check(
            {
                'level': 'INFO',
                'message': 'agent: run',
                'run': 'proj@errand-abc123@agent',
                'session_id': 'abc-123',
                'cost_usd': 0.014,
                'duration_ms': 1969,
            }
        )

    def test_default_tools_carry_no_tool_wall(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _printed(replace)
        Claude().run(tmpdir.makedir('wt'), 'n', 'p', tools=Tools.DEFAULT)
        compare(
            Popen.all_calls[0].args[0], expected=['claude', '-p', '--output-format', 'json', 'p']
        )

    def test_no_tools_empties_the_tool_set(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _printed(replace)
        Claude().run(tmpdir.makedir('wt'), 'n', 'p', tools=Tools.NONE)
        compare(
            Popen.all_calls[0].args[0],
            expected=[
                'claude',
                '-p',
                '--output-format',
                'json',
                '--tools=',
                '--strict-mcp-config',
                '--permission-mode=dontAsk',
                '--setting-sources=user',
                'p',
            ],
        )

    @pytest.mark.parametrize(
        'extra',
        [
            ['--permission-mode=bypassPermissions'],
            ['--permission-mode', 'bypassPermissions'],
            ['--tools=Write'],
            ['--allowedTools=Write'],
            ['--mcp-config', 'servers.json'],
            ['--settings={}'],
            ['--dangerously-skip-permissions'],
        ],
    )
    @pytest.mark.parametrize('tools', [Tools.READONLY, Tools.NONE])
    def test_passthrough_cannot_reopen_a_wall(
        self, tmpdir: TempDir, replace: Replacer, tools: Tools, extra: list[str]
    ) -> None:
        Popen = _printed(replace)
        option = extra[0].partition('=')[0]
        with ShouldRaise(
            UserError(f'{option}: not available on a {tools} run, which walls its tools')
        ):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p', extra, tools=tools)
        compare(Popen.all_calls, expected=[])

    def test_an_unwalled_run_takes_any_passthrough(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _printed(replace)
        Claude().run(
            tmpdir.makedir('wt'), 'n', 'p', ['--permission-mode=plan'], tools=Tools.DEFAULT
        )
        compare(
            Popen.all_calls[0].args[0],
            expected=['claude', '-p', '--output-format', 'json', '--permission-mode=plan', 'p'],
        )

    def test_input_is_fed_on_stdin(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _printed(replace)
        Claude().run(tmpdir.makedir('wt'), 'n', 'p', input='the diff')
        compare(Popen.all_calls[1].args, expected=('the diff',))

    def test_stdin_is_never_inherited(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _printed(replace)
        Claude().run(tmpdir.makedir('wt'), 'n', 'p')
        compare(Popen.all_calls[0].kwargs['stdin'], expected=subprocess.PIPE)
        compare(Popen.all_calls[1].args, expected=('',))

    def test_model_and_context_lead_matches_a_live_session(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _printed(replace)
        ctx = tmpdir / 'ctx.md'
        Claude().run(tmpdir.makedir('wt'), 'n', 'p', model='opus', context=ctx)
        compare(
            Popen.all_calls[0].args[0],
            expected=[
                'claude',
                '-p',
                '--output-format',
                'json',
                '--model',
                'opus',
                '--append-system-prompt-file',
                str(ctx),
                *_READONLY,
                'p',
            ],
        )

    def test_extra_model_beats_the_spec_model(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _printed(replace)
        Claude().run(tmpdir.makedir('wt'), 'n', 'p', ['--model=sonnet'], model='opus')
        compare(
            Popen.all_calls[0].args[0],
            expected=['claude', '-p', '--output-format', 'json', *_READONLY, '--model=sonnet', 'p'],
        )

    def test_timeout_is_passed_and_raises_through(self, tmpdir: TempDir, replace: Replacer) -> None:
        expired = subprocess.TimeoutExpired(['claude'], 5)
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(raises=Raises(communicate=expired))
        with ShouldRaise(RunError('claude did not finish within 5s')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p', timeout=5)
        assert Popen.all_calls[0].communicate('', timeout=5) in Popen.all_calls

    def test_a_cancelled_run_is_stopped(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        worktree = tmpdir.makedir('wt')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        cancel = Event()
        Popen.set_default(
            behaviour=lambda command, stdin: (
                cancel.set(),
                PopenBehaviour(raises=Raises(communicate=subprocess.TimeoutExpired(command, 0.1))),
            )[1]
        )
        with ShouldRaise(RunError('claude run was cancelled')):
            Claude().run(worktree, 'n', 'p', timeout=60, cancel=cancel)
        assert Popen.all_calls[0].terminate() in Popen.all_calls
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'n',
                'cwd': str(worktree),
                'cancelled': True,
            }
        )

    def test_cancelling_stops_and_reaps_a_real_process(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        cancel = Event()
        spawned: list[subprocess.Popen[str]] = []
        real = subprocess.Popen

        def Popen(*args: Any, **kw: Any) -> subprocess.Popen[str]:
            spawned.append(real(*args, **kw))
            cancel.set()
            return spawned[-1]

        Popen.__module__, Popen.__name__ = real.__module__, real.__name__
        replace.in_module(subprocess.Popen, Popen)
        with ShouldRaise(_Cancelled()):
            _output(
                [sys.executable, '-c', 'import time; time.sleep(5)'], tmpdir.path, '', None, cancel
            )
        compare([process.returncode for process in spawned], expected=[-signal.SIGTERM])

    def test_input_is_fed_once_however_many_slices_the_wait_takes(self, tmpdir: TempDir) -> None:
        slow = 'import sys, time; time.sleep(0.5); sys.stdout.write(sys.stdin.read())'
        compare(
            _output([sys.executable, '-c', slow], tmpdir.path, 'the title', None, Event()),
            expected='the title',
        )

    def test_an_answer_that_arrives_after_the_cancel_is_not_an_answer(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        cancel = Event()
        Popen.set_default(
            behaviour=lambda command, stdin: (
                cancel.set(),
                PopenBehaviour(stdout=b'half an ans'),
            )[1]
        )
        with ShouldRaise(_Cancelled()):
            _output(['claude', '-p'], tmpdir.path, '', None, cancel)

    def test_a_run_cancelled_before_it_starts_spawns_nothing(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _printed(replace)
        cancel = Event()
        cancel.set()
        with ShouldRaise(_Cancelled()):
            _output(['claude', '-p'], tmpdir.path, '', None, cancel)
        compare(Popen.all_calls, expected=[])

    def test_an_interrupted_run_is_stopped(self, tmpdir: TempDir, replace: Replacer) -> None:
        spawned: list[subprocess.Popen[str]] = []
        real = subprocess.Popen
        interrupt = Timer(0.2, os.kill, (os.getpid(), signal.SIGINT))

        def Popen(*args: Any, **kw: Any) -> subprocess.Popen[str]:
            spawned.append(real(*args, **kw))
            # a real signal: only that wakes the wait the run is blocked in
            interrupt.start()
            return spawned[-1]

        Popen.__module__, Popen.__name__ = real.__module__, real.__name__
        replace.in_module(subprocess.Popen, Popen)
        try:
            with ShouldRaise(KeyboardInterrupt()):
                _output(
                    [sys.executable, '-c', 'import time; time.sleep(5)'],
                    tmpdir.path,
                    '',
                    None,
                    None,
                )
        finally:
            interrupt.cancel()  # a run that left early must not interrupt the next test
        compare([process.returncode for process in spawned], expected=[-signal.SIGTERM])

    def test_a_real_nonzero_exit_raises_its_last_stderr_line(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(returncode=2, stderr=b'warming up\nInvalid API key\n')
        with ShouldRaise(RunError('Invalid API key')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p')

    def test_a_cancellable_run_that_is_left_alone_answers(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _printed(replace)
        compare(Claude().run(tmpdir.makedir('wt'), 'n', 'p', cancel=Event()), expected='the report')
        assert Popen.all_calls[0].terminate() not in Popen.all_calls

    def test_a_cancellable_run_still_times_out(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(raises=Raises(communicate=subprocess.TimeoutExpired(['claude'], 0.1)))
        with ShouldRaise(RunError('claude did not finish within 0.2s')) as raised:
            Claude().run(tmpdir.makedir('wt'), 'n', 'p', timeout=0.2, cancel=Event())
        cause = raised.raised.__cause__
        assert isinstance(cause, subprocess.TimeoutExpired)
        compare(cause.timeout, expected=0.2)
        assert Popen.all_calls[0].terminate() in Popen.all_calls

    def test_nonzero_exit_logs_stderr_then_raises(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        error = subprocess.CalledProcessError(2, ['claude'], stderr='Invalid API key\n')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(error))
        worktree = tmpdir.makedir('wt')
        with ShouldRaise(RunError('Invalid API key')) as raised:
            Claude().run(worktree, 'n', 'p')
        assert raised.raised.__cause__ is error
        # only stderr's last line reaches the error, so this line is the full record
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'n',
                'cwd': str(worktree),
                'returncode': 2,
                'stderr': 'Invalid API key',
                'stdout': '',
            }
        )

    def test_failure_stderr_is_trimmed_to_its_tail(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        error = subprocess.CalledProcessError(1, ['claude'], stderr='x' * 5000 + ' the cause')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(error))
        with ShouldRaise(RunError('x' * 3990 + ' the cause')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p')
        [entry] = full_logs.actual()
        stderr = entry['stderr']
        assert isinstance(stderr, str)
        compare(len(stderr), expected=4000)
        assert stderr.endswith(' the cause')

    def test_silent_failure_names_the_exit_status(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(subprocess.CalledProcessError(2, ['claude'])))
        with ShouldRaise(RunError('claude exited 2')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p')

    def test_missing_binary_logs_then_raises(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(FileNotFoundError('no claude')))
        worktree = tmpdir.makedir('wt')
        with ShouldRaise(RunError('claude could not be run: no claude')):
            Claude().run(worktree, 'n', 'p')
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'n',
                'cwd': str(worktree),
                'error': 'no claude',
            }
        )

    def test_a_failure_reported_in_the_envelope_names_its_reason(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        stdout = '{"is_error": true, "result": "Credit balance is too low"}'
        error = subprocess.CalledProcessError(1, ['claude'], output=stdout, stderr='')
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(error))
        with ShouldRaise(RunError('Credit balance is too low')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p')

    def test_the_envelope_reason_beats_stderr_noise(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        stdout = '{"is_error": true, "result": "Credit balance is too low"}'
        stderr = '(node:123) Warning: something deprecated\n'
        error = subprocess.CalledProcessError(1, ['claude'], output=stdout, stderr=stderr)
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(error))
        with ShouldRaise(RunError('Credit balance is too low')):
            Claude().run(tmpdir.makedir('wt'), 'n', 'p')

    def test_an_error_envelope_on_a_clean_exit_raises(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        _printed(replace, stdout='{"is_error": true, "result": "Prompt is too long"}')
        worktree = tmpdir.makedir('wt')
        with ShouldRaise(RunError('Prompt is too long')):
            Claude().run(worktree, 'n', 'p')
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'n',
                'cwd': str(worktree),
                'result': 'Prompt is too long',
            }
        )

    def test_strict_refuses_an_unparseable_envelope(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        _printed(replace, stdout='not json at all')
        worktree = tmpdir.makedir('wt')
        with ShouldRaise(RunError('claude answered without a result envelope')):
            Claude().run(worktree, 'n', 'p', strict=True)
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'n',
                'cwd': str(worktree),
                'stdout': 'not json at all',
            }
        )

    def test_run_error_is_a_user_error(self) -> None:
        assert issubclass(RunError, UserError)  # the CLI prints it rather than a traceback

    def test_unparseable_envelope_degrades_to_raw_stdout(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        _printed(replace, stdout='not json at all')
        compare(Claude().run(tmpdir.makedir('wt'), 'n', 'p'), expected='not json at all')
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run envelope did not parse, raw stdout',
                'run': 'n',
            }
        )

    def test_envelope_without_a_result_field_degrades_too(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        _printed(replace, stdout='{"type": "result"}')
        compare(Claude().run(tmpdir.makedir('wt'), 'n', 'p'), expected='{"type": "result"}')
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run envelope did not parse, raw stdout',
                'run': 'n',
            }
        )


def _bg_session(kind: str | None = 'background', pid: int = 4242) -> AgentSession:
    return AgentSession(
        id='1ff2c8e3-54c6-4afe-9b24-f1c40d360770',
        name='proj@g@agent',
        status='busy',
        cwd=Path('/wt'),
        summary=None,
        pid=pid,
        kind=kind,
    )


class TestStop:
    # a bare SIGTERM to a --bg session's pid is respawned by claude's own supervisor
    # (verified live) — a background session must go through `claude stop <short-id>`
    # instead; the short id (not the full sessionId UUID) is what `claude stop` accepts.

    def test_background_session_stops_via_claude_stop_by_short_id(
        self, replace: Replacer, full_logs: LogCapture
    ) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(returncode=0)
        session = _bg_session()
        Claude().stop(session)
        compare(Popen.all_calls[0].args[0], expected=['claude', 'stop', '1ff2c8e3'])
        full_logs.check(
            {
                'level': 'INFO',
                'message': 'agent stop',
                'session': 'proj@g@agent',
                'id': '1ff2c8e3',
            }
        )

    def test_background_session_stop_failure_raises(self, replace: Replacer) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(returncode=1, stderr=b"No job matching '1ff2c8e3'.\n")
        with ShouldRaise(
            UserError(
                "proj@g@agent (job 1ff2c8e3): `claude stop` failed: No job matching '1ff2c8e3'."
            )
        ):
            Claude().stop(_bg_session())

    def test_interactive_session_falls_back_to_the_base_sigterm(self, replace: Replacer) -> None:
        calls: list[tuple[AgentSession, float]] = []
        replace.on_class(
            Agent.stop, lambda self, session, timeout=10.0: calls.append((session, timeout))
        )
        session = _bg_session(kind='interactive')
        Claude().stop(session, timeout=5.0)
        compare(calls, expected=[(session, 5.0)])

    def test_session_with_no_kind_also_falls_back(self, replace: Replacer) -> None:
        # a plain foreground launch reports no `kind` at all, not just 'interactive'
        calls: list[AgentSession] = []
        replace.on_class(Agent.stop, lambda self, session, timeout=10.0: calls.append(session))
        session = _bg_session(kind=None)
        Claude().stop(session)
        compare(calls, expected=[session])


def _initialized(*commands: str, subtype: str = 'success', error: str | None = None) -> str:
    """
    The control_response line claude answers an ``initialize`` request with, trimmed.
    """
    response: dict[str, object] = {
        'commands': [{'name': name, 'description': '', 'argumentHint': ''} for name in commands],
        'claude_code_version': '2.1.346',
    }
    body: dict[str, object] = {'subtype': subtype, 'request_id': 'chimera-skills'}
    body.update({'error': error} if error is not None else {'response': response})
    return json.dumps({'type': 'control_response', 'response': body}) + '\n'


_HOOK_LINE = '{"type": "system", "subtype": "hook_started", "hook_event": "SessionStart"}\n'

_SKILLS_ARGV = [
    'claude',
    '-p',
    '--bare',
    '--input-format',
    'stream-json',
    '--output-format',
    'stream-json',
    '--verbose',
]


class TestReviewSkill:
    def test_is_the_built_in_pr_reviewer(self) -> None:
        compare(Claude.review_skill, expected='code-review')

    def test_command_runs_it_at_high_effort_on_the_target(self) -> None:
        compare(Claude().review_command('43101'), expected='/code-review high 43101')


class TestSkills:
    def test_lists_what_a_session_would_be_offered(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        Popen = _printed(replace, _HOOK_LINE + _initialized('code-review', 'clear'))
        cwd = tmpdir.makedir('ws')
        compare(Claude().skills(cwd), expected=frozenset({'code-review', 'clear'}))
        root = Popen.all_calls[0]
        compare(root.args[0], expected=_SKILLS_ARGV)
        compare(root.kwargs['cwd'], expected=cwd)
        # the request then EOF: no user message is ever sent, so no model turn can start
        assert Popen.all_calls[0].communicate(SKILLS_REQUEST, timeout=30.0) in Popen.all_calls
        full_logs.check(
            {'level': 'INFO', 'message': 'agent: skills', 'version': '2.1.346', 'count': 2}
        )

    def test_the_request_is_initialize_and_nothing_else(self) -> None:
        compare(
            [json.loads(line) for line in SKILLS_REQUEST.split('\n') if line],
            expected=[
                {
                    'type': 'control_request',
                    'request_id': 'chimera-skills',
                    'request': {'subtype': 'initialize'},
                }
            ],
        )

    def test_an_error_response_raises_its_reason(self, tmpdir: TempDir, replace: Replacer) -> None:
        _printed(replace, _initialized(subtype='error', error='not now'))
        with ShouldRaise(RunError('claude would not list its skills: not now')):
            Claude().skills(tmpdir.makedir('ws'))

    def test_an_error_response_without_a_reason_still_raises(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        _printed(replace, json.dumps({'type': 'control_response', 'response': {}}) + '\n')
        with ShouldRaise(RunError('claude would not list its skills: no reason given')):
            Claude().skills(tmpdir.makedir('ws'))

    def test_no_response_at_all_raises(self, tmpdir: TempDir, replace: Replacer) -> None:
        _printed(replace, _HOOK_LINE + 'not json\n')
        with ShouldRaise(RunError('claude answered without listing its skills')):
            Claude().skills(tmpdir.makedir('ws'))

    def test_a_failed_probe_raises_like_a_failed_run(
        self, tmpdir: TempDir, replace: Replacer, full_logs: LogCapture
    ) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=_raising(FileNotFoundError('no claude')))
        cwd = tmpdir.makedir('ws')
        with ShouldRaise(RunError('claude could not be run: no claude')):
            Claude().skills(cwd)
        full_logs.check(
            {
                'level': 'WARNING',
                'message': 'agent: run failed',
                'run': 'skills',
                'cwd': str(cwd),
                'error': 'no claude',
            }
        )


def test_print_args_defaults() -> None:
    compare(
        _print_args((), None, None, Tools.READONLY),
        expected=['-p', '--output-format', 'json', *_READONLY],
    )


def test_session_args_passthrough_model_beats_spec_model() -> None:
    compare(
        _session_args(['--name', 'n'], None, ['--model', 'sonnet'], False, model='opus'),
        expected=['--name', 'n', '--model', 'sonnet'],
    )


def test_session_args_passthrough_model_equals_form_beats_spec_model() -> None:
    compare(
        _session_args(['--name', 'n'], None, ['--model=sonnet'], False, model='opus'),
        expected=['--name', 'n', '--model=sonnet'],
    )


def _transcript(folder: Path, name: str, body: str, mtime: float) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / name
    f.write_text(body)
    os.utime(f, (mtime, mtime))
    return f


def test_session_summary_reads_newest_transcript_for_cwd(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    folder = projects / '-work-proj'  # munged from the cwd below
    _transcript(folder, 'old.jsonl', '{"type": "last-prompt", "lastPrompt": "stale"}\n', 1000)
    _transcript(
        folder,
        'live.jsonl',
        '{"type": "user", "message": "hi"}\n'
        '{"type": "last-prompt", "lastPrompt": "fix\\nthe   bug"}\n'
        '\n'  # blank lines are skipped (this one is reached first, in reverse)
        '{"type": "assistant", "message": "ok"}\n',
        2000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='fix the bug')


def test_session_summary_prefers_title_over_prompt(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n'
        '{"type": "ai-title", "aiTitle": "ai topic"}\n'
        '{"type": "custom-title", "customTitle": "my title"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='my title')


def test_session_summary_uses_ai_title_when_no_custom_title(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n'
        '{"type": "ai-title", "aiTitle": "ai topic"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='ai topic')


def test_session_summary_skips_title_equal_to_name(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        # Claude persists --name as a custom-title; it must not just echo the name.
        '{"type": "custom-title", "customTitle": "proj@goal@agent"}\n'
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'proj@goal@agent', projects), expected='fix the bug')


def test_session_summary_takes_latest_of_each_record(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        '{"type": "custom-title", "customTitle": "old name"}\n'
        '{"type": "custom-title", "customTitle": "new name"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='new name')


def test_session_summary_skips_typed_record_missing_its_value(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        # a last-prompt record may carry no lastPrompt field; fall through to what does
        '{"type": "last-prompt"}\n{"type": "ai-title", "aiTitle": "ai topic"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='ai topic')


def test_session_summary_when_no_folder(tmpdir: TempDir) -> None:
    assert session_summary('/work/proj', 'agent', tmpdir.path) is None


def test_session_summary_when_transcript_has_no_title_or_prompt(tmpdir: TempDir) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(projects / '-work-proj', 'sess.jsonl', '{"type": "user", "message": "hi"}\n', 1000)
    assert session_summary('/work/proj', 'agent', projects) is None


def test_session_summary_keeps_a_record_whole_across_unicode_separators(
    tmpdir: TempDir, full_logs: LogCapture
) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj',
        's.jsonl',
        # pasted text carries U+2028/U+2029 inside the JSON string; a record is one \n line
        '{"type": "ai-title", "aiTitle": "stale"}\n'
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n'
        '{"type": "ai-title", "aiTitle": "ai topic"}\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='ai topic')
    full_logs.check()


def test_session_summary_skips_a_torn_final_line(tmpdir: TempDir, full_logs: LogCapture) -> None:
    projects = tmpdir.makedir('projects')
    transcript = _transcript(
        projects / '-work-proj',
        's.jsonl',
        # the live session is still writing the last record when we read it
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n{"type": "last-pro',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='fix the bug')
    full_logs.check(
        {
            'level': 'WARNING',
            'message': 'agent: skipped unreadable transcript lines',
            'transcript': str(transcript),
            'skipped': 1,
        }
    )


def test_session_summary_skips_a_non_dict_record(tmpdir: TempDir, full_logs: LogCapture) -> None:
    projects = tmpdir.makedir('projects')
    transcript = _transcript(
        projects / '-work-proj',
        's.jsonl',
        '{"type": "last-prompt", "lastPrompt": "fix the bug"}\n[1, 2]\n"text"\n',
        1000,
    )
    compare(session_summary('/work/proj', 'agent', projects), expected='fix the bug')
    full_logs.check(
        {
            'level': 'WARNING',
            'message': 'agent: skipped unreadable transcript lines',
            'transcript': str(transcript),
            'skipped': 2,
        }
    )


def test_sessions_enriches_checked_sessions_with_a_summary(
    tmpdir: TempDir, replace: Replacer
) -> None:
    projects = tmpdir.makedir('projects')
    _transcript(
        projects / '-work-proj', 'a.jsonl', '{"type": "last-prompt", "lastPrompt": "do it"}\n', 1000
    )
    checked = [
        AgentSession(
            id='a', name='proj@goal@agent', status='busy', cwd=Path('/work/proj'), summary=None
        ),
        AgentSession(id='bare', name='bare', status='idle', cwd=Path('/elsewhere'), summary=None),
        AgentSession(  # a marked corpse rides through enrichment, mark intact — never dropped
            id='ghost', name='ghost', status='?', cwd=Path('/gone'), summary=None, stale='dead pid'
        ),
    ]
    replace.on_class(Claude.checked, lambda self, cwd=None: list(checked))
    compare(
        Claude(projects).sessions(),
        expected=[
            AgentSession(
                id='a',
                name='proj@goal@agent',
                status='busy',
                cwd=Path('/work/proj'),
                summary='do it',  # from the transcript; 'bare' has none to find
            ),
            AgentSession(
                id='bare', name='bare', status='idle', cwd=Path('/elsewhere'), summary=None
            ),
            AgentSession(
                id='ghost',
                name='ghost',
                status='?',
                cwd=Path('/gone'),
                summary=None,
                stale='dead pid',
            ),
        ],
    )


def test_sessions_skips_enrichment_when_the_registry_had_no_cwd(replace: Replacer) -> None:
    # a cwd-less record parses to Path('.') — there is no transcript folder to read
    lonely = AgentSession(id='lonely', name='lonely', status='working', cwd=Path('.'), summary=None)
    replace.on_class(Claude.checked, lambda self, cwd=None: [lonely])
    compare(Claude().sessions(), expected=[lonely])


def _warnings(logs: LogCapture) -> list[str]:
    """The warning messages captured, so an absence assertion fails readably."""
    return [r['message'] for r in logs.actual() if r['level'] == 'WARNING']


class TestIdentity:
    # three ids are in play and they disagree in real failures; the transcript stem is the
    # documented one *and* the resumable one, so it anchors — see agent-docs/sessions.md

    def _payload(self, **kw: object) -> dict[str, object]:
        return {'transcript_path': '/t/uuid-1.jsonl', 'session_id': 'uuid-1', **kw}

    def test_anchors_on_the_transcript_stem(self) -> None:
        compare(Claude().identity(self._payload(), {}), expected='uuid-1')

    def test_a_payload_id_that_disagrees_is_logged_and_overruled(
        self, full_logs: LogCapture
    ) -> None:
        compare(Claude().identity(self._payload(session_id='other'), {}), expected='uuid-1')
        full_logs.check_present(
            {
                'level': 'WARNING',
                'message': 'agent: session id disagrees with its transcript, '
                'anchoring on the transcript',
                'transcript_stem': 'uuid-1',
                'source': 'payload',
                'id': 'other',
            }
        )

    def test_an_env_id_that_disagrees_is_logged_and_overruled(
        self, replace: Replacer, full_logs: LogCapture
    ) -> None:
        replace.in_environ('CLAUDE_CODE_SESSION_ID', 'other')
        compare(Claude().identity(self._payload(), {}), expected='uuid-1')
        full_logs.check_present(
            {
                'level': 'WARNING',
                'message': 'agent: session id disagrees with its transcript, '
                'anchoring on the transcript',
                'transcript_stem': 'uuid-1',
                'source': 'env',
                'id': 'other',
            }
        )

    def test_without_a_transcript_the_payload_id_is_all_there_is(self) -> None:
        compare(Claude().identity({'session_id': 'uuid-1'}, {}), expected='uuid-1')

    def _env_file(self, session_id: str) -> dict[str, str]:
        """The path a SessionStart hook is handed — the id is the parent directory."""
        return {ENV_FILE_VAR: f'/Users/x/.claude/session-env/{session_id}/sessionstart-hook-1.sh'}

    def test_an_agreeing_env_file_says_nothing(self, full_logs: LogCapture) -> None:
        compare(Claude().identity(self._payload(), self._env_file('uuid-1')), expected='uuid-1')
        compare(_warnings(full_logs), expected=[])

    def test_an_env_file_that_disagrees_is_logged_and_overruled(
        self, full_logs: LogCapture
    ) -> None:
        # the fourth witness, and the point of having it: #41 was a payload id diverging
        # on a background job, and one more independent channel makes that louder
        compare(Claude().identity(self._payload(), self._env_file('other')), expected='uuid-1')
        full_logs.check_present(
            {
                'level': 'WARNING',
                'message': 'agent: session id disagrees with its transcript, '
                'anchoring on the transcript',
                'transcript_stem': 'uuid-1',
                'source': 'env-file',
                'id': 'other',
            }
        )

    def test_an_absent_env_file_is_simply_not_a_witness(self, full_logs: LogCapture) -> None:
        # the channel is undocumented and contradicted by the official hooks page, so its
        # disappearance must cost nothing: same answer, no warning, no trace
        compare(Claude().identity(self._payload(), {}), expected='uuid-1')
        compare(Claude().identity(self._payload(), {ENV_FILE_VAR: ''}), expected='uuid-1')
        compare(_warnings(full_logs), expected=[])

    def test_a_path_of_an_unexpected_shape_is_not_a_witness(self, full_logs: LogCapture) -> None:
        # `/tmp/x.sh`'s parent is `tmp` — a plausible-looking id that is nothing of the
        # sort. A false alarm here would blunt the one signal that means "the harness
        # changed under us", so an unrecognised layout yields no witness rather than a bad one
        for odd in ('/tmp/x.sh', '/', 'sessionstart-hook-1.sh', '/a/b/c/d.sh'):
            compare(Claude().identity(self._payload(), {ENV_FILE_VAR: odd}), expected='uuid-1')
        compare(_warnings(full_logs), expected=[])

    def test_session_id_from_env(self, replace: Replacer) -> None:
        assert Claude().session_id_from_env() is None
        replace.in_environ('CLAUDE_CODE_SESSION_ID', 'uuid-9')
        compare(Claude().session_id_from_env(), expected='uuid-9')


class TestAddressable:
    def test_fails_open(self) -> None:
        assert Claude().addressable({}, {})  # older claude with no entrypoint stamp
        assert Claude().addressable({}, {'CLAUDE_CODE_ENTRYPOINT': 'cli'})

    def test_a_browser_draft_is_not_a_conversation(self) -> None:
        assert not Claude().addressable({'agent_type': 'claude'}, {})

    def test_a_print_run_is_not_a_conversation(self) -> None:
        assert not Claude().addressable({}, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'})


class TestLifecycle:
    def test_a_fork_is_branched(self) -> None:
        # claude's word for backgrounding a running session; the id is new, the address isn't
        compare(Claude().lifecycle({'source': 'fork'}), expected='branched')

    def test_a_wiped_or_condensed_conversation_is_a_continuation(self) -> None:
        # /clear and /compact are the same session, same id, same row. Passing claude's
        # own word through put them on the cold-start path, where a compact could consume
        # the launch record meant for a session genuinely starting in that directory —
        # and compacts are real: a live archive holds four of them
        for source in ('clear', 'compact'):
            compare(Claude().lifecycle({'source': source}), expected='resume')

    def test_known_sources_pass_through(self) -> None:
        compare(Claude().lifecycle({'source': 'resume'}), expected='resume')
        compare(Claude().lifecycle({}), expected='startup')

    def test_an_unheard_of_source_is_a_cold_start(self) -> None:
        # the safe direction: an unclaimed launch costs an address, a claim taken by the
        # wrong session costs someone else's mail
        compare(Claude().lifecycle({'source': 'something-claude-added'}), expected='startup')

    def test_the_contract_admits_nothing_else(self) -> None:
        for source in ('startup', 'resume', 'fork', 'clear', 'compact', 'brand-new'):
            assert Claude().lifecycle({'source': source}) in {'startup', 'resume', 'branched'}


class TestAvailability:
    # "nothing is live" and "I cannot answer" are different, and reconcile writes from
    # the difference — an unavailable harness must never read as an empty machine

    def test_available_when_the_binary_is_on_the_path(self) -> None:
        assert Claude().available()

    def test_unavailable_without_it(self, replace: Replacer) -> None:
        replace.in_environ('PATH', '')
        assert not Claude().available()


def test_a_foreground_start_supplies_and_reports_its_own_session_id(
    tmpdir: TempDir, replace: Replacer
) -> None:
    # the id chimera hands claude is the one it reports back, so a launcher can record it
    Popen = _launched(replace)
    supplied = Claude().start(tmpdir.makedir('wt'), 'n')
    assert supplied is not None
    UUID(supplied)  # a real uuid, not a handle claude would refuse
    argv = Popen.all_calls[0].args[0]
    compare(argv[: argv.index('--name')], expected=['claude', '--session-id', supplied])


def test_a_background_start_cannot_name_its_session(tmpdir: TempDir, replace: Replacer) -> None:
    # --bg refuses --session-id ("--bg manages the session id"), so chimera doesn't guess:
    # the full id arrives later from the session's own hook
    Popen = _launched(replace)
    assert Claude().start(tmpdir.makedir('wt'), 'n', 'do it') is None
    assert '--session-id' not in Popen.all_calls[0].args[0]


class TestOpening:
    # a first turn for a session that stays in the foreground: claude's positional prompt,
    # without the --bg a prompt otherwise brings

    def test_rides_as_the_positional_prompt_of_a_foreground_session(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _launched(replace)
        supplied = Claude().start(tmpdir.makedir('wt'), 'n', opening='look around')
        assert supplied is not None  # still foreground, so still named up front
        compare(
            Popen.all_calls[0].args[0],
            expected=['claude', '--session-id', supplied, '--name', 'n', 'look around'],
        )

    def test_follows_the_passthrough_like_a_background_prompt(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        Popen = _launched(replace)
        supplied = Claude().start(
            tmpdir.makedir('wt'), 'n', extra=['--verbose'], dangerous=True, opening='look around'
        )
        compare(
            Popen.all_calls[0].args[0],
            expected=[
                'claude',
                '--session-id',
                str(supplied),
                '--name',
                'n',
                '--verbose',
                '--allow-dangerously-skip-permissions',
                'look around',
            ],
        )

    def test_refuses_beside_a_prompt(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _launched(replace)
        with ShouldRaise(ValueError('a session takes a prompt or an opening, not both')):
            Claude().start(tmpdir.makedir('wt'), 'n', 'do it', opening='look around')
        compare(Popen.all_calls, expected=[])


ID = '3cbdf6b8-16f6-4dcc-87fe-a808a9c3b8c6'
OTHER = '03228fbf-c344-4338-96f2-86422867f417'


@pytest.fixture
def spawned() -> Iterator[Orphans]:
    with orphans() as spawned:
        yield spawned


class TestOwner:
    def test_reads_the_session_id_claude_stamps_into_the_environment(
        self, tmpdir: TempDir, spawned: Orphans
    ) -> None:
        pid = spawned.sleeper(tmpdir.path, session=ID)
        compare(Claude().owner(psutil.Process(pid)), expected=ID)

    def test_reads_the_session_from_a_background_commands_task_file(
        self, tmpdir: TempDir, spawned: Orphans
    ) -> None:
        # a /bin binary's environment can't be read on macOS: the task file still can
        pid = spawned.spawn(['sleep', '60'], tmpdir.path, stdout=task_file(tmpdir.path, ID))
        compare(Claude().owner(psutil.Process(pid)), expected=ID)

    def test_prefers_the_environment_to_a_task_file(
        self, tmpdir: TempDir, spawned: Orphans
    ) -> None:
        pid = spawned.sleeper(tmpdir.path, session=ID, stdout=task_file(tmpdir.path, OTHER))
        compare(Claude().owner(psutil.Process(pid)), expected=ID)

    def test_a_file_that_is_not_a_task_file_names_nobody(
        self, tmpdir: TempDir, spawned: Orphans
    ) -> None:
        out = tmpdir / 'claude-1' / 'slug' / 'not-a-session' / 'tasks' / 'b1.output'
        out.parent.mkdir(parents=True)
        pid = spawned.spawn(['sleep', '60'], tmpdir.path, stdout=out)
        assert Claude().owner(psutil.Process(pid)) is None

    def test_an_unmarked_process_has_no_owner(self, tmpdir: TempDir, spawned: Orphans) -> None:
        pid = spawned.sleeper(tmpdir.path)
        assert Claude().owner(psutil.Process(pid)) is None

    def test_a_process_gone_since_the_scan_has_no_owner(self) -> None:
        with subprocess.Popen(['true']) as child:
            process = psutil.Process(child.pid)
        assert Claude().owner(process) is None


class TestWrapper:
    def test_recognises_the_shell_claude_runs_a_bash_command_in(
        self, tmpdir: TempDir, spawned: Orphans
    ) -> None:
        pid = spawned.wrapped(tmpdir.path, tmpdir.path, stdout=tmpdir / 'out')
        assert Claude().wrapper(psutil.Process(pid))

    def test_a_plain_shell_is_not_one(self, tmpdir: TempDir, spawned: Orphans) -> None:
        pid = spawned.spawn(['/bin/sh', '-c', 'sleep 60; true'], tmpdir.path)
        assert not Claude().wrapper(psutil.Process(pid))

    def test_a_process_gone_since_the_scan_is_not_one(self) -> None:
        with subprocess.Popen(['true']) as child:
            process = psutil.Process(child.pid)
        assert not Claude().wrapper(process)


class TestSeatMemory:
    def test_rides_as_an_inline_settings_json_before_the_passthrough(self) -> None:
        # before, so a passthrough --settings replaces it wholesale rather than being read
        compare(
            _session_args(['--name', 'n'], None, ['--verbose'], False, memory=Path('/ws/m/n')),
            expected=[
                '--name',
                'n',
                '--settings',
                '{"autoMemoryDirectory": "/ws/m/n"}',
                '--verbose',
            ],
        )

    def test_background_launch_carries_it_before_the_prompt(self) -> None:
        compare(
            _session_args(['--name', 'n'], 'go', [], True, memory=Path('/ws/m/n')),
            expected=[
                '--bg',
                '--name',
                'n',
                '--settings',
                '{"autoMemoryDirectory": "/ws/m/n"}',
                ALLOW_BYPASS,
                'go',
            ],
        )

    def test_none_adds_nothing(self) -> None:
        compare(_session_args(['--name', 'n'], None, [], False), expected=['--name', 'n'])

    @pytest.mark.parametrize('extra', [['--settings', '{"theme": "dark"}'], ['--settings=s.json']])
    def test_a_passthrough_settings_displaces_it_and_warns(
        self, extra: list[str], full_logs: LogCapture
    ) -> None:
        # folding the seat dir in would inline the caller's settings file into argv
        compare(
            _session_args(['--name', 'n'], None, extra, False, memory=Path('/m')),
            expected=['--name', 'n', *extra],
        )
        full_logs.check(
            {
                'level': 'WARNING',
                'memory': '/m',
                'message': 'agent: seat memory displaced by passthrough --settings',
            }
        )

    def test_no_warning_when_there_is_no_seat_memory_to_displace(
        self, full_logs: LogCapture
    ) -> None:
        _session_args(['--name', 'n'], None, ['--settings', 'x'], False)
        full_logs.check()

    def test_displaces_memory_names_both_spellings(self) -> None:
        assert Claude().displaces_memory(['--verbose', '--settings', 'x'])
        assert Claude().displaces_memory(['--settings=x'])
        assert not Claude().displaces_memory(['--verbose', '--settingsx'])
        assert not Claude().displaces_memory([])

    def test_start_and_resume_both_carry_it(self, tmpdir: TempDir, replace: Replacer) -> None:
        Popen = _launched(replace)
        wt = tmpdir.makedir('wt')
        Claude().start(wt, 'n', memory=Path('/m'))
        Claude().resume(wt, 'n', id='uuid-1', memory=Path('/m'))
        token = '{"autoMemoryDirectory": "/m"}'
        started, resumed = [c.args[0] for c in Popen.all_calls if c.args]  # the two spawns
        compare(started[-2:], expected=['--settings', token])
        compare(
            resumed, expected=['claude', '--resume', 'uuid-1', '--name', 'n', '--settings', token]
        )
