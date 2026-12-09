# Real E2E and latency report (issue #7)

Run on 2026-12-09 against the authenticated Devin CLI, on this Windows machine, with
`scripts/e2e_real.py`. Nothing here is in CI: the script needs `devin auth login` and spends the
account's plan. Raw output is in `docs/e2e-real/*.json`.

## Environment

| Item | Value |
|---|---|
| OS | Windows 11 (this machine) |
| Hermes | `1.0.0+251.g0fb1308.dirty` (`HERMES_AGENT_ROOT=C:/Users/PC_185/AppData/Local/hermes/hermes-agent`) |
| Plugin | `hermes-devin-acp` 0.4.0 (the code in this tree) |
| Devin CLI | `devin 3000.16.16 (37875ab7ce1e)` |
| Model | `swe-2-1-medium` (SWE-2.1 Medium, 262K context, free tier) |
| Python | 3.14.9 in the repo venv |

**Model id gotcha, measured.** `--model swe-2-1` (the family id) and `--model swe-2.1` (the family
slug) are both rejected by the ACP server with `Devin ACP does not offer model '<id>'; using the
session default.` `swe-2-1-medium` is accepted and runs on SWE-2.1. Use a variant id.

## What was run

Three transports, one conversation script, one model:

| Name | Transport |
|---|---|
| `stateless` | a process and a session per turn, whole history each turn (0.3.x behaviour) |
| `resident` | one process, `initialize` once, a session per turn, whole history each turn |
| `reuse` | one process, and a continued session that receives only the new messages |

Script turns: `plain` ("reply READY"), `recall` ("what word did I ask for in my first message?" — a
context check that fails if the session lost history), `tool` (a `shell` tool schema plus "run
`echo hi`").

## Results

### Structural cost (deterministic, same every run)

| Config | Turns | Process starts | ACP requests | Chars sent |
|---|---|---|---|---|
| stateless | 3 | 3 | (no resident connection) | 451, 542, 1020 |
| resident | 3 | 1 | `initialize` 1, `session/new` 3, `session/set_config_option` 3, `session/prompt` 3 | 451, 542, 1020 |
| reuse | 3 | 1 | `initialize` 1, `session/new` 2, `session/set_config_option` 2, `session/prompt` 3 | 451, **154**, 1020 |

- The process start and the `initialize` handshake collapse from three to one.
- `session/new` drops to 2 of 3 turns because the third turn adds a tool schema, which correctly
  invalidates the session (the tools fingerprint is part of the verdict) — the reuse policy is doing
  what issue #5 specified, not caching blindly.
- The continued turn sent **154 characters instead of 542** (the assistant reply it produced and the
  preamble are not re-sent). The same turn in `stateless` sent 542.
- Context survived the continuation: `recall` answered `READY` in all three transports, which is the
  word from the first turn.

### Wall time (noise dominates at these sample sizes)

`plain` turn, repeated three times per config (`docs/e2e-real/plain-{1,2,3}.json`):

| Config | Values (s) | Median | Spread |
|---|---|---|---|
| stateless | 14.031, 5.688, 5.906 | 5.91 | 8.34 |
| resident | 4.640, 5.250, 5.188 | 5.19 | 0.61 |
| reuse | 6.234, 5.719, 3.235 | 5.72 | 3.00 |

One conversation of three turns, once per config (`2026-12-09.json`):

| Config | plain | recall | tool | p50 | p95 |
|---|---|---|---|---|---|
| stateless | 9.33 | 10.34 | 13.13 | 10.34 | 13.13 |
| resident | 7.02 | 8.66 | 40.56 | 8.66 | 40.56 |
| reuse | 20.80 | **2.64** | 107.02 | 20.80 | 107.02 |

**Read these two tables together, and do not quote a speed-up from them.** The same prompt on the
same model spans 3.2 s to 20.8 s across runs, and the tool turn spans 13 s to 107 s. The model's own
thinking time is ~5 s and dominates; the transport saving is a fraction of that, smaller than the
run-to-run spread at n=3. What the data supports:

- the structural saving (process starts, handshake, characters sent) is real and repeats exactly;
- the continued turn can be much faster (2.64 s twice, against 7.3–10.3 s for the same turn
  re-sent in full), but with n=2 that is a suggestion, not a measurement;
- the tool turn is the slowest in every config and the noisiest; nothing here shows the transports
  differ on it.

### Tool calling

`tool` turn, one run per config (`tool.json`): every transport returned a parsed call
`shell({"command": "echo hi"})` with empty `content`, which is the contract Hermes needs — the text
block is parsed out and the call is returned as a tool call. Real tool *execution* is Hermes' side
and was not exercised here.

### Reasoning

Not obtained. With `--stream` the mock CLI sends `agent_thought_chunk`; this real CLI run was
non-streaming, and no reasoning was recorded. Whether Devin's ACP server emits thought chunks is
**unverified**.

## Remaining bottlenecks

1. **Model thinking time** (~5 s floor per turn) — nothing the provider can remove.
2. **Cold start** (~4–10 s on the first turn of a process) — removed for later turns by the resident
   transport, which is why `resident` has the tightest spread.
3. **Tool turns** (13–107 s) — the largest and least predictable cost; the cause was not isolated in
   this session (Devin's own tool loop, permission round-trips, or model behaviour).
4. **`session/new` on tool-schema changes** — correct, and it costs a full history re-send.

## Not measured

- Long-running soak (hours), file-descriptor and memory growth over hundreds of turns. The mock
  covers 30 consecutive turns and the recovery paths; the real soak was not run.
- Concurrent conversations against one CLI process under real load (mock only).
- p50/p95 with a sample size that would carry weight (n=3 at best here).
- The `--permission-mode` flag against the real CLI (the fake parses it; the real CLI was run with the
  default `normal` only).
