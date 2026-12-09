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
