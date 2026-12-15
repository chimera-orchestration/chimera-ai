"""The comms store: inter-agent mail, one immutable message per file.

Where the archive (``chimera.archive``) is a queryable *lens* over what happened,
comms is *operational* state — the system of record for messages in flight between
actors (captain, managers, goal agents). So it is deliberately **not** the archive's
SQLite: a mailbox wants atomic delivery and single-consumer claim, which a Maildir
gives lockless and dependency-free — it runs even with no archive, and any number of
agents can send at once without a writer lock (the honest fit for chimera's
*Independence* principle).

Layout — one mailbox per address, four states, transitions are atomic renames::

    <root>/<address>/
        tmp/    # being written (rename into new/ on completion)
        new/    # delivered to the mailbox, never yet claimed
        cur/    # claimed (drained ≥once, by whoever), awaiting disposition
        done/   # disposed — handled, deferred or expired
        seen/   # per-session delivery ledgers: one file per session, the ids it was shown

A claim (``new/`` → ``cur/``) is *not* completion: any process may drain a mailbox, so a
message stays surfaced to its recipient's sessions (:meth:`Comms.deliver`) until it is
disposed — the ``seen/`` ledgers only stop the *same* session being shown the *same*
message twice.

Addresses are the ontology chimera already mints — ``pegasus``,
``<project>@manager``, ``<project>@<goal>@<actor>`` — so a mailbox name *is* a
session name. Filenames are the message id, which sorts chronologically, so a plain
directory listing is FIFO.

The store models the message *lifecycle*; *why* a message was disposed (handled vs
deferred, and the deferral reason) is audit metadata for the log, not the mailbox —
the same log-is-truth split the archive keeps. Each send, receive (drain) and disposal
logs at INFO through :func:`log_action`: routing in the message text (who -> whom, kind,
subject, id — what a live tail shows) and :meth:`Message.log_fields` bound structured —
so a message's whole journey is traceable from the log alone. Of the read-only peeks,
thread/messages trace at DEBUG (below triage, like the git command trace); inbox is
silent — it is ``ch msg wait``'s poll primitive (see :meth:`Comms.inbox`). Timestamps must
be timezone-aware.
"""

import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from loguru import logger
from pydantic import BaseModel, ConfigDict

from chimera.config import UserError

Kind = Literal['message', 'request', 'escalation', 'notice']
"""``message`` = FYI with a reply welcome; ``request`` expects one (blocks a Stop hook
while undisposed); ``escalation`` carries ``severity`` and routes upward; ``notice`` is
fire-and-forget (never nags, may carry ``expires``)."""

Priority = Literal['normal', 'urgent']

_STATES = ('tmp', 'new', 'cur', 'done')


class MessageNotFoundError(UserError):
    """``dispose`` was asked to retire a message that isn't in ``address``'s mailbox at all.

    Never raised for a message already disposed (that's the documented idempotent no-op) —
    only when ``new``/``cur``/``done`` all lack it, which means either the id is wrong or
    ``address`` is: acking the right id at the wrong mailbox must not look like success, or
    the real message is left live and silently resurfaces later as if the ack never
    happened.
    """

    def __init__(self, address: str, message_id: str) -> None:
        super().__init__(f'no such message for {address}: {message_id}')


class Message(BaseModel):
    """One inter-agent message. Immutable once sent; its lifecycle is which dir it sits in.

    ``sender``/``to`` are addresses (``<project>@<goal>@<actor>`` & friends). ``thread``
    is the id of the conversation's root message (``None`` on a root); ``re`` the id
    replied to. ``severity`` rides ``escalation`` kinds; ``expires`` a ``notice``.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    sender: str
    to: str
    kind: Kind
    subject: str
    body: str
    ts: datetime
    priority: Priority = 'normal'
    thread: str | None = None
    re: str | None = None
    severity: int | None = None
    expires: datetime | None = None
    v: int = 1

    def log_fields(self) -> dict[str, object]:
        """The canonical structured fields every log site binds for an action on this message.

        Source, destination, the identifiers of all parties and the message, and the content —
        so a message's whole journey is reconstructable from the log alone and no site (send,
        drain, dispose, delivery) can forget a field. The store's own sites bind them via
        :func:`log_action`; anywhere else, ``logger.bind(**msg.log_fields())``.
        """
        return {
            'msg_id': self.id,
            'sender': self.sender,
            'to': self.to,
            'kind': self.kind,
            'priority': self.priority,
            'thread': self.thread,
            're': self.re,
            'severity': self.severity,
            'subject': self.subject,
            'body': self.body,
        }


def compose(
    *,
    sender: str,
    to: str,
    kind: Kind,
    subject: str,
    body: str,
    priority: Priority = 'normal',
    thread: str | None = None,
    re: str | None = None,
    severity: int | None = None,
    expires: datetime | None = None,
    now: datetime | None = None,
) -> Message:
    """Build a :class:`Message` with a fresh, chronologically-sortable id and timestamp."""
    ts = now if now is not None else datetime.now(timezone.utc)
    return Message(
        id=_new_id(ts),
        sender=sender,
        to=to,
        kind=kind,
        subject=subject,
        body=body,
        ts=ts,
        priority=priority,
        thread=thread,
        re=re,
        severity=severity,
        expires=expires,
    )


class Comms:
    """A handle on the comms tree rooted at ``root`` (typically ``<workspace>/comms``)."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def send(self, message: Message) -> Message:
        """Deliver ``message`` to its recipient's mailbox; a re-send of the same id is a no-op.

        Writes to ``tmp/`` then atomically renames into ``new/`` — so a reader never sees a
        half-written file, and concurrent senders can't collide. Returns ``message`` for chaining.
        """
        mailbox = self._ensure(message.to)
        name = f'{message.id}.json'
        if any((mailbox / state / name).exists() for state in ('new', 'cur', 'done')):
            return message  # already delivered — idempotent
        tmp = mailbox / 'tmp' / name
        tmp.write_text(message.model_dump_json())
        os.replace(tmp, mailbox / 'new' / name)
        log_action('send', message)
        return message

    def inbox(self, address: str, *, unread_only: bool = False) -> list[Message]:
        """The messages awaiting ``address``, oldest first: undrained plus (by default) undisposed.

        Deliberately unlogged, even at DEBUG: this is ``ch msg wait``'s poll primitive, and a
        quiet poll every few seconds is motion, not an outcome — callers with an outcome to
        report (the one-shot ``ch msg inbox``, a wait's claim) log it themselves.
        """
        states = ('new',) if unread_only else ('new', 'cur')
        return self._collect(address, states)

    def drain(self, address: str) -> list[Message]:
        """Claim every undrained message for ``address`` (``new/`` → ``cur/``), returning them.

        The rename *is* the claim: if two drainers race, each message is claimed exactly once
        (the loser's rename fails and is skipped). A claim is delivery, not completion — an
        undisposed message keeps reaching the recipient's sessions via :meth:`deliver`.
        """
        new_dir = self._root / address / 'new'
        if not new_dir.is_dir():
            return []
        cur_dir = self._ensure(address) / 'cur'
        claimed: list[Message] = []
        for path in sorted(new_dir.glob('*.json'), key=lambda p: p.name):
            destination = cur_dir / path.name
            try:
                os.replace(path, destination)
            except FileNotFoundError:
                continue  # another drainer claimed it first
            message = _read(destination)
            log_action('receive', message)
            claimed.append(message)
        return claimed

    def deliver(self, address: str, session: str) -> list[Message]:
        """Every undisposed message for ``address`` that ``session`` hasn't seen, oldest first.

        The turn-boundary injection. Undrained mail is claimed on the way through (so
        ``cur/`` stays "delivered at least once"), but the surfaced set is *all* of ``cur/``
        minus what this session was already shown — so a message another process drained is
        still delivered here, every turn-start of every session, until ``dispose`` retires
        it. The session's ``seen/`` ledger (appended before returning) is what stops the
        same message re-injecting into its every prompt.
        """
        self.drain(address)
        seen = self.seen(address, session)
        fresh = [m for m in self._collect(address, ('cur',)) if m.id not in seen]
        if fresh:
            ledger = self._ledger(address, session)
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open('a') as file:
                file.writelines(f'{message.id}\n' for message in fresh)
            for message in fresh:
                log_action('deliver', message, session=session)
        return fresh

    def seen(self, address: str, session: str) -> set[str]:
        """
        The ids of ``address``'s messages that :meth:`deliver` has shown ``session``.

        Unlogged, like :meth:`inbox`: ``ch msg wait`` reads it on every poll.
        """
        ledger = self._ledger(address, session)
        return set(ledger.read_text().split()) if ledger.exists() else set()

    def _ledger(self, address: str, session: str) -> Path:
        return self._root / address / 'seen' / session

    def dispose(self, address: str, message_id: str) -> None:
        """Retire a message (``new/`` or ``cur/`` → ``done/``). No-op if already disposed.

        Both ``ch msg ack`` and ``ch msg defer`` land here — the store records only *that* a
        message was disposed; *how*, and any deferral reason, is the caller's to log.

        Raises :class:`MessageNotFoundError` when ``message_id`` names nothing at all in
        ``address``'s mailbox — never when it's already in ``done/`` (that's the legitimate
        idempotent re-ack, whether it got there via an earlier call of this method or a
        concurrent one racing it — see below). A caller that got the address or id wrong
        must find out now: a silent no-op here is indistinguishable from success, and the
        real message — never actually moved — keeps living in ``new``/``cur`` and resurfaces
        on a later turn as mail that looks freshly-arrived despite having supposedly been
        acked already.

        Two callers disposing the same message at once is the same race :meth:`drain` already
        guards: the loser's ``os.replace`` (or even its read, if the winner is quick enough)
        raises ``FileNotFoundError`` once the winner has moved it — caught here the same way,
        so the loser falls through to the already-``done`` check and returns quietly instead
        of surfacing a race as a crash.
        """
        mailbox = self._root / address
        name = f'{message_id}.json'
        for state in ('cur', 'new'):
            source = mailbox / state / name
            if source.exists():
                try:
                    message = _read(source)
                    os.replace(source, self._ensure(address) / 'done' / name)
                except FileNotFoundError:
                    continue  # a concurrent dispose won the race — check done/ below
                log_action('dispose', message)
                return
        if (mailbox / 'done' / name).exists():
            return
        raise MessageNotFoundError(address, message_id)

    def thread(self, address: str, thread: str) -> list[Message]:
        """Every message of a conversation in ``address``'s mailbox, oldest first, across states.

        ``thread`` is the root message's id; a message belongs to it when it *is* the root or
        carries the root as its ``thread``.
        """
        found = [
            message
            for message in self._collect(address, ('new', 'cur', 'done'))
            if thread in (message.id, message.thread)
        ]
        logger.bind(address=address, thread=thread, count=len(found)).debug(
            f'comms: thread {thread} {address} ({len(found)})'
        )
        return found

    def messages(self) -> list[tuple[str, Message]]:
        """Every message across all mailboxes, oldest first, as ``(state, message)``.

        ``state`` is ``new`` (delivered, undrained), ``cur`` (drained, awaiting disposition)
        or ``done`` (disposed, awaiting cleanup) — the whole picture, for a captain to inspect.
        """
        found: list[tuple[str, Message]] = []
        if self._root.is_dir():
            for mailbox in sorted(self._root.iterdir()):
                for state in ('new', 'cur', 'done'):
                    found.extend((state, _read(path)) for path in (mailbox / state).glob('*.json'))
        logger.bind(count=len(found)).debug(f'comms: messages ({len(found)})')
        return sorted(found, key=lambda item: item[1].id)

    def _ensure(self, address: str) -> Path:
        mailbox = self._root / address
        for state in _STATES:
            (mailbox / state).mkdir(parents=True, exist_ok=True)
        return mailbox

    def _collect(self, address: str, states: tuple[str, ...]) -> list[Message]:
        paths: list[Path] = []
        for state in states:
            directory = self._root / address / state
            if directory.is_dir():
                paths.extend(directory.glob('*.json'))
        found: list[Message] = []
        for path in sorted(paths, key=lambda p: p.name):
            try:
                found.append(_read(path))
            except FileNotFoundError:
                continue  # claimed or disposed since the listing — no longer in that state
        return found


_SUBJECT_LIMIT = 60


def log_action(action: str, message: Message, **extra: object) -> None:
    """Land ``action`` on ``message`` at INFO — the one log helper for message outcomes.

    The text carries the routing (``comms: send <sender> -> <to> [<kind>] <subject> (<id>)``)
    because that's all a live tail shows; :meth:`Message.log_fields` rides bound (plus any
    ``extra``, e.g. deliver's ``session``), so the structured record stays whole. One
    helper, so no site — the store's own or a caller's — can drift
    from either half. A subject past :data:`_SUBJECT_LIMIT` is elided in the text only —
    the bound field, like the body (which never enters the text), stays whole.
    """
    subject = message.subject
    if len(subject) > _SUBJECT_LIMIT:
        subject = subject[: _SUBJECT_LIMIT - 3] + '...'
    logger.bind(**message.log_fields(), **extra).info(
        f'comms: {action} {message.sender} -> {message.to} '
        f'[{message.kind}] {subject} ({message.id})'
    )


def _new_id(ts: datetime) -> str:
    """A chronologically-sortable, collision-free message id (also the filename stem)."""
    return f'{ts.astimezone(timezone.utc):%Y%m%dT%H%M%S%f}-{secrets.token_hex(4)}'


def _read(path: Path) -> Message:
    return Message.model_validate_json(path.read_text())
