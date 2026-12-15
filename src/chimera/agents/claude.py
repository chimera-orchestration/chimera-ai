"""The claude-code harness: launching, resuming and listing ``claude`` sessions."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from functools import cache
from dataclasses import replace
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from threading import Event
from time import monotonic

import psutil
from loguru import logger

from chimera.agents import BRANCHED, RESUME, STARTUP, Agent, AgentSession, RunError, Tools
from chimera.config import UserError
from chimera.processes import process_create_time

SESSION_ID_VAR = 'CLAUDE_CODE_SESSION_ID'
"""Claude stamps this into every process it spawns, so it survives where a launcher's own
env overlay cannot (a pooled background worker, a fork). Observed reliable in all five
start modes — but absent from the documented hook environment, so never trusted alone."""

TASK_OUTPUT = re.compile(
    r'/claude-\d+/[^/]+/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
    r'/tasks/[^/]+\.output$'
)
"""
Where claude points a background Bash command's stdout and stderr:
``$TMPDIR/claude-<uid>/<cwd-slug>/<session-id>/tasks/<task>.output``. Inherited by all the
command starts, and readable even for a process whose environment is not (a ``/bin`` binary
on macOS), so it names the session behind a command orphaned long after the session ended.
"""

SNAPSHOT_DIR = '/.claude/shell-snapshots/'
"""
What claude's Bash wrapper sources first: ``zsh -c 'source ~/.claude/shell-snapshots/…
&& eval '<command>' …'``, run as the leader of a process session of its own.
"""

ENV_FILE_VAR = 'CLAUDE_ENV_FILE'
"""The per-session shell file a SessionStart hook is handed, whose *parent directory* is
the session id (``~/.claude/session-env/<id>/sessionstart-hook-1.sh``).

Read only as a fourth witness in :meth:`Claude.identity`, never written to and never
depended on: the channel is undocumented and the official hooks page says the opposite of
what it does (see ``agent-docs/sessions.md``). Absent, it is simply not consulted.
"""

ENV_FILE_PARENT = 'session-env'
"""The directory the observed layout puts session-id folders in.

The shape is checked rather than assumed, because ``Path('/tmp/x.sh').parent.name`` is
``tmp`` — a plausible-looking id that is nothing of the sort. A bogus witness would fire
the disagreement warning, and that warning's whole worth is meaning "the harness changed".
"""

MEMORY_SETTING = 'autoMemoryDirectory'
"""
The documented settings key that relocates a session's auto-memory directory.

Claude keys that directory on the *git repository* — every worktree and subdirectory of
one repo shares it (documented, and observed 2.1.278: a worktree's memory landed under
its main checkout's slug) — so every seat in a workspace, itself one repo, shared one
``MEMORY.md``. Passed as inline JSON through ``--settings``, it rides the argv and so
reaches a ``--bg`` session too, where a launcher's environment never does. A relative
value is silently ignored (observed), so the caller hands over an absolute path. A later
``--settings`` replaces an earlier one wholesale (observed), which is why the token goes
before the passthrough — see :func:`_settings_args`.
"""

SETTINGS_FLAG = '--settings'

ENTRYPOINT_VAR = 'CLAUDE_CODE_ENTRYPOINT'

PRINT_ENTRYPOINT = 'sdk-cli'
"""``$CLAUDE_CODE_ENTRYPOINT`` in a one-shot ``claude -p`` run (an interactive session
gets ``cli``). Undocumented but field-verified: claude stamps it into its own process
per-mode, so a ``-p`` spawned from inside a session never inherits the parent's value."""

FORK_SOURCE = 'fork'

CONTINUING_SOURCES = frozenset({'clear', 'compact'})
"""Sources that continue an existing session rather than starting one.

Claude fires SessionStart when a conversation is wiped (``/clear``) or condensed
(``/compact``); the process, the id and the row are all the same one.
"""

KNOWN = frozenset({STARTUP, RESUME})
"""The sources that already mean what chimera's contract means by them."""
"""SessionStart ``source`` when a running session is backgrounded. The fork gets a brand
new id everywhere — env, registry and transcript — so no id survives a bridge; the payload
doesn't name the parent either (five keys, and no ``model``)."""

# claude only makes bypass-permissions mode reachable via shift-tab when launched with this;
# availability is fixed at launch, so it must ride on the very command that starts the session.
ALLOW_BYPASS = '--allow-dangerously-skip-permissions'

# the forms that already arrange for bypass mode — don't double up if the caller passed one,
# and refuse both outright when chimera itself is driven by an AI agent (Agent.restricted)
_BYPASS_FLAGS = frozenset({ALLOW_BYPASS, '--dangerously-skip-permissions'})

# Agent.run's READONLY capability in claude's own permission grammar: file inspection
# plus git archaeology, nothing else (see _tool_args for how the wall is held). Not
# watertight, though: claude's Bash allowlist is prefix-matching, so these curated git
# commands admit git's own flags, including ones that write (e.g. `git log --output=<path>`)
# — an accepted, bounded residual; the ephemeral worktree, the sweep and the caller's own
# audit of the report are the containment.
READONLY_TOOLS = (
    'Read',
    'Grep',
    'Glob',
    'Bash(git log:*)',
    'Bash(git show:*)',
    'Bash(git grep:*)',
    'Bash(git diff:*)',
    'Bash(git blame:*)',
    'Bash(git status:*)',
)


SKILLS_REQUEST = (
    json.dumps(
        {
            'type': 'control_request',
            'request_id': 'chimera-skills',
            'request': {'subtype': 'initialize'},
        }
    )
    + '\n'
)
"""
The stream-json control request the Agent SDK opens a session with; its answer lists the
session's ``commands`` — every skill and slash command — before any user message exists.
"""

# --bare: no hooks (so no archive row per probe) and no credentials read, so no model call
# could be made even by mistake; built-in skills are still listed
_SKILLS_ARGS = (
    '-p',
    '--bare',
    '--input-format',
    'stream-json',
    '--output-format',
    'stream-json',
    '--verbose',
)
_SKILLS_TIMEOUT = 30.0


def _env_file_id(env: Mapping[str, str]) -> str | None:
    """The session id ``$CLAUDE_ENV_FILE`` names, or ``None`` when it names none.

    Only the observed layout counts (:data:`ENV_FILE_PARENT`): anything else is treated as
    no witness at all rather than as a witness disagreeing, so a relocated file goes quiet
    instead of crying wolf.
    """
    path = Path(env.get(ENV_FILE_VAR) or '')
    parent = path.parent
    return parent.name if parent.parent.name == ENV_FILE_PARENT and parent.name else None


_CANCEL_POLL = 0.1  # seconds between looks at a run's cancel event
_STOP_GRACE = 5.0
"""
Seconds a run gets to exit on SIGTERM before SIGKILL. Observed 2.1.333, eight trials
(2026-12-01): ``claude -p`` exits 143 about 1.0s after SIGTERM and fires SessionEnd on the
way, at any point in the run; SIGKILL fires nothing, leaving the session's archive row
open until a lister or doctor reconciles it. SIGINT also ends it cleanly, but exits 0 —
and a SIGTERM on top of a SIGINT (what Ctrl-C then :func:`_stop` amounts to) changes
nothing. The table is in ``agent-docs/sessions.md``.
"""


class _Cancelled(Exception):
    """
    A headless run was stopped because its caller set ``cancel``.
    """


def _stop(process: subprocess.Popen[str], grace: float = _STOP_GRACE) -> None:
    """
    End ``process`` and reap it: SIGTERM, then SIGKILL if it outlives ``grace``.

    Its pipes are drained while it leaves — a child with more to say than a pipe holds
    would otherwise block on the write and sit out the whole grace, only to be killed.
    Draining stops once the process itself is gone: a descendant that inherited the pipes
    can hold them open long after, and nothing it says is wanted.
    """
    process.terminate()
    deadline = monotonic() + grace
    while (left := deadline - monotonic()) > 0:
        try:
            process.communicate(timeout=min(left, _CANCEL_POLL))
        except subprocess.TimeoutExpired:
            if process.poll() is None:
                continue
        return
    process.kill()
    process.wait()


def _output(
    argv: Sequence[str], cwd: Path, input: str, timeout: float | None, cancel: Event | None
) -> str:
    """
    ``argv``'s stdout, as ``subprocess.run(check=True)`` would give it — plus ``cancel``.

    Without ``cancel`` this is one ``communicate`` under ``timeout``. With it the wait is
    sliced, so a caller that no longer wants the answer gets the process stopped
    (:func:`_stop`) within :data:`_CANCEL_POLL` rather than left to finish a turn nobody
    will read. A timeout or an interrupt stops it the same way.
    """
    if cancel is not None and cancel.is_set():
        raise _Cancelled
    deadline = None if timeout is None else monotonic() + timeout
    with subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        feed: str | None = input
        while True:
            try:
                stdout, stderr = process.communicate(
                    feed, timeout=timeout if cancel is None else _CANCEL_POLL
                )
                break
            except subprocess.TimeoutExpired as error:
                feed = None  # already sent; communicate refuses it twice
                cancelled = cancel is not None and cancel.is_set()
                expired = cancel is None or (deadline is not None and monotonic() >= deadline)
                if not (cancelled or expired):
                    continue
                _stop(process)
                if cancelled:
                    raise _Cancelled from None
                if timeout is not None:
                    error.timeout = timeout  # the caller's limit, not the last poll slice
                raise
            except BaseException:
                _stop(process)
                raise
        if cancel is not None and cancel.is_set():
            raise _Cancelled  # an interrupted harness can exit 0 on half an answer
        if returncode := process.poll():
            raise subprocess.CalledProcessError(returncode, argv, stdout, stderr)
    return stdout


class Claude(Agent):
    """The claude-code harness (the ``claude`` CLI).

    ``projects`` is where claude keeps its per-cwd transcript folders (default
    ``~/.claude/projects``) — session summaries are read from there; tests point it
    at a scratch tree.
    """

    platform = 'claude'

    small_model = 'haiku'

    review_skill = 'code-review'

    restricted = _BYPASS_FLAGS

    def __init__(self, projects: Path | None = None) -> None:
        self.projects = projects

    def start(
        self,
        cwd: Path,
        name: str,
        prompt: str | None = None,
        extra: Sequence[str] = (),
        dangerous: bool = False,
        *,
        model: str | None = None,
        context: Path | None = None,
        memory: Path | None = None,
        opening: str | None = None,
    ) -> str | None:
        """Run a claude session named ``name``, with cwd set to ``cwd``.

        Runs interactively in the foreground unless ``prompt`` is given, in which case
        it daemonizes (``claude --bg``) to work on the prompt autonomously. ``model``
        rides as ``--model``. ``extra`` is passed straight through to ``claude`` (e.g.
        ``--dangerously-skip-permissions``). ``dangerous`` makes bypass-permissions mode
        reachable (see ``_session_args``).

        A foreground launch is given its id rather than asked for it: chimera mints a
        uuid and passes ``--session-id``, which claude honours across its environment,
        its hook payloads and the transcript filename alike. ``--bg`` refuses that flag
        ("``--bg`` manages the session id") and only prints a *short* id, so a background
        launch answers ``None`` — the full id arrives later, from the session's own
        SessionStart hook. Never the short form: it isn't resumable.

        ``memory`` rides as an ``autoMemoryDirectory`` setting (see :data:`MEMORY_SETTING`).
        ``opening`` is claude's positional prompt *without* ``--bg``: documented as an
        interactive session's first message (``claude "query"``), so the session starts
        working in the foreground and keeps its supplied id.
        """
        if prompt is not None and opening is not None:
            raise ValueError('a session takes a prompt or an opening, not both')
        supplied = None if prompt is not None else str(uuid4())
        lead = ['--name', name] if supplied is None else ['--session-id', supplied, '--name', name]
        args = _session_args(lead, prompt, extra, dangerous, model, context, memory, opening)
        self._launch(cwd, args)
        return supplied

    def resume(
        self,
        cwd: Path,
        name: str,
        prompt: str | None = None,
        extra: Sequence[str] = (),
        dangerous: bool = False,
        *,
        id: str,
        model: str | None = None,
        context: Path | None = None,
        memory: Path | None = None,
    ) -> str | None:
        """
        Resume claude session ``id``, with cwd set to ``cwd``.

        ``id`` is the session's full UUID — ``--resume``'s documented argument — and
        ``--name`` re-asserts the canonical label exactly as :meth:`start` set it, so a
        rename in claude's own UI neither orphans the session nor survives the resume.
        ``--resume <name>`` is never built: claude's name-to-session DWIM, given a name
        it doesn't know, opens its interactive session picker — and does so under
        ``--bg`` too, where a headless job then blocks on it indefinitely with no
        SessionStart ever firing (observed 2026-09-08; agent-docs/sessions.md, *Resuming*).
        The cwd is the key —
        claude has no ``--cwd``, so setting it here is what lets a dead session be
        revived in its worktree from anywhere. Interactive foreground by default; with
        ``prompt`` it resumes in the background (``--bg``) to keep working. Returns the
        ``id`` it resumed by — a resume adds no new identity. ``memory`` is re-asserted
        exactly as :meth:`start` set it — settings are read afresh on every launch, so a
        revival without it would fall back to the repo-keyed default and lose the seat's notes.
        """
        args = _session_args(
            ['--resume', id, '--name', name], prompt, extra, dangerous, model, context, memory
        )
        self._launch(cwd, args)
        return id

    def run(
        self,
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
        """Run a one-shot headless claude session in ``cwd``; return its result text.

        ``claude -p --output-format json`` with the same model/context lead as a live
        session (``--append-system-prompt-file`` works in print mode too — verified
        against the live CLI), ``input`` piped to stdin (print mode reads it to EOF, so it
        is never left to inherit ours). ``tools`` maps to claude's own grammar (see
        :func:`_tool_args`). The JSON envelope's ``result`` is returned, its session id /
        cost / duration landing on an ``agent: run`` log line — the pointer back to the
        run's transcript — with ``name`` bound as ``run``, not ``session``: a chore's label
        is no session's address. A failure's reason is the envelope's own ``result`` when
        there is one (json mode reports there), else stderr's last line. Unless ``strict``, an envelope that doesn't parse degrades to raw
        stdout (logged) rather than failing a run that already happened. A binary that
        won't start, a non-zero exit, an envelope flagged ``is_error``, an exceeded
        ``timeout`` or a set ``cancel`` (the process is stopped, see :func:`_stop`) raises
        :class:`RunError`, after an ``agent: run failed`` WARNING —
        whether a failure needs attention is the caller's call, not the adapter's.
        """
        _refuse_reopening(tools, extra)
        argv = ['claude', *_print_args(extra, model, context, tools), *extra, prompt]
        failed = logger.bind(run=name, cwd=str(cwd))
        stdout = _headless(argv, cwd, name, input, timeout, cancel)
        try:
            envelope = json.loads(stdout)
            text = str(envelope['result'])
        except (json.JSONDecodeError, TypeError, KeyError):
            if strict:
                failed.bind(stdout=_tail(stdout)).warning('agent: run failed')
                raise RunError('claude answered without a result envelope') from None
            logger.bind(run=name).warning('agent: run envelope did not parse, raw stdout')
            return stdout
        if envelope.get('is_error'):
            failed.bind(result=_tail(text)).warning('agent: run failed')
            raise RunError(text.strip() or 'claude reported an error')
        logger.bind(
            run=name,
            session_id=envelope.get('session_id'),
            cost_usd=envelope.get('total_cost_usd'),
            duration_ms=envelope.get('duration_ms'),
        ).info('agent: run')
        return text

    def review_command(self, target: str) -> str:
        """
        ``/code-review high <target>``: the skill takes its effort level first, then the PR.
        """
        return f'/{self.review_skill} high {target}'

    def skills(self, cwd: Path) -> frozenset[str]:
        """
        The names claude answers an SDK ``initialize`` request with (:data:`SKILLS_REQUEST`).

        Fed on stdin, then EOF, to a print-mode run reading stream-json input: claude
        answers the control request, finds no user message, and exits 0 — no model turn
        was ever possible (observed 2.1.346; see ``agent-docs/sessions.md``). The version
        it reports lands on the ``agent: skills`` line, so a doctor run records which build
        it vouched for. A failed run raises as :meth:`run` does; an error response, or no
        response at all, raises too.
        """
        argv = ['claude', *_SKILLS_ARGS]
        stdout = _headless(argv, cwd, 'skills', SKILLS_REQUEST, _SKILLS_TIMEOUT, None)
        for line in stdout.split('\n'):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get('type') != 'control_response':
                continue
            answer = event.get('response') or {}
            if answer.get('subtype') != 'success':
                reason = answer.get('error') or 'no reason given'
                raise RunError(f'claude would not list its skills: {reason}')
            listed = answer['response']
            names = frozenset(str(command['name']) for command in listed['commands'])
            logger.bind(version=listed.get('claude_code_version'), count=len(names)).info(
                'agent: skills'
            )
            return names
        raise RunError('claude answered without listing its skills')

    def displaces_memory(self, extra: Sequence[str]) -> bool:
        """
        Whether a passthrough ``--settings`` (either spelling) would displace seat memory.

        The same test :func:`_settings_args` applies at launch, exposed so a ``--dry``
        preview can say what the launch would do instead of guessing.
        """
        return _passes(extra, SETTINGS_FLAG)

    def session_id_from_env(self) -> str | None:
        """``$CLAUDE_CODE_SESSION_ID`` — claude stamps it into every process it spawns.

        Present and fresh in all five ways a session starts (foreground, born-background,
        bridge, resume, and the non-conversation firings), which makes it the reliable
        channel *from inside* a session. It is nonetheless not among the variables the
        hooks documentation guarantees, so :meth:`identity` never leans on it alone.
        """
        return os.environ.get(SESSION_ID_VAR) or None

    def owner(self, process: psutil.Process) -> str | None:
        """
        The session whose command ``process`` is: ``$CLAUDE_CODE_SESSION_ID`` in its
        environment, else the session directory of a task file it has open.

        Both survive the process being orphaned, and both are inherited by whatever the
        command starts. The environment comes first because claude stamps it directly, but
        it is unreadable for a ``/bin`` binary on macOS, where the task file — a background
        command's stdout — still answers. A process that has gone, or that we can't read,
        claims nothing. Observed 2.1.346; see ``agent-docs/sessions.md``, *Background
        commands outlive their session*.
        """
        try:
            if id := process.environ().get(SESSION_ID_VAR):
                return id
            files = process.open_files()
        except psutil.Error:
            return None
        return next((match['id'] for f in files if (match := TASK_OUTPUT.search(f.path))), None)

    def wrapper(self, process: psutil.Process) -> bool:
        """
        Whether ``process`` is the shell claude runs a Bash command in: ``<shell> -c`` whose
        script sources a shell snapshot first.
        """
        try:
            argv = process.cmdline()
        except psutil.Error:
            return False
        return len(argv) >= 3 and argv[1] == '-c' and SNAPSHOT_DIR in argv[2]

    def identity(self, payload: Mapping[str, object], env: Mapping[str, str]) -> str:
        """The session id a SessionStart payload names: its transcript's filename stem.

        Four ids are in play and they are not equally trustworthy. The **transcript stem**
        is documented *and* definitionally the resumable id — claude finds a session by
        its transcript file — so it anchors. The payload's ``session_id`` is the
        documented identity channel but has been seen to diverge on a background job
        (2.1.212, chimera issue #41); ``$CLAUDE_CODE_SESSION_ID`` is empirically reliable
        but undocumented; ``$CLAUDE_ENV_FILE``'s parent directory names the session too,
        and is undocumented twice over (see :data:`ENV_FILE_VAR`). Each is cross-checked
        against the anchor and any disagreement is logged loudly, because a harness
        changing which id is authoritative must never pass silently. The anchor still
        wins: picking a different one on the strength of a disagreement would be guessing.

        Witnesses corroborate; they never carry the answer. One that is absent — as the
        env file is everywhere but SessionStart — costs nothing and says nothing, which is
        what lets an undocumented channel be used here at all without being built upon.
        """
        stem = Path(str(payload.get('transcript_path') or '')).stem
        if not stem:  # no transcript to anchor on — the payload's own id is all there is
            return str(payload.get('session_id') or '')
        for source, other in (
            ('payload', payload.get('session_id')),
            ('env', self.session_id_from_env()),
            ('env-file', _env_file_id(env)),
        ):
            if other and str(other) != stem:
                logger.bind(transcript_stem=stem, source=source, id=str(other)).warning(
                    'agent: session id disagrees with its transcript, anchoring on the transcript'
                )
        return stem

    def addressable(self, payload: Mapping[str, object], env: Mapping[str, str]) -> bool:
        """Whether this start event is a conversation, not a draft or a one-shot run.

        Two signals, either of which disqualifies: an ``agent_type`` on the payload (the
        ``claude agents`` browser pre-spawns a draft carrying one, as any subagent does),
        and the print-mode entrypoint (:data:`PRINT_ENTRYPOINT`) that chimera's own
        description writers and errands run under. Both absent keeps the address — see
        :meth:`Agent.addressable` for why this fails open.
        """
        return payload.get('agent_type') is None and env.get(ENTRYPOINT_VAR) != PRINT_ENTRYPOINT

    def lifecycle(self, payload: Mapping[str, object]) -> str:
        """``startup``/``resume``/``branched`` from the payload's ``source``.

        ``fork`` is claude's word for backgrounding a running session, which mints an
        entirely new id — no id survives a bridge — so it maps to ``branched``: the
        session is new, but its address is inherited rather than launched.

        ``clear`` and ``compact`` are the same session continuing with its conversation
        wiped or condensed, so they answer ``resume``: the row already exists, and — the
        part that bit — nothing new should be *claimed*. Passing claude's own word
        through instead put them down the cold-start path, where a ``/compact`` could
        consume the launch record meant for a session genuinely starting in that
        directory, leaving the real one unaddressed. Both are observed: a real archive
        holds four ``compact`` events.

        Anything unrecognised is treated as a cold start, which is the safe direction: a
        launch that goes unclaimed costs an address, where a claim taken by the wrong
        session costs someone else's mail.
        """
        source = str(payload.get('source') or STARTUP)
        if source == FORK_SOURCE:
            return BRANCHED
        return RESUME if source in CONTINUING_SOURCES else source if source in KNOWN else STARTUP

    def sessions(self) -> list[AgentSession]:
        """Every checked claude session, enriched with a one-line summary.

        Checked, not merely live: stale entries ride along marked, never dropped.
        The summary is the session's title or last prompt (see :func:`session_summary`),
        read from its transcript under ``projects``.
        """
        return [self._enriched(session) for session in self.checked()]

    def available(self) -> bool:
        """Whether the ``claude`` binary is on the PATH to be asked."""
        return shutil.which('claude') is not None

    def reported(self, cwd: Path | None = None) -> list[AgentSession]:
        """What claude's own registry (``claude agents --json``) claims is live.

        One piece of claude-registry knowledge applies here rather than in the shared
        ``checked()``: after a session dies, the registry can briefly keep a *degraded*
        entry with pid and status stripped. Such an entry isn't "a session with no pid
        to claim" — it's a remnant, so it's marked stale (and logged) at the source.

        A machine with no ``claude`` binary at all answers with no sessions — nothing
        the harness runs can be live there — so every liveness consumer (worktree rm,
        the launch guards, the listers) keeps working; a present-but-failing ``claude``
        still raises. Logged (once — see :func:`_warn_missing_binary`), never silent.
        """
        scope = ('--cwd', str(cwd)) if cwd is not None else ()
        try:
            result = subprocess.run(
                ['claude', 'agents', '--json', *scope],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError:
            _warn_missing_binary()
            return []
        claims: list[AgentSession] = []
        for raw in json.loads(result.stdout):
            session = _parse(raw)
            if session.pid is None:
                logger.bind(session=raw).warning('agent: session has no pid, treating as stale')
                session = replace(session, stale='no pid in the registry entry (degraded remnant)')
            claims.append(session)
        return claims

    def stop(self, session: AgentSession, timeout: float = 10.0) -> None:
        """Stop ``session`` for good.

        A background (``--bg``) session runs under claude's own supervisor, which
        respawns a bare SIGTERM as a crash — a fresh pid picks up the same job within
        seconds, so the session is never actually stopped, only briefly interrupted,
        and the ``claude agents`` bridge is left with a row pointing at a pid that's
        gone (clicking it reports "session ended", but the job itself keeps running).
        Verified live against ``claude`` 2.1.212: a SIGTERM'd ``--bg`` job respawns
        under a new pid within ~5s, while ``claude stop <id>`` cleanly kills both the
        worker and its supervisor and marks the job ``stopped`` (resumable later via
        ``claude attach``). So a background session is stopped through claude's own
        ``stop`` subcommand — keyed by :attr:`AgentSession.short`, the job id ``claude
        stop`` expects (the full ``sessionId`` UUID is *not* accepted). An interactive
        session has no such supervisor and stops cleanly on a plain SIGTERM, so it
        keeps the base behaviour.
        """
        if session.kind != 'background':
            super().stop(session, timeout)
            return
        result = subprocess.run(['claude', 'stop', session.short], capture_output=True, text=True)
        if result.returncode != 0:
            raise UserError(
                f'{session.name} (job {session.short}): `claude stop` failed: '
                f'{result.stderr.strip() or result.stdout.strip()}'
            )
        logger.bind(session=session.name, id=session.short).info('agent stop')

    def _enriched(self, session: AgentSession) -> AgentSession:
        if session.cwd == Path('.'):  # registry entry had no cwd — no transcript folder to read
            return session
        summary = session_summary(str(session.cwd), session.name, self.projects)
        return replace(session, summary=summary)

    def _launch(self, cwd: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        """Run ``claude <args>`` in ``cwd``.

        Spawned through :class:`~subprocess.Popen` rather than ``subprocess.run`` so
        the launch is on record *while the session runs*, not once it exits: a
        foreground session blocks here for as long as the human keeps talking to it,
        which is exactly the window someone debugging it needs the ``agent: launched``
        line for. Stdio is inherited either way, and the wait-and-check that follows
        reproduces ``run(check=True)`` exactly.
        """
        if not cwd.is_dir():
            raise FileNotFoundError(cwd)
        argv = ['claude', *args]
        process = subprocess.Popen(argv, cwd=cwd)
        logger.bind(
            pid=process.pid,
            create_time=process_create_time(process.pid),
            cwd=str(cwd),
            argv=argv,
        ).info('agent: launched')
        returncode = process.wait()
        if returncode:
            raise subprocess.CalledProcessError(returncode, argv)
        return subprocess.CompletedProcess(argv, returncode)


def _headless(
    argv: Sequence[str],
    cwd: Path,
    name: str,
    input: str,
    timeout: float | None,
    cancel: Event | None,
) -> str:
    """
    :func:`_output`, with every way a headless run can fail logged and raised as
    :class:`RunError` — the harness's own last word as the reason.
    """
    failed = logger.bind(run=name, cwd=str(cwd))
    try:
        return _output(argv, cwd, input, timeout, cancel)
    except _Cancelled:
        failed.bind(cancelled=True).warning('agent: run failed')
        raise RunError('claude run was cancelled') from None
    except subprocess.CalledProcessError as error:
        stderr = _tail(error.stderr)
        failed.bind(returncode=error.returncode, stderr=stderr, stdout=_tail(error.stdout)).warning(
            'agent: run failed'
        )
        reason = _envelope_result(error.stdout) or stderr.rsplit('\n', 1)[-1].strip()
        raise RunError(reason or f'claude exited {error.returncode}') from error
    except subprocess.TimeoutExpired as error:
        failed.bind(timeout=timeout).warning('agent: run failed')
        raise RunError(f'claude did not finish within {timeout:g}s') from error
    except OSError as error:
        failed.bind(error=str(error)).warning('agent: run failed')
        raise RunError(f'claude could not be run: {error}') from error


@cache
def _warn_missing_binary() -> None:
    """
    Land the claude-binary-missing WARNING, once per process.

    A claude-less machine legitimately answers every liveness question with "no
    sessions" — but the same symptom is what a broken PATH looks like on a machine
    that *does* have claude, so it's a WARNING (degraded but continuing), not
    silence. Cached because liveness checks fan out (a sweep asks per worktree):
    one line per run carries the triage signal; one per call would be spew.
    """
    logger.warning('agent: claude binary not found, reporting no sessions')


def _envelope_result(stdout: str | None) -> str:
    """
    A failed run's own account of itself: the ``result`` of the JSON envelope on its
    stdout, where json output mode reports errors; '' when there is none to read.
    """
    try:
        return str(json.loads(stdout or '')['result']).strip()
    except (json.JSONDecodeError, TypeError, KeyError):
        return ''


def _tail(stderr: str | None, limit: int = 4000) -> str:
    """The end of a captured stderr — where the error usually lands — trimmed for the log."""
    return (stderr or '').strip()[-limit:]


def _parse(raw: dict[str, object]) -> AgentSession:
    """A registry record as a :class:`AgentSession` (summary left for listing enrichment)."""
    # Prefer the full sessionId (the transcript-filename UUID) over `id`, claude's
    # short handle — the short form is that UUID's own leading block anyway.
    id = str(raw.get('sessionId') or raw.get('id') or '?')
    name = str(raw.get('name') or id)
    started = raw.get('startedAt')
    return AgentSession(
        id=id,
        name=name,
        status=str(raw.get('status') or raw.get('state') or '?'),
        cwd=Path(str(raw.get('cwd') or '')),
        summary=None,
        pid=pid if isinstance(pid := raw.get('pid'), int) else None,
        kind=str(kind) if (kind := raw.get('kind')) else None,
        started=datetime.fromtimestamp(started / 1000)
        if isinstance(started, int | float)
        else None,
    )


# Transcript metadata records Claude resolves a session label from, mapping each
# record `type` to the field carrying its value — highest precedence first.
TITLES = {'custom-title': 'customTitle', 'ai-title': 'aiTitle', 'last-prompt': 'lastPrompt'}


def session_summary(cwd: str, name: str, projects: Path | None = None) -> str | None:
    """A one-line summary of the live session in ``cwd``: its title or last prompt.

    Claude stores each session's transcript under a per-cwd folder of ``projects``
    (``~/.claude/projects`` by default). The live session's reported id rarely names
    its transcript (background agents resume under fresh ids), so we read the newest
    transcript in that folder — the one currently being appended to — and mirror
    Claude's own precedence: a user-set title, then an AI-generated topic, then the
    last prompt. Anything equal to ``name`` is skipped — Claude persists ``--name``
    as a title, so it would merely echo what we already show. ``None`` when nothing
    distinct remains.
    """
    projects = projects if projects is not None else Path.home() / '.claude' / 'projects'
    folder = projects / re.sub(r'[^a-zA-Z0-9]', '-', cwd)
    transcripts = sorted(folder.glob('*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True)
    latest: dict[str, str] = {}
    skipped = 0
    # split on \n only: a record's text may hold U+2028/U+2029, which splitlines() tears at
    for line in reversed(transcripts[0].read_text().split('\n')) if transcripts else ():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            record = None  # the live session may still be writing this line
        if not isinstance(record, dict):
            skipped += 1
            continue
        field = TITLES.get(str(record.get('type')))
        value = record.get(field) if field else None  # a typed record may omit its value
        if field and value and field not in latest:  # reversed, so first seen is the file's latest
            latest[field] = ' '.join(str(value).split())
            if len(latest) == len(TITLES):
                break
    if skipped:
        logger.bind(transcript=str(transcripts[0]), skipped=skipped).warning(
            'agent: skipped unreadable transcript lines'
        )
    return next((latest[f] for f in TITLES.values() if f in latest and latest[f] != name), None)


def _lead_args(extra: Sequence[str], model: str | None, context: Path | None) -> list[str]:
    """The ``--model``/``--append-system-prompt-file`` lead shared by session and print argv.

    ``model`` rides as ``--model`` — unless ``extra`` already carries one, in either
    spelling, so an explicit ``-- --model X`` or ``-- --model=X`` passthrough always
    beats the resolved spec. ``context`` rides as ``--append-system-prompt-file``,
    injecting the rendered launch context before turn 1 with the repo left untouched.
    """
    lead: list[str] = []
    if model is not None and not _passes(extra, '--model'):
        lead += ['--model', model]
    if context is not None:
        lead += ['--append-system-prompt-file', str(context)]
    return lead


def _session_args(
    lead: list[str],
    prompt: str | None,
    extra: Sequence[str],
    dangerous: bool,
    model: str | None = None,
    context: Path | None = None,
    memory: Path | None = None,
    opening: str | None = None,
) -> list[str]:
    """
    The claude argv tail: ``--bg`` when backgrounding, the lead, settings, passthrough, then prompt.

    ``opening`` takes the prompt's place in a foreground session (see :meth:`Claude.start`).

    The model/context lead is :func:`_lead_args`; the seat memory settings token that
    precedes the passthrough is :func:`_settings_args`.

    With ``dangerous`` the session also gets ``--allow-dangerously-skip-permissions`` (unless
    ``extra`` already asks for bypass) so bypass-permissions mode is reachable with shift-tab.
    It's opt-in: enabling bypass *displaces* auto-accept from claude's shift-tab cycle, so the
    everyday default keeps auto-accept and only an explicit request pays that cost. A ``--bg``
    session is an attachable fork, not headless — you cycle after attaching — and the mode's
    availability is decided at *its* launch, so the flag has to ride the background launch too.
    The flag only enables the mode; the autonomous run keeps its resolved mode.
    """
    lead = [*lead, *_lead_args(extra, model, context), *_settings_args(memory, extra)]
    allow = (ALLOW_BYPASS,) if dangerous and not _BYPASS_FLAGS.intersection(extra) else ()
    if prompt is not None:
        return ['--bg', *lead, *extra, *allow, prompt]
    return [*lead, *extra, *allow, *([] if opening is None else [opening])]


def _passes(extra: Sequence[str], flag: str) -> bool:
    """
    Whether the passthrough carries ``flag``, in either spelling (``--x v`` or ``--x=v``).
    """
    return any(arg == flag or arg.startswith(f'{flag}=') for arg in extra)


def _settings_args(memory: Path | None, extra: Sequence[str]) -> list[str]:
    """
    The ``--settings`` token carrying the seat's memory dir; nothing without one.

    Emitted *before* the passthrough, because a later ``--settings`` replaces an earlier
    one wholesale (verified on 2.1.278, no merging): a caller's own ``--settings`` wins,
    and the seat's memory is displaced — logged as a WARNING, since the session then
    falls back to the harness's repository-keyed default. Folding the seat dir into the
    caller's settings was rejected: it meant reading their settings file and inlining it
    (an ``env`` block, an ``apiKeyHelper``) into argv, visible in ``ps`` and written into
    the ``agent: launched`` log line.
    """
    if memory is None:
        return []
    if _passes(extra, SETTINGS_FLAG):
        logger.bind(memory=str(memory)).warning(
            'agent: seat memory displaced by passthrough --settings'
        )
        return []
    return [SETTINGS_FLAG, json.dumps({MEMORY_SETTING: str(memory)})]


def _print_args(
    extra: Sequence[str], model: str | None, context: Path | None, tools: Tools
) -> list[str]:
    """
    The print-mode argv lead for :meth:`Claude.run`: no ``--bg``, no ``--name``.
    """
    return ['-p', '--output-format', 'json', *_lead_args(extra, model, context), *_tool_args(tools)]


_WALLED = ('--strict-mcp-config', '--permission-mode=dontAsk', '--setting-sources=user')

# passthrough spellings that would reopen a walled run: claude takes the last value given
_WALL_OPTIONS = (
    '--tools',
    '--allowedTools',
    '--allowed-tools',
    '--disallowedTools',
    '--disallowed-tools',
    '--permission-mode',
    '--mcp-config',
    '--strict-mcp-config',
    '--setting-sources',
    '--settings',
    *_BYPASS_FLAGS,
)


def _refuse_reopening(tools: Tools, extra: Sequence[str]) -> None:
    """
    Refuse passthrough that would reopen ``tools``' wall: later options win in claude's
    parser, so ``-- --permission-mode=bypassPermissions`` would quietly undo it.
    """
    if tools is Tools.DEFAULT:
        return
    for arg in extra:
        if (option := arg.partition('=')[0]) in _WALL_OPTIONS:
            raise UserError(f'{option}: not available on a {tools} run, which walls its tools')


def _tool_args(tools: Tools) -> list[str]:
    """
    :class:`~chimera.agents.Tools` in claude's grammar: no tools at all, the
    :data:`READONLY_TOOLS` wall, or nothing (claude's default).

    ``--tools`` names the *built-in* set (empty: none) and ``--allowedTools`` only
    auto-approves, so neither is a wall alone: both walls also drop every MCP server
    (``--strict-mcp-config`` with no ``--mcp-config``), pin ``dontAsk`` — which denies
    whatever isn't pre-approved, so an ``auto`` default mode approves nothing — and load
    only *user* settings, so the repo a run lands in can't pre-approve itself (a checked-in
    ``Bash(*)``). The user's own allow rules still count: one admitting general Bash (e.g.
    ``Bash(git :*)``, which admits ``git push``) passes a read-only run too — a residual
    only the user can close. A walled run refuses ``extra`` naming any of
    :data:`_WALL_OPTIONS` (see :func:`_refuse_reopening`). Always
    the single-token ``=`` form — claude parses these options as variadic, and the
    two-token spelling would swallow the trailing prompt positional (all verified against
    the live CLI, including the run still reading stdin).
    """
    match tools:
        case Tools.NONE:
            return ['--tools=', *_WALLED]
        case Tools.READONLY:
            return [
                '--tools=Read,Grep,Glob,Bash',
                f'--allowedTools={",".join(READONLY_TOOLS)}',
                *_WALLED,
            ]
        case Tools.DEFAULT:
            return []
