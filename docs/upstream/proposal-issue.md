# Upstream proposal (issue draft)

> Post this as an **issue** on `raffr85/hermes-devin-acp` before any PR. It is the
> cheap way to find out whether the maintainer wants the change at all, and it
> gives them the measurements they need to judge it.
> Japanese translation follows the English.

---

## Title (EN)

For your consideration: opt-in resident transport and session continuation

## Body (EN)

Hi — first, thanks for the provider. I use it daily.

I ran into the per-turn overhead below while working with it, so I wrote a fix for
my own use. **I'm opening this in case it is useful to you too — if it isn't, that
is completely fine, and I'll keep it in my fork.** I'm not asking you to take on
maintenance you didn't ask for, and I'd rather hear "no thanks" than hand you a
large PR you feel obliged to review.

**What I ran into.** Every turn starts from zero: Hermes spawns `devin acp`, runs
the `initialize` handshake, opens a new session, and sends the whole transcript. On
a three-turn conversation that is three process starts, three handshakes, and a
prompt that grows with the history.

**What I happened to measure.** Windows 11, Hermes `1.0.0+251.g0fb1308`, Devin CLI
`3000.16.16`, model `swe-2-1-medium`, one conversation script, `scripts/e2e_real.py`
in my fork. Structural cost came out the same on every run:

| Transport | Process starts (3 turns) | ACP requests | Characters sent |
|---|---|---|---|
| current | 3 | — | 451 / 542 / 1020 |
| resident process | 1 | `initialize` 1, `session/new` 3 | 451 / 542 / 1020 |
| resident + session continuation | 1 | `initialize` 1, `session/new` 2 | 451 / **154** / 1020 |

I don't want to oversell this: wall-clock is not the win. The same prompt ranged
3.2 s to 20.8 s across runs at n=3, and the model's own thinking time (~5 s) is
larger than the transport difference. What improves reliably is the number of
process starts, handshakes and characters sent. `session/new` stays at 2 of 3 turns
because the third turn adds a tool schema, which correctly invalidates the session.

**What I built (all opt-in, defaults unchanged).**

- `HERMES_DEVIN_ACP_RESIDENT=1` — one `devin acp` process per
  (command, args, cwd, auth) key, `initialize` once, a session per turn. Bounded by
  `HERMES_DEVIN_ACP_MAX_PROCESSES` (default 4, LRU) and
  `HERMES_DEVIN_ACP_IDLE_TIMEOUT` (default 900 s).
- `HERMES_DEVIN_ACP_SESSION_REUSE=1` — continue the session and send only the
  messages it has not seen; the assistant reply the session produced is never
  re-sent. A new session is opened instead when the model, workspace, tool schema,
  system instruction or history shape changes, when the previous turn failed, when
  the process restarted, or after four consecutive continuations.
- `permission_mode` setting / `HERMES_DEVIN_ACP_PERMISSION_MODE` — passed through
  as the CLI's own global `--permission-mode`. `normal` passes no flag at all, so
  existing behaviour is byte-identical.
- `auto_approve_permissions` setting / `HERMES_DEVIN_ACP_AUTO_APPROVE` — which
  `session/request_permission` kinds Hermes answers `selected` for. Empty by
  default, so every request is still answered `cancelled`.
- `stream=True` callers get `session/update` chunks as they arrive. Hermes' own
  `_should_stream()` refuses `acp://`, so this does not change the Desktop surface;
  it is there for callers that ask directly.

**Safeguards and known limits.** A turn whose outcome is unknown (timeout, crash,
cancel) is never retried and never continued: the process is retired and the next
turn starts clean. A failed turn never advances what the session is considered to
hold. Session continuation cannot detect a CLI that compacts its own context — that
is the main reason it is opt-in and capped at four continuations.

**The part that may be a reason to say no.** The change leans on `ACPClient`
internals (`_session`, `_spawn`, `_handle_server_message`, `_terminate_process`,
`_active_processes`, `_format_messages_as_prompt`, `_effective_timeout`) and
re-implements the transcript format in `render_delta`, with a test that pins it
against the real function. It breaks loudly rather than silently if those change,
but it is real coupling, and I understand if you'd rather not carry it. The
measurement harness and the permission flag stand on their own and are small if
only part of this is interesting.

**Status.** Implemented and tested in my fork (`YusukeOshima-5564/hermes-devin-acp`,
branch `main`, 14 commits): 154 tests pass, `ruff check .` is clean, CI runs
ubuntu/macOS/Windows across Python 3.10–3.13 plus a `hermes-integration` job against
both `main` and the pinned `v0.23.2`. With no environment variable and no setting,
argv, process count and prompt content are unchanged.

**Questions, and there's no wrong answer.**

1. Is any of this worth having upstream, or would you rather keep the provider as
   it is? Either answer works for me.
2. If yes: one PR with focused commits, or a series of small ones — whichever is
   less work for you to review.
3. The version bump and CHANGELOG heading are in my branch. Drop them, or leave
   them to you?

---

## タイトル（日本語訳）

ご検討いただければ: オプトインの常駐トランスポートとセッション継続

## 本文（日本語訳）

はじめまして。まず、このプロバイダをありがとうございます。毎日使っています。

下記のターン毎のオーバーヘッドに自分が困ったので、自分のために直しました。
**もしお役に立つならと思って共有しているだけで、不要ならまったく問題ありません。
その場合はフォークに置いておきます。** 頼まれていないメンテナンスを押し付ける
つもりはありませんし、義務感で大きなPRをレビューしていただくより、
「不要です」と言っていただくほうがこちらとしても助かります。

**困っていたこと.** 毎ターンゼロから始まっていました。Hermes が `devin acp` を
起動し、`initialize` ハンドシェイクを行い、新しいセッションを開き、会話履歴を全部
送ります。3ターンの会話ならプロセス起動3回・ハンドシェイク3回、プロンプトは履歴と
ともに伸びます。

**たまたま計測した内容.** Windows 11、Hermes `1.0.0+251.g0fb1308`、Devin CLI
`3000.16.16`、モデル `swe-2-1-medium`、固定の会話スクリプト、フォーク内の
`scripts/e2e_real.py`。構造的コストは毎回同じ値でした（上の表）。

過大に言うつもりはありません。**速さは売りではありません。** 同じプロンプトでも
実行ごとに3.2〜20.8秒ぶれ（n=3）、モデル自身の思考時間（約5秒）の方が輸送差より
大きい。確実に改善するのはプロセス起動回数・ハンドシェイク回数・送信文字数です。
`session/new` が3ターン中2回なのは、3ターン目でツール定義が増えて正しくセッションを
破棄しているためです。

**作ったもの（すべてオプトイン、既定は不変）.** 上記の環境変数・設定のとおり。
`permission_mode=normal` はフラグを一切渡さず、`auto_approve_permissions` が空なら
従来どおり `cancelled` を返します。

**安全策と既知の限界.** 結果が不明なターン（タイムアウト・クラッシュ・キャンセル）は
再試行も継続もしません。失敗したターンはセッションの保持内容を進めません。CLI側が
独自にコンテキストを圧縮した場合は検知できないため、オプトインかつ連続4回までに
制限しています。

**お断りの理由になりうる点.** `ACPClient` の内部API
（`_session` / `_spawn` / `_handle_server_message` / `_terminate_process` /
`_active_processes` / `_format_messages_as_prompt` / `_effective_timeout`）に依存し、
`render_delta` はtranscript形式を再実装しています（実物と一致することをテストで固定）。
上流が変更すれば静かに壊れるのではなく落ちる作りですが、結合であることは事実で、
それを抱えたくないという判断は理解できます。計測ハーネスと権限フラグは単独でも
小さく成立しますので、一部だけ興味がある場合はそちらだけでも構いません。

**状態.** フォーク（`main`、14コミット）で実装・テスト済み。154テスト通過、
`ruff` クリーン、CIは ubuntu/macOS/Windows × Python 3.10–3.13 と、
`main`／`v0.23.2` 双方に対する `hermes-integration` を実行。環境変数も設定も
入れなければ argv・プロセス数・送信内容は不変です。

**質問（どちらでも構いません）.**

1. 上流に取り込む価値はありますか、それとも現状のままで良いですか。
   どちらの答えでも構いません。
2. 取り込む場合、焦点を絞ったコミットを積んだ1本のPRと、小さなPRの連作の
   どちらがレビューの負担が少ないですか。
3. バージョン更新とCHANGELOGの見出しはブランチに含めています。
   外しますか、それともそちらで管理しますか。
