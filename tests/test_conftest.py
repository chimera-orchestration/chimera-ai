import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest
from testfixtures import Replacer, ShouldRaise, TempDir, compare
from testfixtures.popen import MockPopen, Passthrough

from chimera.agents.claude import Claude
from chimera.archive import Archive
from tests.cli import hide_host_git_config


class TestNoRealHarness:
    # the autouse guard in conftest: a test that reaches the real harness binary must fail
    # loudly rather than start a session. See agent-docs/unit-and-functional-testing.md.

    def test_refuses_a_harness_launch(self) -> None:
        with ShouldRaise(AssertionError) as raised:
            subprocess.Popen(['claude', '--name', 'proj@g@agent'])
        assert 'tried to run the real harness binary' in str(raised.raised)

    def test_refuses_a_harness_binary_named_by_path(self) -> None:
        with ShouldRaise(AssertionError):
            subprocess.Popen(['/usr/local/bin/claude', 'agents', '--json'])

    def test_lets_every_other_command_through(self) -> None:
        result = subprocess.run(['echo', 'hello'], capture_output=True, text=True)
        compare(result.stdout, expected='hello\n')

    def test_refuses_a_harness_passed_through_a_mock(self, replace: Replacer) -> None:
        # Passthrough holds its own reference to the real Popen, taken before the guard went in
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=Passthrough())
        with ShouldRaise(AssertionError) as raised:
            subprocess.Popen(['claude', '--name', 'proj@g@agent'])
        assert 'tried to run the real harness binary' in str(raised.raised)

    def test_lets_every_other_command_through_a_mock(self, replace: Replacer) -> None:
        Popen = MockPopen()
        replace.in_module(subprocess.Popen, Popen)
        Popen.set_default(behaviour=Passthrough())
        result = subprocess.run(['echo', 'hello'], capture_output=True, text=True)
        compare(result.stdout, expected='hello\n')

    def test_tolerates_a_string_command(self) -> None:
        # shell=True passes a str, not a sequence — the guard must not choke on it
        compare(subprocess.Popen('exit 0', shell=True).wait(), expected=0)


class TestNoLiveArchive:
    # the second containment: identity resolution reads the archive on every invocation,
    # and workspace resolution walks up from cwd — which, for the suite, is inside a
    # chimera worktree. See agent-docs/unit-and-functional-testing.md.

    def test_refuses_an_archive_outside_this_tests_directory(self, tmpdir: TempDir) -> None:
        with ShouldRaise(AssertionError) as raised:
            Archive.open(Path.home() / 'lycia' / 'state' / 'archive.db')
        assert 'outside its own directory' in str(raised.raised)

    def test_allows_this_tests_own(self, tmpdir: TempDir) -> None:
        Archive.open(tmpdir.path / 'state' / 'archive.db').close()


class TestStubHarnessBinaries:
    # the third containment: whether a harness is installed is the suite's decision, not the
    # machine's. See agent-docs/unit-and-functional-testing.md.

    def test_a_harness_is_available_wherever_the_suite_runs(self) -> None:
        assert Claude().available()

    def test_the_machine_s_own_binary_is_never_the_one_found(self, _harness_stubs: Path) -> None:
        found = shutil.which('claude')
        assert found is not None
        compare(Path(found).parent, expected=_harness_stubs)

    def test_a_test_can_still_take_the_harness_away(self, replace: Replacer) -> None:
        replace.in_environ('PATH', '')
        assert not Claude().available()


class TestNoHostLookups:
    # the class the three containments above all serve: what the machine has installed is
    # never an input. See agent-docs/unit-and-functional-testing.md.

    def test_refuses_a_lookup_the_suite_has_not_decided(self) -> None:
        with ShouldRaise(AssertionError) as raised:
            shutil.which('fblog')
        assert 'asked the machine what it has installed' in str(raised.raised)

    def test_says_how_to_decide_it_instead(self) -> None:
        with ShouldRaise(AssertionError) as raised:
            shutil.which('brew')
        assert 'replace.in_module(shutil.which' in str(raised.raised)

    def test_a_test_may_still_decide_it_itself(self, replace: Replacer) -> None:
        replace.in_module(shutil.which, lambda name: f'/opt/{name}')
        compare(shutil.which('fblog'), expected='/opt/fblog')


class TestNoHostGitConfig:
    def test_hides_config_a_host_supplies_by_file_or_environment(
        self, tmpdir: TempDir, replace: Replacer
    ) -> None:
        replace.in_environ('GIT_CONFIG_GLOBAL', str(tmpdir.write('global', '[a]\n\tfile = 1\n')))
        replace.in_environ('GIT_CONFIG_SYSTEM', str(tmpdir.write('system', '[a]\n\tfile = 2\n')))
        replace.in_environ('GIT_CONFIG_COUNT', '1')
        replace.in_environ('GIT_CONFIG_KEY_0', 'a.counted')
        replace.in_environ('GIT_CONFIG_VALUE_0', '3')
        replace.in_environ('GIT_CONFIG_PARAMETERS', "'a.parameter'='4'")
        hide_host_git_config(replace)
        listed = subprocess.run(
            ['git', 'config', '--list', '--show-scope'],
            cwd=tmpdir.path,
            capture_output=True,
            text=True,
            check=True,
        )
        compare(  # a vendor build's baked-in defaults carry no scope a user can set
            [
                line
                for line in listed.stdout.split('\n')
                if line.startswith(('system', 'global', 'command'))
            ],
            expected=[],
        )


@pytest.fixture
def child(tmpdir: TempDir) -> Iterator[int]:
    with subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(60)'], cwd=tmpdir.path
    ) as process:
        try:
            yield process.pid
        finally:
            process.kill()


class TestNoHostProcesses:
    def test_shows_only_what_stands_in_this_tests_directory(self, child: int) -> None:
        # pytest itself is chdir'd into the test's directory
        compare(sorted(p.pid for p in psutil.process_iter()), expected=sorted([os.getpid(), child]))

    def test_skips_a_process_whose_cwd_it_cannot_read(self, child: int, replace: Replacer) -> None:
        real = psutil.Process.cwd

        def cwd(process: psutil.Process) -> str:
            if process.pid == child:
                raise psutil.AccessDenied(process.pid)
            return real(process)

        replace.on_class(psutil.Process.cwd, cwd)
        compare([p.pid for p in psutil.process_iter()], expected=[os.getpid()])
