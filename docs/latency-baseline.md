# ACP latency baseline (ACP-01 / issue #2)

What the current provider costs per model call, measured through Hermes' own ACP client and the
real plugin. This is the number the resident-process and session-reuse issues have to beat, and it
is also the measuring method they reuse: `tests/acp_measure.py` reads the event log that
`tests/fake_devin.py` writes, so every count below is a recorded JSON-RPC frame, not an estimate.

## Reproduce

```bash
# Mock measurement: no account, no quota, the only thing CI runs
pytest -q tests/test_acp_latency_baseline.py -s

# The instrument's own contract (streaming, sessions, cancel, failure modes, log hygiene)
pytest -q tests/test_acp_mock.py tests/test_acp_measure.py

# Summarise any saved log
python -m tests.acp_measure <log.jsonl> [--json]

# Real CLI: opt-in, spends real quota, never run in CI
ACPTEST_REAL_DEVIN=1 pytest -q tests/test_acp_latency_baseline.py -s -k real_cli
```

`-s` is what prints the table; the assertions themselves never look at a clock, so a slow or busy
machine cannot fail the build.

## Environment of the run below

| | |
|---|---|
| Hermes | `v1.0.0+251.g0fb1308.dirty` (2026.9.24), install method `git` |
| Plugin | `hermes-devin-acp` 0.3.2 (the code in this tree) |
| Devin CLI | `3000.16.16` — **not exercised** by the mock run |
| Python | 3.12.13 |
| OS | Windows 11 (10.0.26300) |
| Trials | 3 consecutive `chat.completions.create` calls, model `claude-opus-medium` |
| Mock knobs | `FAKE_DEVIN_CHUNKS=2`, `FAKE_DEVIN_THOUGHT_CHUNKS=1`, `FAKE_DEVIN_CHUNK_DELAY_MS=5` |

## Baseline: one model call = one process + one session

```
counts: spawn=3, initialize=3, session/new=3, session/set_config_option=3, session/prompt=3,
        message_chunks=6, thought_chunks=3, cancelled=0
bytes: in=3534 out=4257
sessions: 3
interval                       n    p50 ms    p95 ms    min ms    max ms
spawn_to_initialize            3     0.539     0.542       0.0     0.542
initialize_to_session_new      3      0.54     0.541      0.53     0.542
session_new_to_prompt          3     1.608     2.569     1.595     2.676
prompt_to_first_thought        3     5.984      6.28     5.801     6.313
prompt_to_first_message        3    11.974    12.145    10.905    12.164
prompt_to_completion           3    22.788    23.509    22.094    23.589
wall clock ms per call: 438.0, 195.0, 199.6
```

Three consecutive calls, three processes, three sessions. Per call the fixed cost is: spawn,
`initialize`, `session/new`, `session/set_config_option` (the plugin also passes `--model` at spawn,
but Hermes binds the model over ACP after `session/new`), then `session/prompt`. That is the
structure #3 (resident process) and #4 (session registry) exist to collapse into one spawn and one
`session/new`.

The second turn re-sends the whole conversation: `test_a_multi_turn_conversation_is_re_sent_from_scratch_every_call`
asserts the earlier message is repeated in the later prompt, which is what #5 (context deltas) removes.

## What these milliseconds do and do not mean

The intervals above measure the **mock**, so they are only meaningful as a fixed-cost structure:

- The mock sleeps `FAKE_DEVIN_CHUNK_DELAY_MS=5` before each of 1 thought + 2 chunks + the result, so
  `prompt_to_completion` should be ~20 ms plus overhead; it reads 22.8 ms, i.e. the harness adds
  ~1–3 ms. With the delay at 0 the same interval is ~1.2 ms over 5 runs (measured separately).
- **They are not a proxy for Devin's inference time.** No real model ran. Reasoning/prefill cannot be
  observed from the mock at all, so no value here should be quoted as "Devin latency".
- The real-CLI path is implemented as an opt-in test and **has not been run against the account**:
  it would spend quota, so it stays manual. Real cold/warm numbers, and the p50/p95 that would make
  the epic's comparison meaningful, are therefore **not yet measured** — issue #7 owns that run.
- Timing resolution on Windows is fine for these intervals (sub-millisecond `spawn_to_initialize`,
  ~1 ms harness floor), but the mock polls its stdin at 1 ms while waiting out a delay: a requested
  5 ms is observed as ~6 ms. Delays below ~2 ms are not resolvable.

## Reading a log by hand

`tests/fake_devin.py` appends one JSON object per line: `process` (start, with `argv`), `rpc_in`
(method, `rid`, `bytes`, `sessionId`), `rpc_out` (method, `rid`, `bytes`, optional `error` or
`stopReason`), `notify` (`sessionUpdate`: `agent_message_chunk` / `agent_thought_chunk`), `cancelled`,
and `exit`. Prompt text is logged for the tests' assertions; credential values never are — only
`has_gh_token: true/false`, which `test_log_records_sizes_and_never_the_credentials` pins.

## ACP-02: the resident transport (opt-in)

`HERMES_DEVIN_ACP_RESIDENT=1` keeps one `devin acp` child alive across turns: the process spawn and
the `initialize` handshake happen once, and every turn still opens its own `session/new`. Unset (the
default) keeps Hermes' stateless spawn-per-turn path, so a bad interaction is one environment
variable away from being rolled back. Session reuse is **not** part of this step — ACP-03 owns it.

The same three turns measured with the same method:

| | stateless (default) | resident |
|---|---|---|
| spawn | 3 | **1** |
| initialize | 3 | **1** |
| session/new | 3 | 3 |
| session/set_config_option | 3 | 3 |
| session/prompt | 3 | 3 |
| `prompt_to_completion` p50 | 21.6 ms | 16.7 ms |

Read that as a structural result, not a speed-up: the mock is the instrument, so the 5 ms drop is
the removed spawn+handshake overhead of the *fake* CLI, not of Devin. What is proven is that the
two fixed costs per turn are gone and everything else is unchanged. The real-CLI comparison stays
with issue #7.

Notes that the implementation makes explicit:

- **What a process may serve.** The compatibility key is command, spawn arguments (so the selected
  model, which is appended as `--model`), workspace cwd, and the account-bearing environment
  (`HOME`/`USERPROFILE`/`APPDATA`/`XDG_*`/`DEVIN*`). A different model, workspace or account gets its
  own process instead of inheriting someone else's session.
- **Turns serialise.** Sessions share one wire, so one lock covers a whole turn. Concurrency policy
  (wait limits, isolation between conversations) is ACP-05's scope.
- **Shutdown.** The resident child stays registered in Hermes' `_active_processes`, so Hermes' own
  `client.close()` terminates it; the registry also drops dead connections on next use and an
  `atexit` hook reaps anything left behind.
- **Measurement.** In a resident process the spawn/initialize intervals belong to the first turn
  only; the aggregator consumes them once and reports `n=1` rather than re-attributing them.

## ACP-03: continuing a conversation's session (opt-in, off by default)

`HERMES_DEVIN_ACP_SESSION_REUSE=1` (on top of the resident transport) lets a conversation keep its
ACP session, so `session/new` and the model selection happen once instead of every turn. It is
**off by default** and the epic keeps it out of real use until ACP-04 can prove the history a
session holds is the history Hermes means.

Three turns of one conversation, counts asserted through the same event log:

| | stateless | resident | resident + reuse |
|---|---|---|---|
| spawn | 3 | 1 | 1 |
| initialize | 3 | 1 | 1 |
| session/new | 3 | 3 | **1** |
| session/set_config_option | 3 | 3 | **1** |
| session/prompt | 3 | 3 | 3 |

A continued turn sends **only the new user message** — the session already holds the preamble and
the transcript it produced — which is why reuse and delta transfer have to land together.

### When a session is *not* continued

The registry refuses, and the turn opens a fresh session with the full history:

| Change | Verdict |
|---|---|
| assistant reply in the history differs from what the session produced | `assistant_reply_mismatch` |
| history edited, compressed, branched, or shortened | `history_prefix_mismatch` |
| anything but one new user turn appended (tool results, several messages) | `unsupported_tail:<n>` |
| effective model changed | `model_changed` |
| tool schemas changed | `tools_changed` |
| workspace cwd changed | `cwd_changed` |
| the resident process was replaced | `connection_generation_changed` |
| the previous turn failed or was cancelled | `state:invalid` |
| the session is mid-turn in another thread | `state:in-flight` |

The first three are per-turn mismatches and leave the record in place; the rest are permanent and
mark it invalid. Every reason is a named string, so the diagnostics and the table test in
`tests/test_acp_sessions.py` speak the same vocabulary.

Two things this deliberately does not do: it never sends the full history into an existing session,
and it never guesses conversation identity from a shared prefix alone — the reply the session
actually produced has to match what Hermes now holds.

## ACP-04: what a continued turn actually sends

A continuation carries only what the session has not seen. Concretely, from the history Hermes
hands over, the delta is the messages *after* the assistant reply the session produced:

| message in the tail | sent? | why |
|---|---|---|
| the assistant reply the session gave | **no** | the session produced it; re-sending would duplicate it |
| tool results answering its tool calls | **yes** | the session never saw the outcome |
| the user's next turn | **yes** | it is the request |
| anything else | — | refused; a fresh session gets the full history |

The assistant echo is matched by **tool call ids** when the turn made calls (id, name, arguments),
and by exact text otherwise. That pairing is what keeps a tool round trip safe: a result whose call
id does not match the call the session made drops the session instead of guessing.

The delta is rendered in Hermes' own transcript style (`Tool:\n…`, `User:\n…`, same closing line)
by a local copy of that renderer; `test_the_delta_renders_like_hermes_own_transcript` pins it against
`_format_messages_as_prompt` from the real checkout, so a drift upstream fails a test rather than
quietly changing what the agent reads.

### Measured effect on the wire

Same three-turn conversation, 200-character messages, one run of
`pytest -q tests/test_acp_sessions.py -s -k sends_less`:

```
prompt bytes: reuse=765 stateless=3975
```

The continued session received ~81% fewer prompt bytes. That is one run of a deterministic
comparison (the test asserts reuse < stateless), not a distribution: the numbers move with message
sizes, and they measure payload, not Devin's processing.

### Equivalence, tested by counting deliveries

`test_every_user_message_and_tool_result_arrives_exactly_once` runs a tool round trip and a third
turn, then counts substrings across every prompt the session received: each user message and each
tool result appears exactly once, and the assistant's own output appears **zero** times. That is the
claim this issue makes — the session saw the same content, not less and not twice.

Refusal reasons added here: `system_changed` (a dynamic system instruction), `missing_assistant_echo`,
`empty_tool_result`, `nothing_to_send`, `no_new_messages`, and `unsupported_tail:<n>` narrowed to
"more than tool results plus one user turn".

## ACP-05: failure, cancellation, concurrency and limits

Residency makes failures shared, so the rules are explicit. **Nothing here retries a prompt.**

| Situation | What happens | Why |
|---|---|---|
| prompt times out | `session/cancel` is sent, the session is invalidated, the process is retired | the prompt may have run: the outcome is unknown |
| the child exits mid-turn (crash, EOF) | the session is invalidated, the process is retired | same |
| the CLI answers with a JSON-RPC error | the session is invalidated, the process is **kept** | a clean answer: the agent is fine |
| the next request after any of those | a new process and a new session | the old session id is never reused |
| two threads, one conversation | one holds the session (`in-flight`), the other opens its own | a session is prompted by one turn at a time |
| two threads, two conversations | serialised on the process's turn lock, each answer its own | one wire, one turn at a time |

Limits, both read from the environment:

| Setting | Default | Effect |
|---|---|---|
| `HERMES_DEVIN_ACP_IDLE_TIMEOUT` | 900 s | a process unused longer than this is closed on the next request |
| `HERMES_DEVIN_ACP_MAX_PROCESSES` | 4 | past the cap the least recently used process is closed |
| `SESSION_REUSE_LIMIT` (code) | 4 | sessions remembered per process |

"Last used" is stamped when the handshake finishes and at the start of every turn, so a slow
`initialize` cannot count as idle time and get a fresh process reaped by the turn that created it —
that bug was found by the idle test before it shipped.

`diagnostics()` reports the recovery state without prompt text or credentials: per process `pid`,
`generation`, `healthy`, `reason`, `idle_seconds`, plus each session's `state`/`reason` and the
active limits. `tests/test_acp_resilience.py` pins all of it, including a check that a distinctive
prompt and `GH_TOKEN` never appear in the output.

## ACP-06: the real CLI, and what this sample can and cannot say

Run on the Windows box against an authenticated `devin 3000.16.16`, Hermes
`v1.0.0+251`, two turns per transport, one run each
(`ACPTEST_REAL_DEVIN=1 pytest -q tests/test_acp_latency_baseline.py -s -k three_transports`):

| transport | turn 1 | turn 2 |
|---|---|---|
| stateless | 4216 ms | 6888 ms |
| resident | 3684 ms | 2969 ms |
| resident + reuse | 3558 ms | 2354 ms |

**Verdict: inconclusive on latency.** Six prompts total, one run per transport, and
the spread between two identical stateless turns (4216 vs 6888 ms) is larger than the
difference between the transports. Devin's own inference dominates a real turn, and a
single sample cannot separate it from the fixed cost. What this run does establish is
the compatibility boundary: all three transports complete a real turn, answer, and
leave the account usable — and the harness is ready for the N≥5-per-transport run that
would settle the latency question.

To settle it, run the same command five times and compare medians per transport; the
mock numbers above already show the structure that should survive (one spawn, one
handshake, one session instead of one each per turn).

### Compatibility boundary (verified here, or explicitly not)

| Item | Status |
|---|---|
| Hermes `v1.0.0+251.g0fb1308.dirty` (git install) | exercised, mock and real |
| Hermes `v0.23.2` (CI pinned minimum) | CI: ubuntu and Windows integration jobs |
| Devin CLI `3000.16.16` | real turns: stateless, resident, resident + reuse |
| ACP protocol v1 (`initialize` → `session/new` → `session/prompt`, `session/update`, `session/cancel`) | exercised against the mock; cancel against the real CLI **not** exercised |
| Long-running soak (hours), file-descriptor counts | not measured; 30 consecutive turns are covered by a test |
| macOS | CI only (plain matrix); the ACP transports are not exercised there |

### Known residual risks

- The resident transport leans on `ACPClient` internals (`_session`, `_spawn`,
  `_handle_server_message`, `_request_error`, `early_exit_error`,
  `_terminate_process`). An upstream rename is caught by
  `test_strict_stubs_match_real_hermes_classes`, but the plugin cannot be immune to
  a behaviour change there.
- Session reuse is conservative: tool-call turns continue only when the call ids
  match exactly, and anything unusual opens a fresh session. Correctness over
  cache-hit rate, as the epic requires.

## Streaming (ACP-08)

Gate, checked in this session rather than assumed: Hermes' `_should_stream()` returns `False` for
any provider whose `base_url` starts with `acp://` (`agent/turn_api_call.py`), so the Desktop surface
never asks this provider to stream, no matter what the plugin declares. Streaming was therefore
implemented where it can work — a caller that passes `stream=True` directly — and the surface itself
is left to an upstream change.

Measured on the mock CLI (3 message chunks, 2 thought chunks, 20 ms per chunk), three turns in one
resident process, one run each:

| Turn | First thought | First message | Completion | Chunks |
|---|---|---|---|---|
| cold | 453 ms | 500 ms | 563 ms | 7 |
| warm | 31 ms | 62 ms | 125 ms | 7 |
| warm | 31 ms | 78 ms | 140 ms | 7 |

The first delta reaches the consumer while the turn is still running: at that moment the fake CLI's
log contains no `session/prompt` result, which is asserted in
`tests/test_acp_streaming.py::test_the_first_chunk_arrives_before_the_turn_completes`. One run per
turn is enough to show the ordering, not to quote a speed-up; the cold/warm gap is the resident
process, not streaming.

A tool-call turn streams no text: the block arrives as `<tool_call>{…}</tool_call>`, which the
buffered path parses out, so the first text is held back until it cannot be a tool block. Reasoning
appears only if the CLI sends `agent_thought_chunk`; the mock does, the real CLI was not exercised
for it.
