# Sessions: what harnesses actually do

**Read this before touching** session identity, liveness, the archive, hooks, occupancy,
`agent start`/`resume`/`stop`, or adding a harness adapter. It records behaviour that is
expensive to re-derive and easy to guess wrong — every claim below cost a live experiment.

Findings are **version-stamped**. A defence built on one is removed only when the mechanism
needing it is gone — never because a later version stopped exhibiting the symptom. Absence
of a bug in one run is not evidence of a fix.

## Noticing when the harness changes under us

Most of what follows is *observed*, not promised (see *What is actually documented*), so it
will drift. Detection must be free and automatic — no one will remember to re-run probes:

- **Record the harness version on every session** (`AI_AGENT` carries it:
  `claude-code_2-1-220_agent`). "Which versions have we seen?" then becomes a query, and a
  session recorded under a version this doc has never validated is itself the alarm.
- **Assert the invariants passively.** A doctor check re-validates recorded sessions against
  the claims here — transcript stem matches `native_id`, payload id matches env id, a `fork`
  event has a plausible parent. Costs a SQL read, no model turn, and fires the moment any
  session behaves differently.
- **Surface unmodeled payload keys** (already live — `capture.unmodeled`): if claude starts
  sending a parent id, a bridge id, or anything else new, it lands in the log without a code
  change.
- **Cheap capability probes**: `claude --help` still offering `--session-id` is a free grep;
  behaviours needing a real session (does `--bg` still refuse it?) are re-run by hand and the
  result stamped here with its version. Doctor's `review-skill` check is one that runs on
  its own: it asks the harness which skills it ships (*Listing skills without a model turn*,
  below) and fails when the one `ch review` runs is gone.

## Claude Code (observed 2.1.212–2.1.278)

### The five ways a session starts

| mode | how | `source` |
|---|---|---|
| foreground | `claude` | `startup` |
| born-background | `claude --bg "prompt"` (a prompt is what triggers `--bg`) | `startup` |
| bridge | backgrounding a running foreground session | `fork` |
| resume | `claude --resume <id>` | `resume` |
| non-conversation | the `claude agents` browser, or one-shot `claude -p` | `startup` |

### …and two ways it fires without one

SessionStart is **not** only "a session started". It fires again for a session already
running, when its conversation is emptied or condensed — same process, same id, same
archive row:

| event | how | `source` | seen |
|---|---|---|---|
| compact | `/compact`, or claude compacting on its own | `compact` | 5 firings, 2026-07-16 → 2026-09-01, across three sessions |
| clear | `/clear` | `clear` | never in this archive; named by chimera's own pre-2.1 docstring, so treat as claimed, not observed |

**This is the trap.** An adapter that maps only `fork` and passes everything else through
hands `compact` to the cold-start path, where it claims a `PendingLaunch` — one meant for a
session genuinely starting in that directory, which then comes up unaddressed. Claude
compacts on its own schedule during long runs, so nothing unusual has to happen to hit it.

So the rule for `Agent.lifecycle` is that these answer **`resume`** — the session is
continuing, and a continuation claims nothing. And since the list will grow, an
*unrecognised* source must be treated as a cold start rather than passed through: an
unclaimed launch costs an address, while a claim taken by the wrong session costs someone
else's mail.

### Identity

- `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID` are present and fresh in the session's own
  environment *and* in its hooks, in all five modes. This is the reliable identity channel.
- The transcript is `~/.claude/projects/<slug>/<session-id>.jsonl` — the filename is the id.
- **`--session-id <uuid>` is honoured for foreground launches** (2.1.220): session env, hook
  payload and transcript name all take the supplied uuid. Re-launching on the same id works.
- **`--bg` refuses it**: `warning: --bg manages the session id; ignoring --session-id`. A
  born-bg id must be read back from stdout: `backgrounded · <short>`, where `<short>` is the
  first 8 chars of the uuid. It also prefixes `$CLAUDE_JOB_DIR`.
- A **bridge mints a brand-new id everywhere** (env, registry, transcript), matching
  `--fork-session`'s documented "create a new session ID". **No id survives a bridge.**
- The SessionStart payload's `session_id` has been seen to diverge from env/registry/job-dir
  on a background job (2.1.212, chimera issue #41). It did *not* diverge in 22 firings on
  2.1.220 — treat as latent, not fixed. Always cross-check payload id, transcript stem and env
  id; anchor on the **transcript stem** and log loudly on disagreement (see *What is actually
  documented* for why the stem, not the env id).
- `TERM_SESSION_ID` is **not** session identity: Terminal.app mints it per *tab* and zsh
  inherits it, so every session from that tab shares one value, and a daemon started from
  that tab hands the same value to unrelated sessions days later.

### Environment inheritance — exactly one hop

A process inherits its **actual OS parent's** environment, nothing more:

| session | OS parent | inherits launcher's env? |
|---|---|---|
| foreground | the launcher | **yes** |
| born-background | a daemon-pooled worker | **no** |
| bridged fork | a daemon-pooled worker | **no** |
| resume | whatever shell ran it | that shell's |

So an env var injected by a launcher (a role stamp, a tracking token) reaches a foreground
session only. Tracer-verified. `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID` and friends survive
everywhere because *claude* stamps them into every process it spawns, not the launcher.

**The pooled worker's env is the *daemon's*, which makes this a containment problem, not just
an injection one.** A `claude bg-spare` worker was started from the user's own shell, so it
carries that shell's `$CHIMERA_WORKSPACE` — whatever the launching process had set, or cleared.
Observed 2.1.220: sessions accidentally spawned by the *test suite* (cwds in pytest tempdirs,
`CHIMERA_WORKSPACE` deliberately unset) had hooks that resolved the user's **live** workspace and
wrote five junk rows into its `archive.db`. Clearing an env var in the launching process is
therefore not a defence against a stray session — nothing downstream of the spawn is. Only
refusing the spawn is (`tests/conftest.py`'s `_no_real_harness`).

**`$CLAUDE_ENV_FILE` works, and must still not be built on.** A SessionStart hook is handed
`~/.claude/session-env/<session-id>/sessionstart-hook-1.sh`; a line of `export FOO=bar`
written there **does** reach the session's shell environment. Verified 2.1.220 on both a
foreground session and its **fork**, each receiving its own fresh injection (the fork's hook
wrote its own file — timestamps `inj-180419` vs `inj-180437` matched the two SessionStart
firings exactly). It is set for **SessionStart only** — absent at SessionEnd, and absent
inside the session itself.

So it is the one known channel that can stamp env into bg and forked sessions, where a
launcher's overlay cannot reach. Nevertheless: it is **undocumented**, and the official hooks
page states the opposite — SessionStart hooks "cannot directly set environment variables for
the session", their only outputs being `additionalContext`, `initialUserMessage`,
`watchPaths`, `sessionTitle`, `reloadSkills`. Something undocumented *and* contradicted by the
docs can disappear without a deprecation. Use the archive row (documented surfaces only) as
the source of truth; this may be an optimisation on top, never the foundation under it.

**Its path is also a fourth witness to identity**, and that use survives the objection above.
The session id is the file's *parent directory*, so reading it corroborates the transcript
stem for free — and a witness that vanishes simply stops being consulted, where an injection
that vanishes breaks whatever depended on it. `Claude.identity` therefore folds it into the
same disagreement warning as the payload and env ids (`_env_file_id`), and only for the
observed `session-env/<id>/` layout: `Path('/tmp/x.sh').parent.name` is `tmp`, a
plausible-looking id that is nothing of the sort, and a false alarm would blunt the one
signal that means *the harness changed under us*.

### What is actually documented

The hooks page guarantees only these env vars to hook commands: `CLAUDE_PROJECT_DIR`,
`CLAUDE_PLUGIN_ROOT`, `CLAUDE_PLUGIN_DATA`, `CLAUDE_EFFORT`, `CLAUDE_CODE_REMOTE`,
`CLAUDE_CODE_BRIDGE_SESSION_ID` (Remote Control, 2.1.199+), `CLAUDE_PLUGIN_OPTION_<KEY>`.

**`CLAUDE_CODE_SESSION_ID` is not among them** — it is observed-reliable but unpromised, while
the *documented* identity channel (the payload's `session_id`) is the one that misbehaved in
#41. So: anchor on the payload's **`transcript_path` stem** — documented, and definitionally
the resumable id since claude locates a session by its transcript file — then cross-check
payload id, transcript stem and env id, and log loudly on any disagreement. Never silently
pick a winner among them.

### Processes

- A session's serving process is often a **pooled worker claimed after the session started**
  (one observed created a day into its session's life), and a SIGTERM'd bg job **respawns
  under a fresh pid** mid-life.
- Therefore: pid is not stable within a session, and "create-time is later than session start
  ⇒ stale" is **wrong** and will mark healthy sessions dead. Identify a process by the
  `(pid, create_time)` **pair** matching a pair captured earlier — never by inequality.
- Process ancestry does not reveal lineage: the serving process is a `bg-spare` pool worker;
  the `--fork-session --resume <parent>` argv lives on separate relauncher processes.

### Bridging (foreground → background)

- The parent is left **alive but conversationally frozen** — a *husk*. It stays
  registry-`busy` until its **TUI wrapper** exits. Husk windows observed: 96 s, 3 min, 36 min,
  ~35 h. (The 96 s run corroborates the model from two independent clocks: the shell reported
  `claude` running 1m55s, and the parent's SessionEnd landed 96 s after its fork — i.e. at
  wrapper exit, not at the bridge.)
- SessionEnd fires at **wrapper exit**, the same moment the registry drops the entry — so
  "archive says ended, registry says live" can never detect a husk.
- The only reliable husk marker is a **`fork` event in the same cwd within seconds of the
  parent going quiet** (44 s and 105 s observed).
- The fork payload **does not name its parent** — five keys only. It also omits `model`.
- A fork **copies the parent's transcript**; the parent's file is left a pre-bridge stub.
  Exact lineage is recoverable from transcript-prefix overlap (agentsview's job, not ours).

### Resuming

- `claude --resume <uuid>` revives a session by its transcript. `--resume <name>` is a DWIM
  over the registry's mutable names, and when nothing matches — the name was renamed, or
  the session was never in this machine's registry — claude opens its **interactive
  Resume-session picker** (`No sessions match …` in `claude logs`). It does this under
  `--bg` too: the headless job sits in the picker indefinitely, `ch ls` shows it blocked,
  and no SessionStart ever fires, so nothing chimera holds can tell it from a session
  that is thinking. Observed 2026-09-08 reviving a goal whose transcript folder claude had
  pruned: the archive rightly answered nothing resumable, chimera fell back to by-name, and
  the job had to be stopped by hand. The build is unrecorded — precisely because no hook
  ever fired to stamp it (the machine ran 2.1.266 the next day).
- So chimera **never builds `--resume <name>`**: `Agent.resume` requires the id. A pruned
  transcript is claude's retention talking, not damage: the row stays, marked gone
  (`ch session show`).
- When **every** session at an address has lost its transcript (observed 2026-12-04: both
  of `unicode-error`'s), what resume does turns on whether their history survives
  elsewhere. `resume_target` returns a `Revival` whose `Case` says which:
  `resume` (a transcript survives — revive it), `recover` (all gone, but the machine's
  session index holds some), `lost` (all gone, nothing holds them) or `unseen` (nothing
  ever recorded). `UNASKED` — today `resume` and `recover` — is acted on unprompted; the
  rest refuse unless `--fresh`. That set is the dial, and is expected to move as cases come
  up. A replacement is a **cold start at the same address** (launch recorded, claimed by the
  start hook like any other) whose context appends a brief (`chimera.prime.replacement`):
  the lost sessions oldest first by id with their archived start/end, where to read them
  back (or re-derive from git), and a summary to leave in `knowledge/`.
- **A replacement given no prompt opens on a default first turn**
  (`chimera.prime.REPLACEMENT_OPENING`: recover, summarise, report, change nothing else
  until the user replies; `commands.agent.opening` decides). Observed 2026-12-15
  (`rename-identity`, case `recover`): launched bare, the brief sat in the system prompt
  with no turn to act on it, and the user saw an empty session, as if nothing had happened.
  The opening rides claude's positional prompt *without* `--bg` — documented as an
  interactive session's first message (`claude "query"`; usage `claude [options]
  [command] [prompt]` on 2.1.347) — so the launch stays a foreground cold start: uuid
  supplied by `--session-id`, launch recorded and claimed as before (the claim is by cwd
  and never reads the prompt). `--dry` prints it as `prompt: (default) …`. A caller's
  own prompt replaces it (and backgrounds the launch, as ever); a revival, and a fresh
  start replacing nothing, get none.
- The index is asked by `chimera.session_index.indexed` — agentsview today, and nothing
  else knows that. A **soft probe**: never imported, nothing in `pyproject.toml`;
  `agentsview` is looked for on the PATH and asked `session get <id> --json` with a 5s
  timeout per session. Observed v0.49.1: held → exit 0, a JSON object whose `id` is the
  session's; not held → exit 1, error JSON on stderr; a stale archive prints a warning to
  stderr either way. Anything short of a clean yes — no binary, non-zero, a hang,
  unparsable stdout — is a no. Deciding "gone" is a `Path.exists()` per row: no model turn.

### Non-conversation sessions

These register real SessionStart/SessionEnd hooks in ordinary directories and must never
hold an address, nor count as occupants:

- **`claude agents` browser** — running it spawns a session in whatever cwd it was started
  from (verified from `~`, which isn't even in the workspace). It self-identifies four ways:
  payload `agent_type: "claude"`, `AI_AGENT` ending `_harness` (a real session ends `_agent`),
  `CLAUDE_CODE_AGENT=claude`, and `BROWSER=true` (plus `COLUMNS`/`LINES` for its TUI). It
  always runs the *default* model, never the launched session's. It ends when you exit the
  browser.
  **Backgrounding drops you into this browser**, which is why these cluster around bridges —
  they are not caused by launching a session. On one occasion the browser's session registered
  one second *before* the fork it accompanied.
- **One-shot `claude -p`** — `CLAUDE_CODE_ENTRYPOINT=sdk-cli` (an interactive session gets
  `cli`). Chimera's own commit-message and PR-description writers and `ch errand` are these,
  so they fire inside project and worktree cwds routinely.

`chimera.commands.hook.capture.addressed()` already filters both — the verdict chimera
stores as **`addressable`**. It fails open (both signals
absent ⇒ treat as a conversation), because a real chat losing its mail is worse than a draft
gaining one.

### Stopping a one-shot `claude -p`

Observed 2.1.333, thirteen trials in a scratch workspace (2026-12-01), signalling 0.5–2.5s in:

| signal | exit | time to exit | SessionEnd | archive row |
|---|---|---|---|---|
| none | 0 | — | fires | closed |
| SIGTERM | 143 | 0.93–1.04s | fires | closed |
| SIGINT | 0 (partial stdout) | 1.09s | fires | closed |
| SIGKILL | -9 | 0.01s | never | left open (`status: startup`) |
| SIGINT, then SIGTERM 0–0.3s later | 0 | 1.04–1.22s | fires | closed |
| SIGTERM twice, 0.2s apart | 143 | 1.13s | fires | closed |

SessionStart had already fired when the signal came 0.5s after spawn, so even an early kill
leaves a row. Hence
`Claude.run` stops a run it no longer wants — cancelled, timed out, interrupted — with
SIGTERM and falls back to SIGKILL only after `_STOP_GRACE`. A second signal does not
force-quit it, so Ctrl-C (the terminal's SIGINT, then ours) still closes the session.

### Background commands outlive their session

Observed 2.1.346 on macOS (2026-12-14), from inside a session and with two throwaway
haiku sessions in a scratch directory:

- **Every Bash tool call gets its own process session.** claude spawns a wrapper,
  `/bin/zsh -c 'source ~/.claude/shell-snapshots/snapshot-zsh-<ts>-<rand>.sh … && eval
  '<command>' < /dev/null && pwd -P >| /tmp/claude-<rand>-cwd'`, as a `setsid` session
  leader (sid = pgid = its own pid, no controlling tty); the command runs inside it. So
  nothing a session runs shares the serving process's group or session, and no signal
  aimed at claude's group or terminal reaches it.
- **A background Bash command's stdout and stderr are a task file**:
  `$TMPDIR/claude-<uid>/<cwd-slug>/<session-id>/tasks/<task>.output`, inherited by
  everything the command starts. The serving claude process holds the same files open to
  read them. A **Monitor** command's stdout is a socket to claude instead.
- **claude stamps `CLAUDE_CODE_SESSION_ID` into each command's environment**, inherited
  by its descendants. On macOS a process's environment can't be read for platform
  binaries (`/bin/zsh`, `/bin/sleep`: psutil and `ps -E` both see it empty), so the
  wrapper and anything from `/bin` show no marker there. Python, `uv`, node and the like
  read fine. The open files are readable for every process of ours.
- **`claude stop <short>` on a `--bg` job left its background Bash command running**:
  the wrapper and its `sleep` were reparented to pid 1, still in their own session, cwd
  unchanged, stdout still on the task file. The job's Monitor command died with it. The
  registry dropped the job at once, so an orphan does *not* keep a stopped session
  listed as busy.
- **SIGTERM to a one-shot `claude -p` took its background command down with it.** Its
  own shutdown cleans up; the `--bg` stop path evidently skips that.
- **A running `claude -p` is in the registry** (`claude agents --json`, `kind:
  interactive`), so an errand's or a model chore's commands count as a live session's.
- **A process whose cwd is deleted still reports the old path** (psutil on macOS), so a
  straggler from a removed worktree is still recognisable by where it was.
- **The task file doesn't last.** claude deletes a session's `tasks/` dir in time, and
  psutil on macOS can't name an unlinked file (`open_files()` drops it; `lsof` still shows
  the old path). On this machine, the same day: four wrappers reparented to pid 1 since
  26 Nov–9 Dec, each a Monitor-style mail-polling loop (`while [ -z "$(ls <inbox>)" ];
  do sleep 20; done`), two in goal worktrees, none carrying a marker psutil could read.

**On Linux** (Ubuntu 24.04 container, psutil 7.2.2, 2026-12-15; no claude, so the process
table only): the same, except that a `/bin` binary's environment *is* readable, so the env
marker answers for a wrapper and its `sleep` and the task file is a second witness, not the
only one. A deleted cwd still reports the old path (psutil strips the kernel's
` (deleted)`), an unlinked task file is still dropped from `open_files()`, and with no
subreaper an orphan still goes to pid 1. A pid 1 that never reaps (a container run without
`--init`) leaves a killed orphan a zombie, which is why the reaper and the tests' `running`
count a zombie as exited.

The two orphaned `ch msg watch` processes behind this (14 Dec, cwds in the
`unicode-error` and `resume-lost-fallback` worktrees, ten days old) fit the stop path:
both agents had been stopped, and each watch was a background command.

So stopping a session must reap its processes itself, and it can only find them by
evidence that survives reparenting. `Claude.owner` reads it per process: the environment
id first, then a task file's session directory. `Claude.wrapper` recognises the wrapper
by its shell-snapshot argv, which lets chimera take a whole command session that
contains one marked process (a `sleep` under a marked wrapper, a marked `ch` under a
Monitor's wrapper) — never a session that might be a terminal's — and claim an unmarked
wrapper whose parent is pid 1 as a session that has ended. That last rule assumes orphans
go to pid 1, as macOS's launchd takes them; under a Linux subreaper they would go
unclaimed, which leaves them running rather than reaping the wrong thing. What chimera does with
that is in `agent-docs/workspace-layout.md`, *Worktrees*, under `ch agent stop`.

### What a hook can and cannot stop

`SessionStart` **cannot block** (documented): exit code 2 renders stderr to the user as a hook
error, Claude never sees it, and the session proceeds. It offers context injection only —
`additionalContext`, `initialUserMessage`, `watchPaths`, `sessionTitle`, `reloadSkills` — with
no `decision`, `permissionDecision` or `continue`. So a session that shouldn't have started
cannot be turned away at the hook; only whoever *launches* it can refuse, which is why chimera's
launcher-side guard carries the weight and the hook can only warn.

`UserPromptSubmit` **can** block ("blocks prompt processing and erases the prompt"), as can
`PreToolUse`, `Stop`, `PostToolBatch`, `PreCompact` and `ConfigChange` — recorded so the
asymmetry is on file, not as a suggestion.

### Auto memory (observed 2.1.278)

Claude's own cross-session notes (`MEMORY.md` plus topic files) live in
`~/.claude/projects/<slug>/memory/`, and the slug is derived from the **git repository**,
never the cwd: probed with a scratch repo, its root, a subdirectory and a *linked worktree*
all resolved to the main checkout's slug (this repo's goal worktrees write to
`-Users-cwithers-vcs-chimera-ai`); a directory outside any repo uses its own path. Documented
on the memory page, and the field case that started this: a workspace is one repo holding
every project dir, so `@@captain` (cwd `~/lycia`) and `chimera-ai@@manager` (cwd
`~/lycia/chimera-ai`) shared one slug, wrote the same memory file within minutes, and the
second plain write replaced the first (2026-09-22).

- **`autoMemoryDirectory` relocates it** — a documented settings key, honoured from
  `--settings`, which takes inline JSON as well as a file. So it rides the **argv**, which
  reaches a `--bg` session where a launcher's environment never does (verified: a `--bg`
  session wrote its redirected memory path back to a file). Claude creates the directory.
- **A relative value is silently ignored** — no warning, the default slug is used. Absolute only.
- **A bridge is unprobed.** A born-`--bg` session was verified to honour the token; a session
  *backgrounded from the foreground* is relaunched by claude's own `--fork-session --resume`
  relauncher, not from the parent's argv, so whether `autoMemoryDirectory` survives the fork is
  **claimed by neither side** — a fork that dropped it would write to the repo-keyed default and
  recreate the field case silently. Needs a live bridge and a version-stamped line here.
- **A later `--settings` replaces an earlier one wholesale.** No key-merge: a first
  `{autoMemoryDirectory}` followed by `{autoMemoryEnabled: true}` fell back to the default
  dir. Chimera's token therefore goes *before* the `--` passthrough, so a caller's own
  `--settings` wins outright and displaces seat memory (a WARNING at launch, a `memory:`
  line under `--dry`). Folding the seat dir into the caller's settings instead was
  rejected: it meant reading their settings file and inlining it — an `env` block, an
  `apiKeyHelper` — into argv, visible in `ps` and written into the `agent: launched` log
  line.
- `CLAUDE_CODE_PROJECT_DIR_NAME` beside `CLAUDE_CONFIG_DIR` (2.1.234+) renames the slug too,
  but both are environment — one hop, never a `--bg` session — and the config dir drags auth
  and settings along with it. Not used.
- A `-p` run has the memory statement in its prompt as well, so an errand *reads* the target
  repo's default memory. Left alone: its tool wall blocks the writes, and a per-errand
  directory would be an empty one per run.
- `--bare`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and `autoMemoryEnabled: false` each turn
  auto-memory off altogether.

### Lifecycle detail

- SessionEnd `reason` carries signal beyond `other`: a clean quit gives `prompt_input_exit`.
- Every launch is accompanied by more SessionStart firings than there are conversations —
  budget for it when reasoning about "how many sessions are in this directory".

### Waking an idle session

- **A background shell's exit starts a turn, and the delivery hook runs on it.** Observed
  once, 2.1.346 (2026-12-14): a backgrounded `sleep 3` finished, the session was re-invoked
  with a task notification, and `hook deliver` logged a frame for that session at the same
  second. So `ch msg wait`, run as a background shell, wakes a session and gets its mail
  injected. It delivers what it reports through the same `seen/` ledger, bodies printed,
  so a build where the hook doesn't run on that turn still shows the mail and can't make
  the next wait fire on it.
- **A Monitor is the wrong waiter.** Reported (not re-measured here): a Monitor expires
  after 30 minutes, so a quiet session spends a turn every half-hour re-arming it. Observed
  2026-12-14: two `ch msg watch` processes, reparented to pid 1, had run since 4–5 Dec in
  the worktrees of long-stopped agents, and a third was still running that day. Hence
  `msg watch` was removed, and `ch msg wait` exits once any process it was started under
  has gone. Its parent alone isn't enough: claude (2.1.347) runs a background command as
  `zsh -c …` under the session's worker, and that shell outlives a SIGKILLed worker.

### Listing skills without a model turn

Observed 2.1.346 (2026-12-14), probed by hand from a scratch directory:

- **The SDK's `initialize` control request answers it.** `claude -p --input-format
  stream-json --output-format stream-json --verbose`, fed one line,
  `{"type": "control_request", "request_id": "…", "request": {"subtype": "initialize"}}`,
  then EOF, writes a `control_response` whose `response.response.commands` lists every skill
  and slash command (`name`, `description`, `argumentHint`) beside `claude_code_version`,
  then exits 0 on its own after 0.4–0.6 s. No user message ever exists, so no turn can start,
  and no transcript is written: the cwd gets no folder under `~/.claude/projects`.
- **The `system`/`init` event is no use for this.** With stream-json input it is held back
  until the first user message: 20 s with stdin left open produced two hook events and no
  init. With a text prompt it does arrive, but only ahead of the model call the prompt starts.
- **`--bare` keeps the probe quiet and leaves it unable to reach a model.** It skips hooks, so
  no SessionStart or SessionEnd fires and the archive gets no row. It also never reads
  OAuth or the keychain, so with `ANTHROPIC_API_KEY` unset there were no credentials to call
  a model with, and `initialize` still answered. It lists built-ins only: 52–53 commands,
  where the same probe without `--bare` listed 137 (user skills, plugin skills and MCP
  prompts drop out). `code-review` is a built-in and appears both ways. `review` appears in
  neither, which is the rename this probe was written to catch.
- **`--disable-slash-commands` empties the list** (0 commands), so a session launched with it
  can run no review skill at all.

`Claude.skills` is the `--bare` probe, because the question doctor asks is whether the harness
still ships its reviewer, and that is a built-in. If a review skill ever comes from a plugin
or from the user, the probe has to drop `--bare`, and it then fires hooks on every run.

## What this means for chimera

**Identity comes from the launcher, but not from the environment.** A launcher records a
`PendingLaunch` (cwd, address, model) *before* it spawns, and the session's own start hook
claims it. This is uniform across both modes because neither lets a launcher write a complete
row afterwards: a foreground launch blocks until the session exits, and `--bg` is refused the
chance to choose an id at all. `--session-id` is still passed foreground — it makes the id
chimera chose the one claude uses everywhere — but nothing depends on it.

A claim is **consumed**, so two sessions starting in one directory can't both take an address;
the second stays unaddressed, which is the safe way to be wrong. An unclaimed record **expires**
(`LAUNCH_WINDOW`, 2 min): a launch that never produced a session would otherwise lie in wait to
hand its address to whatever started there next.

**Location is not identity.** cwd survives every transition, which makes it the right source
for *axes* (workspace/project/goal/actor), but never for granting an address. The axes and the
address are separate columns for exactly this reason. A raw `claude` in a goal worktree gets
the axes and no address: no mail, no board slot, no resume handle — and **no fence**, because
role and scope are read off the address and nothing else.

That is deliberate: a fence granted by location would be entitlement from geography wearing
a different hat. What *does* still come from cwd is occupancy — a hand-launched session counts
as an occupant, because who is writing in a directory really is a fact about the directory.

So an unaddressed session is unfenced, and the wall is the harness permission layer, not us.
The fence's value was never containment of a determined session — it is not advertising
footguns to a session that would otherwise reach for them.

**The address is the only thing that crosses a bridge.** No id survives one, and the fork
payload doesn't name its parent, so a `branched` session inherits from the newest session still
open in the same cwd — *presumed*, and logged as such. Without it, backgrounding a chat would
silently orphan its mail.

**The role and its fence come from the address**, never from the environment: `@@captain`
unfenced, `<project>@@manager` and `<project>@<goal>@<actor>` fenced to their project. An
environment stamp cannot do this job — it reaches a foreground session and nothing else (see
*Environment inheritance*), and passing a prompt is exactly what makes a launch background, so
the unattended agents would be the unfenced ones.

**`$CLAUDE_ENV_FILE` injection was deliberately not built.** It works, but the archive row
answers the same question over documented surfaces, and an optimisation is not worth a
dependency the docs contradict. Reading it as a **cross-check** is a different bargain and
was built: an absent witness costs nothing, so an undocumented channel can corroborate
identity without anything resting on it.

**Memory is per seat, never per repository.** Every launcher hands the harness
`<workspace>/state/memory/<address>` (`commands.agent.seat_memory` → `Agent.start`/`resume`'s
`memory`; claude renders it as the `--settings` token above, before the passthrough), so the
captain, each manager and each goal agent keep their own notes; the same address resolves to
the same directory on every start and resume, `goal rename` carries it to the new address and
`goal finish` sweeps it. A project standing outside any workspace has no `state/` to hold one
and keeps the harness default; a passthrough `--settings` displaces it (WARNING). `--dry`
previews either as a `memory:` line.

**Liveness needs the `(pid, create_time)` pair**, captured at SessionStart and matched later —
never an inequality. `Agent.stop` re-verifies immediately before signalling, since that is the
one place acting on a stale answer is unrecoverable.

**Occupancy is not liveness.** `occupants()` excludes non-conversations (the harness's own
`addressable` verdict, as recorded) and discounts husks via the fork-event marker. The launchers
refuse a second writer; a harness-native start never reaches them and can only be warned at
SessionStart, which cannot refuse.

**Sessions that die unheard are closed by the listers** (`reconcile`), because an open row
outranks the closed ones a resume chooses between. **Drift is caught by a doctor check**
(`harness-contract`) re-asserting the claims above against recorded rows.

## Adding a harness

The adapter answers **chimera's questions**; it is never asked to hold an opinion about
another harness's mechanics. So the contract is behaviour, not declared trivia — every claude
peculiarity above (`--session-id` working foreground but refused by `--bg`, the
`backgrounded · <short>` line, `agent_type`, `sdk-cli`, `source == 'fork'`, `claude stop`)
lives *inside* `Claude` and appears nowhere in the interface:

| chimera asks | meaning | how `Claude` answers it |
|---|---|---|
| `start(…) -> native id \| None` | launch a session and tell me its id, if you can; `opening` is a first turn that keeps it in the foreground | foreground: mints a uuid and passes `--session-id`, an `opening` as the positional prompt; `--bg` refuses that flag, so it answers `None` and the hook binds the id |
| `session_id_from_env()` | am I running inside one of your sessions — which? | `CLAUDE_CODE_SESSION_ID` |
| `identity(payload, env)` | which session does this start event name? | the transcript stem, cross-checked against the payload id, `$CLAUDE_CODE_SESSION_ID` and `$CLAUDE_ENV_FILE`'s directory |
| `addressable(payload, env)` | may this session hold an address? | no `agent_type`, entrypoint ≠ `sdk-cli` |
| `lifecycle(payload)` | started, resumed, or branched from another? | `source`, mapping `fork` → branched |
| `stop(session)` | end it | `claude stop <id>` for background, SIGTERM otherwise |
| `review_command(target)` | what does a session type to review this PR? | `/code-review high <target>` |
| `skills(cwd)` | which skills would a session here be offered, without a model turn? | the `initialize` probe above |
| `owner(process)` | which of your sessions started this process, if any? | `$CLAUDE_CODE_SESSION_ID` in its env, else a task file's session dir |
| `wrapper(process)` | is this the shell you run one command in, alone in its session? | `<sh> -c` sourcing `~/.claude/shell-snapshots/` |

Note what is *not* asked: whether a launch is allowed. An adapter reports what its registry
claims is live; which of those count as occupants is chimera's policy, applied by the launchers
(`chimera.commands.agent.occupants`). Keeping that inside the adapter meant the lower layer
importing the higher one, which is how the layering announced itself.

The line: **declare data chimera must compare against** (`platform`, `restricted`'s bypass
spellings — chimera matches user input against these — and `review_skill`, which doctor
matches against `skills`), **encapsulate every decision the
harness itself makes**. A capability flag chimera would branch on is a decision wearing a
fact's clothing; push it behind a method.

A harness that can't answer `start`'s id or `session_id_from_env` degrades to payload-only
identity — still enough to record sessions, just not to guarantee them.
