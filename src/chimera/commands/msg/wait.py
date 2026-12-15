"""
``ch msg wait`` — block, silently and without spending a model turn, until mail arrives.

The way an idle session waits for mail: run once as a harness *background shell*, whose
exit re-invokes the session. A harness monitor is the wrong tool — it expires (claude's
after 30 minutes), so every quiet half-hour costs a turn just to re-arm it, and its
watcher outlives the session that armed it. A wait exits on mail, on ``timeout``, or
once any process it was started under has gone — the session that started it is gone, so
nobody is left to wake. Every ancestor, not just the parent: a harness wraps a background
command in a shell, which outlives a harness killed with SIGKILL. Observed 2026-12-14: two
``ch msg watch`` processes (the follow-the-inbox feed, since removed) reparented to pid 1
had run for ten days in the worktrees of long-stopped agents.

**A session waits on its own address and on what it hasn't been shown.** The CLI takes
the address from the session's archive row, never from where it stands, so a session
that has wandered into another seat neither takes that seat's mail nor misses its own.
What wakes it is unacked mail missing from the session's ``seen/`` ledger — the ledger
the delivery hook keeps — including mail already waiting at the start, and mail some
other process (a human's drain, a rival wait) already claimed: claimed is not shown.
Mail that lands mid-turn, after the hook ran, wakes it at once; mail it was shown and
left unacked never does, or every wait would return straight away, a model turn per loop.

**What it reports counts as shown**: it delivers through
:meth:`~chimera.comms.Comms.deliver`, so the hook won't inject the same mail again and
the next wait ignores it. Each line carries the body, since the woken turn may be all
the session gets: a harness need not run the hook on the turn a shell's exit starts.

Without a recorded session (a human at a terminal) there is no ledger, so it wakes on
undelivered (``new/``) mail and claims it. ``ignore_waiting`` skips whatever would have
woken it at the start, for a session that has just read its inbox with ``ch msg inbox``.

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
    The one-line rendering: id, sender, recipient, [kind] subject and body, newlines escaped.
    """
    body = message.body.replace('\n', '\\n')
    return (
        f'{message.id}  {message.sender} → {message.to}  [{message.kind}] {message.subject}: {body}'
    )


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
    session: str | None = None,
    ignore_waiting: bool = False,
    interval: float = INTERVAL,
    timeout: float | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    alive: Callable[[], bool] | None = None,
) -> list[Message]:
    """
    Block until ``address`` has mail ``session`` hasn't been shown, then deliver and return it.

    With a ``session``, that is unacked mail missing from its ``seen/`` ledger, delivered
    through :meth:`~chimera.comms.Comms.deliver` so it joins the ledger; without one,
    undelivered (``new/``) mail, claimed. Oldest first either way.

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

    def unshown() -> set[str]:
        if session is None:
            return {m.id for m in box.inbox(address, unread_only=True)}
        return {m.id for m in box.inbox(address)} - box.seen(address, session)

    waiting = unshown() if ignore_waiting else set()
    deadline = None if timeout is None else clock() + timeout
    while True:
        if not alive():
            raise OrphanedError(address)
        if unshown() - waiting:
            found = box.drain(address) if session is None else box.deliver(address, session)
            if found:
                return found
        pause = interval
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                logger.bind(address=address, timeout=timeout).info('msg wait: timed out')
                return []
            pause = min(interval, remaining)
        sleep(pause)
