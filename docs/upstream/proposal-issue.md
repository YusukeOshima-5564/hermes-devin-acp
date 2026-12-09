# Upstream proposal (issue draft)

> Post this as an **issue** on `raffr85/hermes-devin-acp` before any PR. It is the
> cheap way to find out whether the maintainer wants the change at all, and it
> gives them the measurements they need to judge it.
> Japanese translation follows the English.

---

## Title (EN)

Proposal: opt-in resident transport and session continuation to cut per-turn ACP overhead

## Body (EN)

**Problem.** Every turn starts from zero: Hermes spawns `devin acp`, runs the
`initialize` handshake, opens a new session, and sends the whole transcript. On a
three-turn conversation that is three process starts, three handshakes, and a
prompt that grows with the history (542 characters on turn two in the run below).

**What I measured.** Windows 11, Hermes `1.0.0+251.g0fb1308`, Devin CLI
`3000.16.16`, model `swe-2-1-medium`, one conversation script, `scripts/e2e_real.py`
in my fork. Structural cost is deterministic:

| Transport | Process starts (3 turns) | ACP requests | Characters sent |
|---|---|---|---|
| current | 3 | — | 451 / 542 / 1020 |
| resident process | 1 | `initialize` 1, `session/new` 3 | 451 / 542 / 1020 |
| resident + session continuation | 1 | `initialize` 1, `session/new` 2 | 451 / **154** / 1020 |

Wall-clock is *not* the selling point, and I want to say so up front: the same
prompt ranged 3.2 s to 20.8 s across runs at n=3, and the model's own thinking
time (~5 s) is larger than the transport difference. What improves reliably is the
number of process starts, handshakes and characters sent. `session/new` stays at 2
of 3 turns because the third turn adds a tool schema, which correctly invalidates
the session.

**Proposed design (all opt-in, defaults unchanged).**

- `HERMES_DEVIN_ACP_RESIDENT=1` — one `devin acp` process per
  (command, args, cwd, auth) key, `initialize` once, a session per turn.
  Bounded by `HERMES_DEVIN_ACP_MAX_PROCESSES` (default 4, LRU) and
  `HERMES_DEVIN_ACP_IDLE_TIMEOUT` (default 900 s).
- `HERMES_DEVIN_ACP_SESSION_REUSE=1` — continue the session and send only the
  messages it has not seen. The assistant reply the session produced is never
  re-sent. A new session is opened instead when the model, workspace, tool schema,
  system instruction or history shape changes, when the previous turn failed, when
  the process restarted, or after four consecutive continuations.
- `permission_mode` setting / `HERMES_DEVIN_ACP_PERMISSION_MODE` — passed through
  as the CLI's own global `--permission-mode`. `normal` passes no flag at all, so
  existing behaviour is byte-identical.
- `auto_approve_permissions` setting / `HERMES_DEVIN_ACP_AUTO_APPROVE` — which
  `session/request_permission` kinds Hermes answers `selected` for. Empty by
  default, so every request is still answered `cancelled`.
- `stream=True` callers get `session/update` chunks as they arrive. Note that
  Hermes' own `_should_stream()` refuses `acp://`, so this does not change the
  Desktop surface; it is there for callers that ask directly.

**Safeguards and known limits.** A turn whose outcome is unknown (timeout, crash,
cancel) is never retried and never continued: the process is retired and the next
turn starts clean. A failed turn never advances what the session is considered to
hold. Session continuation cannot detect a CLI that compacts its own context —
that is the main reason it is opt-in and capped at four continuations.

**Risk to you as maintainer.** The change leans on `ACPClient` internals
(`_session`, `_spawn`, `_handle_server_message`, `_terminate_process`,
`_active_processes`, `_format_messages_as_prompt`, `_effective_timeout`) and
re-implements the transcript format in `render_delta` with a test that pins it
against the real function. If upstream renames or changes those, this breaks
loudly rather than silently, but it is real coupling. If you would rather not
carry that, the measurement harness and the permission-mode flag stand on their
own and are small.

**Status.** Implemented and tested in my fork (`YusukeOshima-5564/hermes-devin-acp`,
branch `main`, 14 commits): 154 tests pass, `ruff check .` is clean, CI runs
ubuntu/macOS/Windows across Python 3.10–3.13 plus a `hermes-integration` job
against both `main` and the pinned `v0.23.2`. With no environment variable and no
setting, argv, process count and prompt content are unchanged.

**Questions.** (1) Do you want this at all? (2) One PR with focused commits, or a
series of small PRs — and if a series, which cut? (3) Should the version bump and
CHANGELOG heading stay in the PR, or do you prefer to version it yourself?

---

## タイトル（日本語訳）

提案: ターンごとのACPオーバーヘッドを削る、オプトインの常駐トランスポートとセッション継続

## 本文（日本語訳）

**問題.** 毎ターンゼロから始まっています。Hermes が `devin acp` を起動し、
`initialize` ハンドシェイクを行い、新しいセッションを開き、会話履歴を全部送ります。
3ターンの会話なら、プロセス起動3回・ハンドシェイク3回、プロンプトは履歴とともに
伸びます（下の計測では2ターン目が542文字）。

**計測した内容.** Windows 11、Hermes `1.0.0+251.g0fb1308`、Devin CLI `3000.16.16`、
モデル `swe-2-1-medium`、固定の会話スクリプト、フォーク内の `scripts/e2e_real.py`。
構造的コストは毎回同じ値になります（上の表）。

**速度は売りにしません。** 同じプロンプトでも実行ごとに3.2〜20.8秒ぶれ（n=3）、
モデル自身の思考時間（約5秒）の方が輸送差より大きい。確実に改善するのは
プロセス起動回数・ハンドシェイク回数・送信文字数です。`session/new` が3ターン中2回
なのは、3ターン目でツール定義が増えて正しくセッションを破棄しているためです。

**提案する設計（すべてオプトイン、既定は不変）.** 上記の環境変数・設定のとおり。
`permission_mode=normal` はフラグを一切渡さず、`auto_approve_permissions` が空なら
従来どおり `cancelled` を返します。

**安全策と既知の限界.** 結果が不明なターン（タイムアウト・クラッシュ・キャンセル）は
再試行も継続もしません。失敗したターンはセッションの保持内容を進めません。
CLI側が独自にコンテキストを圧縮した場合は検知できないため、オプトインかつ連続4回まで
に制限しています。

**メンテナにとってのリスク.** `ACPClient` の内部APIに依存し、`render_delta` は
transcript形式を再実装しています（実物と一致することをテストで固定）。上流が
リネームすれば静かに壊れるのではなく落ちる作りですが、結合は事実です。それを
抱えたくない場合、計測ハーネスと権限モードは単独でも小さく成立します。

**状態.** フォーク（`main`、14コミット）で実装・テスト済み。154テスト通過、
`ruff` クリーン、CIは ubuntu/macOS/Windows × Python 3.10–3.13 と、
`main`／`v0.23.2` 双方に対する `hermes-integration` を実行。環境変数も設定も
入れなければ argv・プロセス数・送信内容は不変です。

**質問.** (1) この変更自体を望みますか。(2) 1つのPRに焦点を絞ったコミットを積む形か、
小さなPRの連作か（連作ならどの切り方か）。(3) バージョン更新とCHANGELOGの見出しは
PRに含めますか、それともそちらで管理しますか。
