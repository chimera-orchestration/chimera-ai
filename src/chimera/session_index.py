"""
The machine's session index, asked softly whether it still holds a lost session's history.

A harness's retention deletes old transcripts, and with them the only thing a resume can
revive from. Some machines run an index that copied those sessions out first — agentsview
today — and a replacement agent can read their history back from it. Whether it can
decides what ``ch agent resume`` does (see ``chimera.commands.agent.resume_target``), so
chimera asks; but the index is nobody's dependency. Never imported, never in
``pyproject.toml``: its CLI is looked for on the PATH and asked about each session with a
short timeout, and anything short of a clear yes — no binary, a non-zero exit, a hang,
output that doesn't parse — is a no. It costs a subprocess per session, never a model turn.

Everything that knows which index this is lives here, so swapping it for another is this
module and nothing else.
"""

import json
import shutil
import subprocess
from collections.abc import Sequence

from loguru import logger

BINARY = 'agentsview'
"""
The index's CLI, as found on the PATH.
"""

NAME = 'agentsview'
"""
What the index is called in a replacement's brief.
"""

HOW = (
    'its MCP tools, or `agentsview session get <id> --json` and '
    '`agentsview session messages <id> --json`'
)
"""
How a replacement reads a session's history back out of the index.
"""

TIMEOUT = 5.0
"""
Seconds one session's lookup may take. An index that hangs must not hang a resume: it
answers no, and the resume goes on as though there were no index at all.
"""


def indexed(native_ids: Sequence[str]) -> frozenset[str] | None:
    """
    The sessions among ``native_ids`` the index still holds; ``None`` when there is no index.

    ``None`` and empty are different answers on purpose — "nothing to ask" and "asked, it
    has none of them" — so a ``--dry`` can say which. Each id is asked about on its own;
    any one that fails to answer cleanly is simply not held, and is logged as such.
    """
    if shutil.which(BINARY) is None:
        logger.bind(index=BINARY).info('session index: none on this machine')
        return None
    found = frozenset(native_id for native_id in native_ids if _holds(native_id))
    logger.bind(
        index=BINARY,
        asked=list(native_ids),
        found=[native_id for native_id in native_ids if native_id in found],
    ).info('session index: probed')
    return found


def _holds(native_id: str) -> bool:
    """
    Whether the index answers for ``native_id`` with a session that is that one.

    A bare id may come back canonical — prefixed by its agent (``claude:<id>``), since the
    index retries bare ids with known prefixes — so the answer need only end with it.
    """
    try:
        done = subprocess.run(
            [BINARY, 'session', 'get', native_id, '--json'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.bind(index=BINARY, native_id=native_id, error=repr(error)).warning(
            'session index: no answer'
        )
        return False
    if done.returncode != 0:
        return False
    try:
        payload = json.loads(done.stdout)
    except ValueError:
        return False
    found = payload.get('id') if isinstance(payload, dict) else None
    return isinstance(found, str) and found.endswith(native_id)
