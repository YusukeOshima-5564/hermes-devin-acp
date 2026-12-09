# Upstream proposal (issue draft)

> Post this as an **issue** on `raffr85/hermes-devin-acp` before any PR.
> Japanese translation follows the English.

---

## Title (EN)

Would you be open to an opt-in resident transport and session continuation?

## Body (EN)

Hi — thanks for the provider, I use it daily.

I kept hitting the per-turn startup cost, so I fixed it for myself. Offering it in
case it's useful; completely fine to leave it in my fork instead.

**The problem.** Every turn spawns `devin acp`, runs `initialize`, opens a session,
and sends the whole transcript. Three turns means three spawns, three handshakes,
and a prompt that grows with the history.

**Measured** (Windows 11, Hermes `1.0.0+251`, Devin CLI `3000.16.16`,
`swe-2-1-medium`, three turns):

| | spawns | ACP requests | chars sent |
|---|---|---|---|
| current | 3 | — | 451 / 542 / 1020 |
| resident process | 1 | `initialize` 1, `session/new` 3 | 451 / 542 / 1020 |
| + session continuation | 1 | `initialize` 1, `session/new` 2 | 451 / **154** / 1020 |

No speed claim: the same prompt ranged 3.2–20.8 s across runs (n=3) and the model's
thinking time dominates. What improves reliably is spawns, handshakes and characters
sent. `session/new` stays at 2 of 3 because turn three adds a tool schema, which
correctly invalidates the session.

**What it adds** (all opt-in, defaults unchanged):

- `HERMES_DEVIN_ACP_RESIDENT=1` — one process per client, `initialize` once, a
  session per turn; capped by `MAX_PROCESSES` (4, LRU) and `IDLE_TIMEOUT` (900 s).
- `HERMES_DEVIN_ACP_SESSION_REUSE=1` — sends only messages the session hasn't seen,
  never its own reply. Fresh session on model/workspace/tool-schema/system-prompt/
  history change, failed turn, restart, or after 4 continuations.
- `permission_mode` / `HERMES_DEVIN_ACP_PERMISSION_MODE` — passed to the CLI's own
  global `--permission-mode`; `normal` passes no flag, so nothing changes.
- `auto_approve_permissions` — which `session/request_permission` kinds Hermes
  answers `selected` for; empty by default, so still `cancelled`.
- `stream=True` callers get chunks as they arrive. Hermes' `_should_stream()`
  refuses `acp://`, so the Desktop surface is unaffected.

**Caveat.** It leans on `ACPClient` internals (`_session`, `_spawn`,
`_handle_server_message`, `_terminate_process`, `_active_processes`,
`_format_messages_as_prompt`, `_effective_timeout`) and re-implements the transcript
format in `render_delta`, pinned by a test against the real function. It fails
loudly rather than silently, but it is real coupling. The measurement harness and the
permission flag stand on their own if only part of this is interesting.

**Status.** It's on a branch if you'd like to skim it — [14 commits, 27 files](https://github.com/raffr85/hermes-devin-acp/compare/main...YusukeOshima-5564:upstream/opt-in-transport), with the [measurements here](https://github.com/YusukeOshima-5564/hermes-devin-acp/blob/upstream/opt-in-transport/docs/e2e-report.md). 154 tests, `ruff` clean, CI on ubuntu/macOS/Windows × Python 3.10–3.13 plus `hermes-integration` against both `main` and `v0.23.2`. With no env var and no setting, argv, process count and prompt are unchanged.

**Questions.** Want any of this upstream? If yes, one PR with grouped commits or a
few small ones — whichever is easier to review. The version bump is easy to drop.

---

## タイトル（日本語訳）

オプトインの常駐トランスポートとセッション継続、入れますか

## 本文（日本語訳）

どうも、プロバイダ毎日使ってます。ありがとうございます。

ターン毎の起動コストが気になったので自分のために直しました。よかったらどうぞ、
という共有です。フォークに置いたままで構いません。

**問題.** 毎ターン `devin acp` を起動し、`initialize` して、セッションを開いて、
履歴を全部送っています。3ターンなら起動3回・ハンドシェイク3回、プロンプトは履歴と
ともに伸びます。

**計測値**（Windows 11、Hermes `1.0.0+251`、Devin CLI `3000.16.16`、
`swe-2-1-medium`、3ターン）。表は上のとおり。

速度は主張しません。同じプロンプトでも3.2〜20.8秒ぶれ（n=3）で、モデルの思考時間が
支配的です。確実に減るのは起動回数・ハンドシェイク回数・送信文字数。`session/new` が
3ターン中2回なのは、3ターン目でツール定義が増えて正しく破棄しているためです。

**追加するもの**（すべてオプトイン、既定は不変）: 上記5点。

**注意点.** `ACPClient` の内部APIに依存し、`render_delta` はtranscript形式を再実装
しています（テストで実物と一致を固定）。静かに壊れるのではなく落ちる作りですが、
結合なのは事実です。一部だけなら計測ハーネスと権限フラグは単独で成立します。

**状態.** ブランチに上げてあります（[14コミット・27ファイル](https://github.com/raffr85/hermes-devin-acp/compare/main...YusukeOshima-5564:upstream/opt-in-transport)、[計測レポート](https://github.com/YusukeOshima-5564/hermes-devin-acp/blob/upstream/opt-in-transport/docs/e2e-report.md)）。テスト154件通過、`ruff` クリーン、CIは ubuntu/macOS/Windows × Python 3.10–3.13 と `main`／`v0.23.2` 双方の `hermes-integration`。環境変数も設定もなければ argv・プロセス数・送信内容は不変。

**質問.** 上流に入れますか。入れるなら、コミットを分けた1本のPRか小さな連作か、
レビューしやすいほうで。バージョン更新は外せます。
