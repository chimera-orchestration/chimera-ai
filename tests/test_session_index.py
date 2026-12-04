import json
import shutil
import subprocess
from collections.abc import Iterator

import pytest
from testfixtures import LogCapture, Replacer, compare
from testfixtures.popen import MockPopen, PopenBehaviour, Raises

from chimera.session_index import BINARY, TIMEOUT, indexed

GONE = '86d76ad9-7108-496c-973f-287db5914c67'
KEPT = '257bfa8d-d9c8-4fed-b6fb-f38e56ca0022'


def _get(native_id: str) -> str:
    return f'{BINARY} session get {native_id} --json'


def _found(native_id: str) -> bytes:
    return json.dumps({'id': native_id, 'message_count': 80}).encode()


@pytest.fixture()
def popen(replace: Replacer) -> Iterator[MockPopen]:
    replace.in_module(shutil.which, lambda cmd: f'/opt/bin/{cmd}' if cmd == BINARY else None)
    Popen = MockPopen()
    replace.in_module(subprocess.Popen, Popen)
    yield Popen


class TestIndexed:
    def test_no_index_on_the_path_is_no_answer_at_all(self, replace: Replacer) -> None:
        # the suite's default (tests/conftest.py): the machine is never asked
        assert indexed([GONE]) is None

    def test_answers_the_ids_the_index_has(self, popen: MockPopen) -> None:
        popen.set_command(_get(GONE), stdout=_found(GONE))
        popen.set_command(
            _get(KEPT), stderr=b'{"error":"not_found"}', returncode=1
        )  # observed v0.49.1: not found exits 1, its error JSON on stderr
        compare(indexed([GONE, KEPT]), expected=frozenset({GONE}))

    def test_a_prefixed_id_still_names_the_session(self, popen: MockPopen) -> None:
        # bare provider ids are retried with known prefixes, so the canonical id may carry one
        popen.set_command(_get(GONE), stdout=_found(f'claude:{GONE}'))
        compare(indexed([GONE]), expected=frozenset({GONE}))

    def test_a_different_session_is_not_this_one(self, popen: MockPopen) -> None:
        popen.set_command(_get(GONE), stdout=_found(KEPT))
        compare(indexed([GONE]), expected=frozenset())

    def test_unparsable_output_is_not_found(self, popen: MockPopen) -> None:
        popen.set_command(_get(GONE), stdout=b'Archive results may be stale.\n')
        compare(indexed([GONE]), expected=frozenset())

    def test_json_that_is_not_a_session_is_not_found(self, popen: MockPopen) -> None:
        popen.set_command(_get(GONE), stdout=b'[]')
        compare(indexed([GONE]), expected=frozenset())

    def test_a_hung_index_is_not_found(self, popen: MockPopen) -> None:
        popen.set_command(
            _get(GONE),
            raises=Raises(communicate=subprocess.TimeoutExpired(_get(GONE), TIMEOUT)),
        )
        compare(indexed([GONE]), expected=frozenset())

    def test_an_index_that_will_not_start_is_not_found(self, popen: MockPopen) -> None:
        def missing(command: object, stdin: object) -> PopenBehaviour:
            raise FileNotFoundError(BINARY)  # on the PATH a moment ago, gone by the spawn

        popen.set_command(_get(GONE), behaviour=missing)
        compare(indexed([GONE]), expected=frozenset())

    def test_logs_what_it_asked_and_what_it_found(
        self, popen: MockPopen, full_logs: LogCapture
    ) -> None:
        popen.set_command(_get(GONE), stdout=_found(GONE))
        popen.set_command(_get(KEPT), returncode=1)
        indexed([GONE, KEPT])
        full_logs.check_present(
            {
                'level': 'INFO',
                'message': 'session index: probed',
                'index': BINARY,
                'asked': [GONE, KEPT],
                'found': [GONE],
            }
        )

    def test_logs_that_there_is_no_index(self, full_logs: LogCapture) -> None:
        indexed([GONE])
        full_logs.check_present(
            {'level': 'INFO', 'message': 'session index: none on this machine', 'index': BINARY}
        )
