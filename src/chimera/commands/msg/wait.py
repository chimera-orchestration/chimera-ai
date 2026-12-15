"""
``ch msg wait`` — block, silently and without spending a model turn, until mail arrives.

The way an idle session waits for mail: run once as a harness *background shell*, whose
exit re-invokes the session. A harness monitor is the wrong tool — it expires (claude's
after 30 minutes), so every quiet half-hour costs a turn just to re-arm it, and its
watcher outlives the session that armed it. A wait exits on mail, on ``timeout``, or
once any process it was started under has gone — the session that started it is gone, so
nobody is left to wake. Every ancestor, not just the parent: a harness wraps a background
command in a shell, which outlives a harness killed with SIGKILL. Observed 2026-12-14: two ``ch msg watch`` processes (the follow-the-inbox feed,
since removed) reparented to pid 1 had run for ten days in the worktrees of long-stopped
agents.

**What wakes it is undelivered mail** — anything in ``new/``, including mail already
waiting when the wait starts. Mail that lands mid-turn, after the delivery hook ran, is
sitting in ``new/`` when the session next waits; a baseline would swallow it and leave
the session idle with mail pending. Mail already delivered (``cur/``) never wakes it: a
session that left a message unacked would otherwise be woken at once, every time, a
model turn per loop. ``ignore_waiting`` is for a session that has just read its inbox
without claiming it (``ch msg inbox``): it ignores what is in ``new/`` at the start.

**It claims what it reports** (``new/`` → ``cur/``, logged ``comms: receive``), so the
next wait ignores it whether or not the session acks it, and whether or not the harness
runs the delivery hook on the turn the exit starts. Claiming never silences: until acked,
the hook still injects it into every turn of the recipient's sessions.

The inbox is polled every ``interval`` seconds through the store's silent poll primitive
(:meth:`chimera.comms.Comms.inbox`): a quiet poll logs nothing.
"""

import os
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from loguru import logger

from chimera import processes
from chimera.commands.msg.store import mail
from chimera.comms import Message
from chimera.config import UserError

INTERVAL = 5.0
"""
Default seconds between polls: a mailbox is two small directories, so this is cheap.
"""

TIMED_OUT = 124
"""
The exit code for a wait whose ``--timeout`` expired, as coreutils' ``timeout`` uses.
"""


def line(message: Message) -> str:
    """
    The one-line rendering: id, sender, recipient, [kind] subject.
    """
    return f'{message.id}  {message.sender} → {message.to}  [{message.kind}] {message.subject}'


class OrphanedError(UserError):
    """
    A process the wait was started under has exited, so nothing is left to wake.
    """

    def __init__(self, address: str) -> None:
        super().__init__(f'stopped waiting for {address}: the session that started it is gone')


def wait(
    workspace: Path,
    address: str,
    *,
    ignore_waiting: bool = False,
    interval: float = INTERVAL,
    timeout: float | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    alive: Callable[[], bool] | None = None,
) -> list[Message]:
    """
    Block until ``address`` has undelivered mail, then claim and return it, oldest first.

    Returns an empty list once ``timeout`` seconds have passed without mail (``0`` polls
    once). Raises :class:`OrphanedError`, claiming nothing, once ``alive`` is false — by
    default, once any process in this one's :func:`~chimera.processes.lineage` at the
    start has gone. ``sleep`` and ``clock`` default to ``time.sleep`` and
    ``time.monotonic``.
    """
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    alive = alive or partial(processes.lineage_intact, processes.lineage(os.getpid()))
    box = mail(workspace)
    waiting = {m.id for m in box.inbox(address, unread_only=True)} if ignore_waiting else set()
    deadline = None if timeout is None else clock() + timeout
    while True:
        if not alive():
            raise OrphanedError(address)
        if any(m.id not in waiting for m in box.inbox(address, unread_only=True)):
            if claimed := box.drain(address):
                return claimed
        pause = interval
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                logger.bind(address=address, timeout=timeout).info('msg wait: timed out')
                return []
            pause = min(interval, remaining)
        sleep(pause)
