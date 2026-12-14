"""
Finding and ending what agent sessions leave running once the sessions themselves are gone.

A harness runs each command a session issues in a process of its own, and stopping the
session doesn't necessarily stop them: claude's background Bash commands outlive
``claude stop``, reparented to pid 1 (see ``agent-docs/sessions.md``, *Background commands
outlive their session*). Nothing in the process tree connects them to the session any more,
so a process is claimed by evidence it carries itself, read by each harness
(:meth:`~chimera.agents.Agent.owner`), and a whole command's process session by the shell
the harness ran it in (:meth:`~chimera.agents.Agent.wrapper`). Where a process merely
*stands* is never enough: a human's shell in a worktree carries no claim, so it is never
touched.
"""

import os
import signal
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import psutil
from loguru import logger

from chimera.agents.registry import AGENTS
from chimera.config import UserError
from chimera.dry import Dry
from chimera.processes import process_create_time, same_process

ENDED = '<ended>'
"""
The owner of a command orphaned with nothing left to name its session: a harness wrapper
reparented to pid 1, so the harness process that ran it is gone. Never a native id, so no
stop by id ever matches it; only a sweep for what dead sessions left running does.
"""

_SHOWN = 48
"""
How much of a straggler's command line its one-line form shows.
"""


@dataclass(frozen=True)
class Straggler:
    """
    A process a harness session started, still running: ``owner`` is that session's native
    id, or :data:`ENDED` when nothing names it any more.

    ``(pid, create_time)`` is the process's identity, re-checked before it is signalled — a
    pid alone is a slot the kernel reuses.
    """

    pid: int
    create_time: float
    owner: str
    cwd: Path | None
    command: str

    def __str__(self) -> str:
        command = self.command if len(self.command) <= _SHOWN else self.command[: _SHOWN - 1] + '…'
        return f'pid {self.pid} ({command})'

    @property
    def by(self) -> str:
        """
        Whose it was, for a report: ``session <short id>``, or that the session has ended.
        """
        return 'a session that has ended' if self.owner == ENDED else f'session {self.owner[:8]}'


@dataclass(frozen=True)
class _Seen:
    process: psutil.Process
    straggler: Straggler
    sid: int
    wrapper: bool
    orphaned: bool  # reparented to pid 1: whatever started it is gone


def _seen(process: psutil.Process) -> _Seen | None:
    """
    What a scan needs of ``process``, or ``None`` when it claims nothing or can't be read.
    """
    try:
        create_time = process.create_time()
        command = ' '.join(process.cmdline())
        cwd = Path(process.cwd())
        sid = os.getsid(process.pid)
        orphaned = process.ppid() == 1
    except (psutil.Error, OSError):
        return None
    owner = next((o for harness in AGENTS.values() if (o := harness.owner(process))), '')
    wrapper = any(harness.wrapper(process) for harness in AGENTS.values())
    straggler = Straggler(process.pid, create_time, owner, cwd, command)
    return _Seen(process, straggler, sid, wrapper, orphaned)


def _sessions(seen: Iterable[_Seen]) -> dict[int, str]:
    """
    The owner of each process session a harness wrapper leads, taken from what its members
    claim — when they claim exactly one session between them — or :data:`ENDED` when they
    claim none and the wrapper has been orphaned.

    The second is the long-lived case: claude deletes a session's task files in time, and
    macOS can't name an unlinked file, so a Monitor loop orphaned weeks ago carries nothing.
    Its wrapper's lost parent still says the claude that ran it is gone.
    """
    members: dict[int, list[_Seen]] = {}
    for entry in seen:
        members.setdefault(entry.sid, []).append(entry)
    owners: dict[int, str] = {}
    for sid, group in members.items():
        leader = next((e for e in group if e.straggler.pid == sid), None)
        claims = {e.straggler.owner for e in group if e.straggler.owner}
        if leader is None or not leader.wrapper:
            continue
        if len(claims) == 1:
            owners[sid] = claims.pop()
        elif not claims and leader.orphaned:
            owners[sid] = ENDED
    return owners


def owned(
    belongs: Callable[[str], bool],
    within: Sequence[Path] | None = None,
    spare: Iterable[int | None] = (),
) -> list[Straggler]:
    """
    Every running process a session ``belongs`` accepts started, optionally only those
    standing under one of ``within``.

    A process is claimed by what it carries (:meth:`~chimera.agents.Agent.owner`), or by
    sharing a process session with one that does when a harness wrapper leads it — the
    session the harness made for that one command, so the ``sleep`` a claimed wrapper is
    running goes too. ``within`` picks processes by where they stand; the rest of each
    one's command session comes along wherever it has wandered.

    Never this process or its ancestors, never anything the caller's own session started,
    never a pid in ``spare`` (the serving processes of the sessions being stopped, which
    hold their own task files open).
    """
    protected = {os.getpid(), *(parent.pid for parent in psutil.Process().parents())}
    protected.update(pid for pid in spare if pid is not None)
    mine = {own for harness in AGENTS.values() if (own := harness.session_id_from_env())}
    seen = [
        entry
        for process in psutil.process_iter()
        if process.pid not in protected and (entry := _seen(process)) is not None
    ]
    sessions = _sessions(seen)
    roots = [root.resolve() for root in within] if within is not None else None
    claimed: list[Straggler] = []
    for entry in seen:
        owner = entry.straggler.owner or sessions.get(entry.sid, '')
        if owner and owner not in mine and belongs(owner):
            claimed.append(replace(entry.straggler, owner=owner))
    if roots is None:
        return claimed
    picked = {
        s.pid
        for s in claimed
        if s.cwd is not None and any(s.cwd.resolve().is_relative_to(root) for root in roots)
    }
    carried = {
        entry.sid for entry in seen if entry.straggler.pid in picked and entry.sid in sessions
    }
    by_pid = {entry.straggler.pid: entry.sid for entry in seen}
    return [s for s in claimed if s.pid in picked or by_pid[s.pid] in carried]


def left_behind(*roots: Path) -> list[Straggler]:
    """
    What sessions no harness reports live left running under ``roots``.

    The sweep before a worktree goes: an agent stopped before chimera reaped, or one that
    died on its own, may still have commands running there. A live session's processes are
    its own business, wherever they stand.

    **A harness that cannot be consulted is not a harness reporting nothing** — the same
    refusal :func:`chimera.commands.agent.reconcile` makes: with ``claude`` off the PATH
    its registry is empty, and reading that as every session dead would reap the work of
    sessions that are running. So nothing is found until every harness can be asked.
    """
    if not (claimed := owned(lambda owner: True, within=roots)):
        return []  # the common case, and it costs no registry query
    if unavailable := [name for name, harness in AGENTS.items() if not harness.available()]:
        logger.bind(harnesses=unavailable).warning(
            'agent: harness unavailable, leaving stragglers alone'
        )
        return []
    live = {session.id for harness in AGENTS.values() for session in harness.live()}
    return [straggler for straggler in claimed if straggler.owner not in live]


def _gone(straggler: Straggler) -> bool:
    try:
        process = psutil.Process(straggler.pid)
        return process.status() == psutil.STATUS_ZOMBIE or not same_process(
            straggler.create_time, process.create_time()
        )
    except psutil.NoSuchProcess:
        return True


def reap(stragglers: Sequence[Straggler], dry: Dry = Dry(), timeout: float = 10.0) -> None:
    """
    End ``stragglers``: SIGTERM each, then wait for every one to exit.

    The same discipline as stopping a session (:meth:`chimera.agents.Agent.stop`): never
    SIGKILL — one that outlives ``timeout`` refuses, named, for a human to inspect — and
    each pid is re-checked against its creation time just before its signal, so a process
    that exited since the scan and left its pid to something else is never hit. Under
    ``dry`` the decision is logged and nothing is signalled.
    """
    if not stragglers:
        return
    logger.bind(stragglers=[{**asdict(s), 'cwd': str(s.cwd)} for s in stragglers], dry=dry.on).info(
        'agent: reap'
    )
    if dry.on:
        return
    signalled: list[Straggler] = []
    for straggler in stragglers:
        if not same_process(straggler.create_time, process_create_time(straggler.pid)):
            logger.bind(pid=straggler.pid).warning('agent: straggler pid reused, left alone')
            continue
        try:
            os.kill(straggler.pid, signal.SIGTERM)
        except ProcessLookupError:
            continue  # exited since the scan
        except PermissionError:
            raise UserError(
                f'{straggler} is not ours to signal — stop it by hand, then re-run'
            ) from None
        signalled.append(straggler)
    deadline = time.monotonic() + timeout
    while (left := [s for s in signalled if not _gone(s)]) and time.monotonic() < deadline:
        time.sleep(0.05)
    if left:
        names = ', '.join(str(s) for s in left)
        them = 'it' if len(left) == 1 else 'them'
        raise UserError(
            f'still running {timeout:g}s after SIGTERM: {names} — kill {them} by hand, then re-run'
        )
