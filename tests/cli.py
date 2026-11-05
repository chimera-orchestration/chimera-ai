"""Test harness for the ``ch`` CLI and how it logs.

**Why this is its own module and not conftest.** Tests need to *import* the ``Command`` type
to annotate their ``command`` fixture parameter, and importing from ``conftest`` is a cardinal
sin (pytest owns conftest; importing it as a normal module risks a second, divergent copy). So
the harness lives here, and ``conftest`` imports *from* this module to build the fixtures.

**Why ``Command`` is an alias and not just ``testfixtures.Command``.** A Chimera log line is a
dict (see :func:`_general_entry`), not testfixtures' default ``(level, message)`` tuple, so
:class:`Run` overrides ``check``/``check_logging`` to accept dicts. But ty checks a call against
the *annotation*: a bare ``command: testfixtures.Command`` resolves to the stock tuple-typed
``Run.check`` and rejects our dicts. Binding the alias to *our* :class:`Run` (``Command[Run]``)
makes the dict-typed ``check`` the one ty sees — with no per-test annotation churn.
"""

import json
import os
import re
from operator import getitem
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, TypeAlias

from testfixtures import Command as _Command
from testfixtures import TempDir
from testfixtures import LogCapture, Replacer, not_there
from testfixtures.command import AbstractRun, CheckResult
from testfixtures.comparing import compare
from testfixtures.loguru import LoguruSource
from testfixtures.mock import Mock, call
from testfixtures.outputcapture import OutputCapture
from testfixtures.popen import MockPopen, MockPopenInstance, Passthrough, PopenBehaviour
from typer._click.core import Command as ClickCommand
from typer.core import TyperGroup

from chimera.agents import Tools
from chimera.agents.claude import Claude
from chimera.agents.registry import AGENTS
from chimera.archive import Archive, ArchiveSession
from chimera.logging import configure
from chimera.processes import process_create_time

# ch dashboard forces color (color=True) so it survives watch's non-tty pipe; strip it
# before comparing captured output, same as TestRender's own _strip in test_dashboard.py.
_ANSI = re.compile(r'\x1b\[[0-9;]*m')

if TYPE_CHECKING:
    from loguru import Record

# The keys the general capture drops — the nondeterministic ones we can't assert. Everything
# else (message + all bound extra: command/phase/function/params/git/…) is kept, so any new
# logging surfaces in assertions automatically. time/pid aren't bound, so the capture (which
# reads level + extra) never sees them anyway — they live only in the file sink.
_DROP = ('duration_ms',)


def _full_entry(record: 'Record') -> dict[str, object]:
    """Every line whole: its level, its message (when set) and all bound extra."""
    entry: dict[str, object] = {'level': record['level'].name, **record['extra']}
    if record['message']:
        entry['message'] = record['message']
    return entry


def _general_entry(record: 'Record') -> dict[str, object]:
    """A line's deterministic payload — everything except the timing (:data:`_DROP`)."""
    return {key: value for key, value in _full_entry(record).items() if key not in _DROP}


def action_logs(
    command: str,
    function: str,
    params: dict[str, object],
    *,
    error: str | None = None,
    middle: Sequence[dict[str, object]] = (),
) -> list[dict[str, object]]:
    """The start/end log pair a CLI action emits, as the general capture reduces it — for
    smoke assertions. Pass ``error`` for a UserError end line (ERROR + message); a crash's
    error/traceback ride the exception, not extra, so they don't appear here. A goal in
    ``params`` rides both frames, as ``LoggingCommand`` contextualizes it. ``middle`` is
    whatever the action logged between its frames (a launch, a ref mutation) — the goal
    rides those too, contextualized over the whole invoke, so it's merged in here rather
    than repeated at each call site."""
    goal = {'goal': params['goal']} if params.get('goal') else {}
    end: dict[str, object] = {'level': 'INFO', 'command': command, 'phase': 'end', **goal}
    if error is not None:
        end['level'] = 'ERROR'
        end['error'] = error
    return [
        {
            'level': 'INFO',
            'command': command,
            'phase': 'start',
            'function': function,
            'params': params,
            **goal,
        },
        *({**entry, **goal} for entry in middle),
        end,
    ]


def context_sources(
    ws: Path, role: str, pinned: Path | None = None, knowledge: Sequence[Path] = ()
) -> dict[str, list[str]]:
    """The sources map a render logs, every glob empty — override entries for matches.

    ``pinned`` is the pinned project's dir; ``knowledge`` the project dirs an unpinned
    scope still indexes knowledge for.
    """
    sources: dict[str, list[str]] = {str(ws / 'roles' / role / '*.md'): []}
    if pinned is not None:
        sources[str(pinned / 'roles' / role / '*.md')] = []
    sources[str(ws / 'principles' / '*.md')] = []
    if pinned is not None:
        sources[str(pinned / 'principles' / '*.md')] = []
    sources[str(ws / 'knowledge' / '*.md')] = []
    for project in [pinned] if pinned is not None else list(knowledge):
        sources[str(project / 'knowledge' / '*.md')] = []
    return sources


def memory_args(workspace: Path, address: str) -> list[str]:
    """
    The ``--settings`` token a launch inside ``workspace`` carries for ``address``'s seat
    memory, placed before any passthrough — the harness's own memory dir is per git
    repository, so every seat in the one workspace repo would otherwise share one (see
    ``agent-docs/workspace-layout.md``)."""
    memory = workspace / 'state' / 'memory' / address
    return ['--settings', json.dumps({'autoMemoryDirectory': str(memory)})]


def sources_lines(sources: dict[str, list[str]]) -> list[str]:
    """The ``sources:`` block a --dry preview prints for a render's sources map."""
    return ['sources:'] + [f'  {pattern} ({len(files)})' for pattern, files in sources.items()]


def leaves(command: ClickCommand, path: str = '') -> Iterator[tuple[str, ClickCommand]]:
    """Every leaf of a Click tree as ``(canonical path, command)`` — the one notion of
    'leaf' shared by the doc pins (``test_docs``) and the role-allowlist pin
    (``test_main``), so both validate the same tree walk."""
    if isinstance(command, TyperGroup):
        for name, sub in command.commands.items():
            yield from leaves(sub, f'{path}{name} ')
    else:
        yield path.strip(), command


#: Decides how one call of a simulated program behaves, from its argv and the keywords
#: ``Popen`` was given. Raising here is raising from ``Popen(...)`` — a missing binary.
Program: TypeAlias = Callable[..., PopenBehaviour]


class ProgramPopen(MockPopen):
    """
    A :class:`MockPopen` that simulates whole programs and runs every other command for real.

    ``set_command`` matches one exact command line, which a test seldom knows when the argv
    carries a rendered prompt or a tempdir. Here each keyword names a program (``argv[0]``)
    and the :data:`Program` answering for it; anything else — git, chiefly — is passed
    through, and all of it lands in ``all_calls``.
    """

    def __init__(self, **programs: Program) -> None:
        super().__init__()
        self.programs = programs
        self.set_default(behaviour=Passthrough())

    def __call__(self, args: Any, *popenargs: Any, **kw: Any) -> MockPopenInstance:
        program = self.programs.get(str(args[0])) if isinstance(args, list | tuple) else None
        if program is not None:
            argv = list(args)
            self.set_command(args, behaviour=lambda command, stdin: program(argv, **kw))
        return super().__call__(args, *popenargs, **kw)

    def started(self, *programs: str) -> list[Any]:
        """
        The ``call.Popen(...)`` that started each run of ``programs``, oldest first.
        """
        return [
            made for made in self.all_calls if made[0] == 'Popen' and made.args[0][0] in programs
        ]

    def ran(self, *programs: str) -> list[list[str]]:
        """
        The argv of every run of ``programs``, oldest first.
        """
        return [list(made.args[0]) for made in self.started(*programs)]


def mock_programs(replace: Replacer, **programs: Program) -> ProgramPopen:
    """
    Stand a :class:`ProgramPopen` in for :class:`subprocess.Popen` — the chokepoint under
    ``subprocess.run`` and ``check_output`` alike.
    """
    Popen = ProgramPopen(**programs)
    replace.in_module(subprocess.Popen, Popen)
    return Popen


def hide_host_git_config(replace: Replacer) -> None:
    """
    Blind every git subprocess to config the machine supplies, by file or by environment.
    """
    replace.in_environ('GIT_CONFIG_GLOBAL', os.devnull)
    replace.in_environ('GIT_CONFIG_SYSTEM', os.devnull)
    replace.in_environ('GIT_CONFIG_COUNT', not_there)  # GIT_CONFIG_KEY_<n>/VALUE_<n> pairs
    replace.in_environ('GIT_CONFIG_PARAMETERS', not_there)  # what `git -c` hands its children


def capture_launches(replace: Replacer) -> list[object]:
    """Record every ``claude`` launch as ``(argv, cwd)``, letting other commands run.

    Launches go through :class:`subprocess.Popen` (see ``Claude._launch``), which git
    also uses, so only argv starting ``claude`` is simulated — anything else runs for
    real. The stand-in answers the two things a launch asks of the process: a pid (our
    own, so its creation time reads back) and a zero exit.
    """
    calls: list[object] = []

    def claude(argv: list[str], cwd: Any = None, **kw: Any) -> PopenBehaviour:
        calls.append((argv, cwd))
        return PopenBehaviour(pid=os.getpid())

    mock_programs(replace, claude=claude)
    return calls


@dataclass(frozen=True)
class HeadlessRun:
    """
    One :meth:`~chimera.agents.Agent.run` as :func:`capture_runs` saw it.
    """

    platform: str
    cwd: Path
    name: str
    prompt: str
    input: str
    model: str | None
    tools: Tools
    strict: bool
    timeout: float | None


def capture_runs(replace: Replacer, reply: str | Exception = '') -> list[HeadlessRun]:
    """
    Stub every harness's headless run, recording each call; it answers ``reply``, or raises it.

    Stubbed at the adapter method rather than the subprocess: the argv a harness builds is
    pinned once, in ``tests/agents/test_claude.py``; a caller's tests pin what it asked for.
    """
    runs: list[HeadlessRun] = []

    def run(
        self: Claude,
        cwd: Path,
        name: str,
        prompt: str,
        extra: Sequence[str] = (),
        *,
        input: str = '',
        model: str | None = None,
        context: Path | None = None,
        tools: Tools = Tools.READONLY,
        timeout: float | None = None,
        strict: bool = False,
        cancel: Event | None = None,
    ) -> str:
        runs.append(
            HeadlessRun(self.platform, cwd, name, prompt, input, model, tools, strict, timeout)
        )
        if isinstance(reply, Exception):
            raise reply
        return reply

    replace.on_class(Claude.run, run)
    return runs


class OtherHarness(Claude):
    """
    A second registered harness, so a test can prove a caller follows the configured one.
    """

    platform = 'other'
    small_model = 'tiny'
    review_skill = 'audit'


def register_other_harness(replace: Replacer) -> None:
    """
    Register :class:`OtherHarness` as ``other`` for the length of the test.
    """
    replace(
        target=not_there,
        container=AGENTS,
        accessor=getitem,
        name='other',
        replacement=OtherHarness(),
        strict=False,
    )


class _AnySessionId:
    """Matches any freshly minted session id, for argv a test can't spell out.

    A foreground launch chooses its own uuid, so an exact assertion is impossible — but
    asserting *nothing* would let a malformed id through. This checks the shape, leaving
    the rest of the argv pinned exactly; that the id claude is given is the one ``start``
    reports back is pinned once, in ``tests/agents/test_claude.py``.
    """

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and _UUID.fullmatch(other) is not None

    def __hash__(self) -> int:
        return hash(_UUID.pattern)

    def __repr__(self) -> str:
        return '<a minted session id>'


_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')

SESSION_ID = _AnySessionId()


def launching(argv: Sequence[object], cwd: Path, platform: str = 'claude') -> dict[str, object]:
    """The ``agent: launching`` line a launcher lands before it spawns anything.

    The moment an address is established — recorded ahead of the session so the session's
    own hook can claim it (see ``chimera.commands.agent.record_launch``). The address is
    read out of the argv the launch would use, so a test states it once.
    """
    address = (
        argv[argv.index('--name') + 1] if '--name' in argv else argv[argv.index('--resume') + 1]
    )
    return {
        'level': 'INFO',
        'message': 'agent: launching',
        'address': address,
        'cwd': str(cwd),
        'platform': platform,
    }


def launched(argv: Sequence[object], cwd: Path) -> dict[str, object]:
    """The ``agent: launched`` line a launch lands, as the captures reduce it.

    Deterministic because :func:`capture_launches` reports our own process, so the pid
    and its creation time are ours to compute — the same pair a real launch records of
    the harness process it spawned."""
    return {
        'level': 'INFO',
        'message': 'agent: launched',
        'pid': os.getpid(),
        'create_time': process_create_time(os.getpid()),
        'cwd': str(cwd),
        'argv': list(argv),
    }


def general_capture() -> LogCapture:
    """Capture the deterministic payload of every INFO+ line (drops only the timing).

    DEBUG stays out: that level is the per-git-command trace (see ``chimera.git``), whose
    exact command sequences are an implementation detail no CLI assertion should pin.
    """
    return LogCapture(LoguruSource(attributes=_general_entry, level='INFO'))


def full_capture() -> LogCapture:
    """Capture every line whole (level + message + all bound extra) for the mechanism tests."""
    return LogCapture(LoguruSource(attributes=_full_entry))


class Run(AbstractRun):
    """A run of the ``ch`` CLI, tailored to how Chimera logs.

    Logging is loguru, captured via :func:`general_capture` (the deterministic payload of each
    line). The sink setup (:func:`chimera.logging.configure`) is mocked away — it's one call to
    one file, so we just assert it happened on every run rather than restating it.
    """

    @classmethod
    def setup_logging(cls) -> LogCapture:
        return general_capture()

    @classmethod
    def setup_mocks(cls, replace: Replacer) -> Mock:
        mocks = Mock()
        replace.in_module(configure, mocks.configure)
        return mocks

    @staticmethod
    def check_output(expected: str, output: OutputCapture) -> CheckResult:
        # ch dashboard forces color (chimera.commands.dashboard) so it survives watch's
        # non-tty pipe; strip it here so every command's expected output stays plain text.
        actual = _ANSI.sub('', output.captured)
        return CheckResult(
            'output', compare(expected=expected.strip(), actual=actual.strip(), raises=False)
        )

    @staticmethod
    def check_logging(expected: Sequence[object], logging: LogCapture) -> CheckResult:
        # a line is a dict, not testfixtures' default (level, message) tuple — see _general_entry.
        return CheckResult('logging', logging.check(*expected, raises=False))

    def check(self, logging: Sequence[object], output: str = '', return_code: int = 0) -> None:
        __tracebackhide__ = True
        self.check_results(
            self.check_output(output, self.output),
            self.check_return_code(return_code, self.return_code),
            self.check_logging(logging, self.logging),
            self.check_mock_calls([call.configure()], self.mocks),
        )


Command: TypeAlias = _Command[Run]


def as_session(
    tmpdir: TempDir, replace: Replacer, address: str | None, workspace: Path | None = None
) -> Path:
    """Run the rest of the test inside a recorded session holding ``address``.

    The evidence a role and its fence are read from: a workspace, a session row, and the
    harness naming this process as that session. Replaces the old ``CHIMERA_ROLE`` stamp
    — which is exactly the point, since the stamp never reached a background session.

    Makes a bare workspace and chdirs into it unless ``workspace`` names one the test
    has already built; returns it either way.
    """
    if workspace is not None:
        ws = workspace
    else:
        tmpdir.dump('ws/config.yaml', {'kind': 'workspace'})
        ws = tmpdir.path / 'ws'
        os.chdir(ws)
    replace.in_environ('CHIMERA_WORKSPACE', str(ws))
    replace.in_environ('CLAUDE_CODE_SESSION_ID', 'uuid-session')
    with Archive.open(ws / 'state' / 'archive.db') as store:
        store.record_session(
            ArchiveSession(
                platform='claude',
                native_id='uuid-session',
                status='startup',
                started_at=datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc),
                address=address,
            )
        )
    return ws
