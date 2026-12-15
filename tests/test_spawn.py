from itertools import count

from testfixtures import compare

from tests.spawn import until


class TestUntil:
    def test_polls_until_the_condition_holds(self) -> None:
        calls = count(1)
        assert until(lambda: next(calls) == 3, interval=0)
        compare(next(calls), expected=4)

    def test_gives_up_once_the_time_is_spent(self) -> None:
        calls = count(1)
        assert not until(lambda: next(calls) == 0, timeout=0)
        compare(next(calls), expected=2)
