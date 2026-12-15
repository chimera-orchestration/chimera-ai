import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import psutil

# Run by a throwaway interpreter that exits as soon as the child is up, so the child is
# reparented exactly as a stopped session's background command is — and, being in a session
# of its own, it is that command's shape too.
_SPAWN = (
    'import json, subprocess, sys\n'
    'argv, cwd, env, out = json.loads(sys.argv[1])\n'
    'stdout = open(out, "w") if out else subprocess.DEVNULL\n'
    'child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,\n'
    '                         stdout=stdout, stderr=stdout, start_new_session=True)\n'
    'print(child.pid)\n'
)

SNAPSHOT = '.claude/shell-snapshots/snapshot-zsh-1-abc.sh'  # what claude's Bash wrapper sources


def until(done: Callable[[], bool], timeout: float = 5, interval: float = 0.01) -> bool:
    """
    Poll ``done`` until it holds or ``timeout`` seconds pass; whether it held.
    """
    deadline = time.monotonic() + timeout
    while not (held := done()) and time.monotonic() < deadline:
        time.sleep(interval)
    return held


class Orphans:
    def __init__(self) -> None:
        self.pids: list[int] = []

    def spawn(
        self,
        argv: Sequence[str],
        cwd: Path,
        *,
        env: Mapping[str, str] | None = None,
        stdout: Path | None = None,
    ) -> int:
        out = subprocess.run(
            [
                sys.executable,
                '-c',
                _SPAWN,
                json.dumps([list(argv), str(cwd), env, stdout and str(stdout)]),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        pid = int(out.stdout)
        self.pids.append(pid)
        return pid

    def sleeper(self, cwd: Path, *, session: str | None = None, stdout: Path | None = None) -> int:
        """
        A sleeping python, marked as ``session``'s by the environment claude stamps.
        """
        env = {key: value for key, value in os.environ.items()}
        if session is not None:
            env['CLAUDE_CODE_SESSION_ID'] = session
        return self.spawn(
            [sys.executable, '-c', 'import time; time.sleep(60)'], cwd, env=env, stdout=stdout
        )

    def wrapped(
        self, cwd: Path, home: Path, command: str = 'sleep 60', *, stdout: Path, children: int = 1
    ) -> int:
        """
        A command under a shell shaped like claude's Bash wrapper; returns the wrapper's pid
        once it has started ``children`` programs of its own.
        """
        snapshot = home / SNAPSHOT
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.touch()  # a POSIX sh sourcing a missing file exits, `|| true` or not
        wrapper = (
            f'. {snapshot} 2>/dev/null || true && '
            f"eval '{command}' < /dev/null && pwd -P >/dev/null"
        )
        pid = self.spawn(['/bin/sh', '-c', wrapper], cwd, stdout=stdout)
        shell = psutil.Process(pid)
        started = until(lambda: len(self._started(shell)) >= children)
        assert started, f'{command!r} never started {children}'
        return pid

    @staticmethod
    def _started(shell: psutil.Process) -> list[psutil.Process]:
        # a forked subshell wears the wrapper's argv until it execs its program
        return [c for c in shell.children() if c.cmdline() != shell.cmdline()]

    def kill_all(self) -> None:
        for pid in self.pids:
            try:
                for child in psutil.Process(pid).children(recursive=True):
                    child.kill()
                os.kill(pid, signal.SIGKILL)
            except (psutil.Error, ProcessLookupError):
                pass


@contextmanager
def orphans() -> Iterator[Orphans]:
    spawned = Orphans()
    try:
        yield spawned
    finally:
        spawned.kill_all()


def task_file(root: Path, session: str, name: str = 'b1') -> Path:
    """
    Where claude points a background command's stdout: ``claude-<uid>/<slug>/<id>/tasks/``.
    """
    path = root / f'claude-{os.getuid()}' / '-some-slug' / session / 'tasks' / f'{name}.output'
    path.parent.mkdir(parents=True)
    return path


def running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
