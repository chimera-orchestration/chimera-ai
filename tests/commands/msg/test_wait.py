import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from testfixtures import Replacer, ShouldRaise, TempDir, compare
from testfixtures.mock import Mock

from chimera import processes
from chimera.commands.msg.dispose import dispose
from chimera.commands.msg.drain import drain
from chimera.commands.msg.store import mail
from chimera.commands.msg.wait import INTERVAL, TIMED_OUT, OrphanedError, line, wait
from chimera.comms import Comms, Message
from tests.cli import Command, action_logs, as_session, full_capture

NOON = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
WAIT = 'chimera.commands.msg.wait.wait'
ADDRESS = 'p@g@agent'
SESSION = 'uuid-session'  # what tests.cli.as_session records


class Enough(Exception):
    """
    Raised by a test's sleep to end a wait that would otherwise block forever.
    """


def _seed(ws: Path, id: str, subject: str = 'ping', to: str = ADDRESS) -> None:
    mail(ws).send(
        Message(
            id=id,
            sender='p@manager',
            to=to,
            kind='message',
            subject=subject,
            body='.',
            ts=NOON,
        )
    )


def _fields(id: str) -> dict[str, object]:
    return {
        'msg_id': id,
        'sender': 'p@manager',
        'to': ADDRESS,
        'kind': 'message',
        'priority': 'normal',
        'thread': None,
        're': None,
        'severity': None,
        'subject': 'ping',
        'body': '.',
    }


def _between_polls(*steps: Callable[[], object]) -> Callable[[float], None]:
    """
    A sleep running each step in turn between polls, then ending the wait.
    """
    remaining = iter(steps)

    def sleep(interval: float) -> None:
        step = next(remaining, None)
        if step is None:
            raise Enough()
        step()

    return sleep


_never = Mock(side_effect=AssertionError('slept: the wait should have returned on its first poll'))


def _ids(messages: list[Message]) -> list[str]:
    return [message.id for message in messages]


class TestWakes:
    def test_on_undelivered_mail_already_waiting(self, tmpdir: TempDir) -> None:
        # mail landing mid-turn, after the delivery hook ran, is already in new/ when the
        # session starts waiting — it must wake it, or the session idles deaf
        ws = tmpdir.path
        _seed(ws, 'm0')
        compare(_ids(wait(ws, ADDRESS, sleep=_never)), expected=['m0'])

    def test_on_an_arrival(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        sleep = _between_polls(lambda: None, lambda: _seed(ws, 'm1'))
        compare(_ids(wait(ws, ADDRESS, sleep=sleep)), expected=['m1'])

    def test_reports_everything_undelivered_at_once(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        sleep = _between_polls(lambda: (_seed(ws, 'm1'), _seed(ws, 'm2')))
        compare(_ids(wait(ws, ADDRESS, sleep=sleep)), expected=['m1', 'm2'])

    def test_polls_at_the_interval(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        pauses: list[float] = []

        def sleep(interval: float) -> None:
            pauses.append(interval)
            if len(pauses) == 2:
                _seed(ws, 'm1')

        wait(ws, ADDRESS, sleep=sleep)
        compare(pauses, expected=[INTERVAL, INTERVAL])


class TestIgnores:
    def test_mail_already_delivered(self, tmpdir: TempDir) -> None:
        # what a turn start injected (drained into cur/) and the session left unacked must
        # not wake it again, or every wait would return at once and loop a model turn
        ws = tmpdir.path
        _seed(ws, 'm0')
        drain(ws, ADDRESS)
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, sleep=_between_polls())

    def test_what_it_reported_last_time(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        compare(_ids(wait(ws, ADDRESS, sleep=_never)), expected=['m0'])
        with ShouldRaise(Enough):  # m0 is still unacked, but it has been reported
            wait(ws, ADDRESS, sleep=_between_polls())

    def test_acked_mail(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        dispose(ws, ADDRESS, 'm0')
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, sleep=_between_polls())

    def test_waiting_mail_when_asked(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, ignore_waiting=True, sleep=_between_polls(lambda: None))

    def test_waiting_mail_but_reports_it_beside_an_arrival(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        sleep = _between_polls(lambda: _seed(ws, 'm1'))
        compare(_ids(wait(ws, ADDRESS, ignore_waiting=True, sleep=sleep)), expected=['m0', 'm1'])


class TestClaims:
    def test_what_it_reports(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        wait(ws, ADDRESS, sleep=_never)
        compare(_ids(mail(ws).inbox(ADDRESS, unread_only=True)), expected=[])
        compare(_ids(mail(ws).inbox(ADDRESS)), expected=['m0'])  # claimed, not retired

    def test_keeps_waiting_when_another_drainer_wins(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        # the delivery hook can claim the mail between wait's poll and its own claim; that
        # mail went to a session, so there is nothing left to wake anyone for
        ws = tmpdir.path
        real = Comms.drain
        races = iter([True])

        def drain_after_a_rival(self: Comms, address: str) -> list[Message]:
            if next(races, False):
                real(self, address)  # the rival's claim
            return real(self, address)

        replace.on_class(Comms.drain, drain_after_a_rival)
        _seed(ws, 'm0')
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, sleep=_between_polls())


class TestTimeout:
    def test_returns_nothing_once_it_expires(self, tmpdir: TempDir) -> None:
        now = [100.0]
        pauses: list[float] = []

        def sleep(interval: float) -> None:
            pauses.append(interval)
            now[0] += interval

        found = wait(tmpdir.path, ADDRESS, timeout=12, sleep=sleep, clock=lambda: now[0])
        compare(found, expected=[])
        compare(pauses, expected=[INTERVAL, INTERVAL, 12 - 2 * INTERVAL])

    def test_zero_polls_once(self, tmpdir: TempDir) -> None:
        compare(wait(tmpdir.path, ADDRESS, timeout=0, sleep=_never), expected=[])

    def test_mail_beats_it(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        compare(_ids(wait(ws, ADDRESS, timeout=0, sleep=_never)), expected=['m0'])

    def test_logs_the_outcome(self, tmpdir: TempDir) -> None:
        with full_capture() as log:
            wait(tmpdir.path, ADDRESS, timeout=0, sleep=_never)
        log.check(
            {
                'level': 'INFO',
                'message': 'msg wait: timed out',
                'address': ADDRESS,
                'timeout': 0,
            }
        )


class TestOrphaned:
    def test_gives_up_once_its_session_has_gone(self, tmpdir: TempDir) -> None:
        # nobody is left to wake, and a wait outliving its session is the leak that kept
        # stopped agents looking busy
        alive = iter([True, False])
        with ShouldRaise(OrphanedError(ADDRESS)):
            wait(tmpdir.path, ADDRESS, sleep=lambda interval: None, alive=lambda: next(alive))

    def test_claims_nothing_for_a_session_that_has_gone(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        with ShouldRaise(OrphanedError(ADDRESS)):
            wait(ws, ADDRESS, sleep=_never, alive=lambda: False)
        compare(_ids(mail(ws).inbox(ADDRESS, unread_only=True)), expected=['m0'])

    def test_watches_the_lineage_it_started_under(self, tmpdir: TempDir, replace: Replacer) -> None:
        replace.in_module(processes.lineage, lambda pid: [(pid, 1.0)])
        checked: list[list[tuple[int, float | None]]] = []

        def intact(ancestors: list[tuple[int, float | None]]) -> bool:
            checked.append(ancestors)
            return False

        replace.in_module(processes.lineage_intact, intact)
        with ShouldRaise(OrphanedError(ADDRESS)):
            wait(tmpdir.path, ADDRESS, sleep=_never)
        compare(checked, expected=[[(os.getpid(), 1.0)]])


class TestForASession:
    # a recorded session waits on what it hasn't been shown: its seen/ ledger, which the
    # delivery hook keeps, says that exactly — wherever the mail has been claimed

    def test_wakes_on_mail_another_process_claimed(self, tmpdir: TempDir) -> None:
        # a human's drain, a bridged husk's wait, a rival wait: claimed is not shown
        ws = tmpdir.path
        _seed(ws, 'm0')
        drain(ws, ADDRESS)
        compare(_ids(wait(ws, ADDRESS, session=SESSION, sleep=_never)), expected=['m0'])

    def test_wakes_on_mail_shown_only_to_another_session(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        mail(ws).deliver(ADDRESS, 'another-session')
        compare(_ids(wait(ws, ADDRESS, session=SESSION, sleep=_never)), expected=['m0'])

    def test_ignores_what_it_was_shown_and_left_unacked(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        mail(ws).deliver(ADDRESS, SESSION)
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, session=SESSION, sleep=_between_polls())

    def test_what_it_reports_counts_as_shown(self, tmpdir: TempDir) -> None:
        # so the next wait doesn't fire on it, and the hook doesn't inject it a second time
        ws = tmpdir.path
        _seed(ws, 'm0')
        wait(ws, ADDRESS, session=SESSION, sleep=_never)
        compare(mail(ws).deliver(ADDRESS, SESSION), expected=[])
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, session=SESSION, sleep=_between_polls())

    def test_wakes_on_an_arrival(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        sleep = _between_polls(lambda: None, lambda: _seed(ws, 'm1'))
        compare(_ids(wait(ws, ADDRESS, session=SESSION, sleep=sleep)), expected=['m1'])

    def test_keeps_waiting_when_the_hook_shows_it_first(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        ws = tmpdir.path
        real = Comms.deliver
        races = iter([True])

        def hook_first(self: Comms, address: str, session: str) -> list[Message]:
            if next(races, False):
                real(self, address, session)  # the turn-start hook, a moment earlier
            return real(self, address, session)

        replace.on_class(Comms.deliver, hook_first)
        _seed(ws, 'm0')
        with ShouldRaise(Enough):
            wait(ws, ADDRESS, session=SESSION, sleep=_between_polls())

    def test_ignore_waiting_skips_what_was_unshown_at_the_start(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        sleep = _between_polls(lambda: None, lambda: _seed(ws, 'm1'))
        found = wait(ws, ADDRESS, session=SESSION, ignore_waiting=True, sleep=sleep)
        compare(_ids(found), expected=['m0', 'm1'])

    def test_logs_each_delivery_with_the_session(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        with full_capture() as log:
            wait(ws, ADDRESS, session=SESSION, sleep=_never)
        log.check(
            {
                'level': 'INFO',
                'message': 'comms: receive p@manager -> p@g@agent [message] ping (m0)',
                **_fields('m0'),
            },
            {
                'level': 'INFO',
                'message': 'comms: deliver p@manager -> p@g@agent [message] ping (m0)',
                **_fields('m0'),
                'session': SESSION,
            },
        )


class TestLogging:
    def test_a_wake_logs_each_claim(self, tmpdir: TempDir) -> None:
        ws = tmpdir.path
        _seed(ws, 'm0')
        with full_capture() as log:
            wait(ws, ADDRESS, sleep=_never)
        log.check(
            {
                'level': 'INFO',
                'message': 'comms: receive p@manager -> p@g@agent [message] ping (m0)',
                **_fields('m0'),
            }
        )

    def test_quiet_polls_log_nothing_at_all(self, tmpdir: TempDir) -> None:
        with full_capture() as log, ShouldRaise(Enough):
            wait(tmpdir.path, ADDRESS, sleep=_between_polls(lambda: None, lambda: None))
        log.check()


def test_line_carries_id_parties_kind_subject_and_body(tmpdir: TempDir) -> None:
    # all the woken turn is sure to see: a build whose hook doesn't run on it gets no body
    _seed(tmpdir.path, 'm1', subject='build red')
    [message] = mail(tmpdir.path).inbox(ADDRESS)
    compare(line(message), expected='m1  p@manager → p@g@agent  [message] build red: .')


def test_line_keeps_a_multiline_body_on_its_line() -> None:
    message = Message(
        id='m1', sender='a@@manager', to=ADDRESS, kind='request', subject='s', body='x\ny', ts=NOON
    )
    compare(line(message), expected='m1  a@@manager → p@g@agent  [request] s: x\\ny')


class TestCLI:
    def _workspace(self, tmpdir: TempDir, replace: Replacer) -> Path:
        tmpdir.dump('ws/config.yaml', {'kind': 'workspace'})
        ws = tmpdir.path / 'ws'
        replace.in_environ('CHIMERA_WORKSPACE', str(ws))
        return ws

    def test_prints_a_line_per_message_and_exits_zero(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        ws = self._workspace(tmpdir, replace)
        _seed(ws, 'm0')
        _seed(ws, 'm1')
        start, end = action_logs(
            'msg wait',
            WAIT,
            {'address': ADDRESS, 'ignore_waiting': False, 'interval': INTERVAL, 'timeout': None},
        )
        received = [
            {
                'level': 'INFO',
                'message': f'comms: receive p@manager -> p@g@agent [message] ping ({id})',
                **_fields(id),
            }
            for id in ('m0', 'm1')
        ]
        command.run('msg', 'wait', ADDRESS).check(
            output='m0  p@manager → p@g@agent  [message] ping: .\n'
            'm1  p@manager → p@g@agent  [message] ping: .',
            logging=[start, *received, end],
        )

    def test_a_session_waits_on_its_own_address_not_its_seat(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        # standing at the workspace root is the captain's seat; a reviewer session that
        # wandered there must neither take the captain's mail nor miss its own
        ws = as_session(tmpdir, replace, 'p@g@reviewer')
        _seed(ws, 'm0', to='@@captain')
        _seed(ws, 'm1', to='p@g@reviewer')
        result = command.run('msg', 'wait')
        compare(
            result.output.captured.strip(),
            expected='m1  p@manager → p@g@reviewer  [message] ping: .',
        )
        compare(_ids(mail(ws).inbox('@@captain', unread_only=True)), expected=['m0'])
        compare(mail(ws).seen('p@g@reviewer', SESSION), expected={'m1'})

    def test_with_no_session_waits_on_the_seat(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        ws = self._workspace(tmpdir, replace)
        os.chdir(ws)
        _seed(ws, 'm0', to='@@captain')
        result = command.run('msg', 'wait')
        compare(
            result.output.captured.strip(),
            expected='m0  p@manager → @@captain  [message] ping: .',
        )

    def test_blocks_until_an_arrival(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        ws = self._workspace(tmpdir, replace)
        _seed(ws, 'm0')  # waiting, and ignored as asked
        sleep = _between_polls(lambda: _seed(ws, 'm1'))
        replace(target=time.sleep, container=time, name='sleep', replacement=sleep)
        result = command.run('msg', 'wait', ADDRESS, '--ignore-waiting', '--interval', '2')
        compare(
            result.output.captured.strip(),
            expected='m0  p@manager → p@g@agent  [message] ping: .\n'
            'm1  p@manager → p@g@agent  [message] ping: .',
        )
        compare(result.return_code, expected=0)

    def test_a_timeout_has_its_own_exit_code(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        self._workspace(tmpdir, replace)
        start, end = action_logs(
            'msg wait',
            WAIT,
            {'address': ADDRESS, 'ignore_waiting': False, 'interval': INTERVAL, 'timeout': 0.0},
        )
        timed_out = {
            'level': 'INFO',
            'message': 'msg wait: timed out',
            'address': ADDRESS,
            'timeout': 0.0,
        }
        command.run('msg', 'wait', ADDRESS, '--timeout', '0').check(
            output='No mail for p@g@agent within 0s',
            logging=[start, timed_out, end],
            return_code=TIMED_OUT,
        )

    def test_an_orphan_exits_with_an_error(
        self, tmpdir: TempDir, command: Command, replace: Replacer
    ) -> None:
        self._workspace(tmpdir, replace)
        replace.in_module(processes.lineage_intact, lambda ancestors: False)
        error = f'OrphanedError: {OrphanedError(ADDRESS)}'
        start, end = action_logs(
            'msg wait',
            WAIT,
            {'address': ADDRESS, 'ignore_waiting': False, 'interval': INTERVAL, 'timeout': None},
            error=error,
        )
        command.run('msg', 'wait', ADDRESS).check(
            output=f'Error: {OrphanedError(ADDRESS)}', logging=[start, end], return_code=1
        )
