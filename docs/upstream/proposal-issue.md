# Upstream proposal (issue draft)

> Post this as an **issue** on `raffr85/hermes-devin-acp` before any PR. It is the
> cheap way to find out whether the maintainer wants the change at all, and it
> gives them the measurements they need to judge it.
> Japanese translation follows the English.

---

## Title (EN)

Would you be open to an opt-in resident transport and session continuation?

## Body (EN)

Hi — thanks for this provider. I've been using it every day and it has made my
Hermes setup a lot nicer, so thank you for building it.

I ended up poking at it because I kept sitting through the same startup cost on
every turn, and one thing led to another. What came out has been working well for
me, and I thought it might be worth showing you. Please don't feel any obligation
though — if it isn't something you want in the project, I'm perfectly happy keeping
it in my fork, and I won't be offended in the slightest. Mostly I'd just like you to
have the measurements, since you know this code far better than I do.

**The thing that kept bugging me.** Every turn starts from zero: Hermes spawns
`devin acp`, runs the `initialize` handshake, opens a new session, and sends the
whole transcript. On a three-turn conversation that is three process starts, three
handshakes, and a prompt that grows with the history.

**What I saw when I measured it.** Windows 11, Hermes `1.0.0+251.g0fb1308`, Devin CLI
`3000.16.16`, model `swe-2-1-medium`, one conversation script, `scripts/e2e_real.py`
in my fork. The structural cost came out the same on every run:

| Transport | Process starts (3 turns) | ACP requests | Characters sent |
|---|---|---|---|
| current | 3 | — | 451 / 542 / 1020 |
| resident process | 1 | `initialize` 1, `session/new` 3 | 451 / 542 / 1020 |
| resident + session continuation | 1 | `initialize` 1, `session/new` 2 | 451 / **154** / 1020 |

I'd rather not oversell it: wall-clock isn't the win here. The same prompt ranged
3.2 s to 20.8 s across runs at n=3, and the model's own thinking time (~5 s) is
bigger than the transport difference. What does improve reliably is the number of
process starts, handshakes and characters sent. `session/new` stays at 2 of 3 turns
because the third turn adds a tool schema, which correctly invalidates the session.

**What I built — all of it opt-in, so nothing changes unless you ask for it.**

- `HERMES_DEVIN_ACP_RESIDENT=1` — one `devin acp` process per
  (command, args, cwd, auth) key, `initialize` once, a session per turn. Bounded by
  `HERMES_DEVIN_ACP_MAX_PROCESSES` (default 4, LRU) and
  `HERMES_DEVIN_ACP_IDLE_TIMEOUT` (default 900 s).
- `HERMES_DEVIN_ACP_SESSION_REUSE=1` — continue the session and send only the
  messages it hasn't seen; the assistant reply the session produced is never
  re-sent. A new session opens instead when the model, workspace, tool schema,
  system instruction or history shape changes, when the previous turn failed, when
  the process restarted, or after four consecutive continuations.
- `permission_mode` setting / `HERMES_DEVIN_ACP_PERMISSION_MODE` — handed to the
  CLI's own global `--permission-mode`. `normal` passes no flag at all, so existing
  behaviour stays byte-identical.
- `auto_approve_permissions` setting / `HERMES_DEVIN_ACP_AUTO_APPROVE` — which
  `session/request_permission` kinds Hermes answers `selected` for. Empty by
  default, so every request is still answered `cancelled`.
- `stream=True` callers get `session/update` chunks as they arrive. Hermes' own
  `_should_stream()` refuses `acp://`, so this doesn't touch the Desktop surface;
  it's there for callers that ask directly.

**A couple of limits I ran into.** A turn whose outcome is unknown (timeout, crash,
cancel) is never retried and never continued — the process is retired and the next
turn starts clean, and a failed turn never advances what the session is considered
to hold. Session continuation also can't tell when the CLI compacts its own context,
which is why it's opt-in and capped at four continuations.

**One thing worth knowing before you spend any time on it.** The change leans on
`ACPClient` internals (`_session`, `_spawn`, `_handle_server_message`,
`_terminate_process`, `_active_processes`, `_format_messages_as_prompt`,
`_effective_timeout`), and `render_delta` re-implements the transcript format, with
a test that pins it against the real function. It should fail loudly rather than
quietly if those move, but it is real coupling, and I'd understand completely if
you'd rather not carry it. The measurement harness and the permission flag stand on
their own if only part of this appeals.

**Where it stands.** It's implemented and tested in my fork
(`YusukeOshima-5564/hermes-devin-acp`, branch `main`, 14 commits): 154 tests pass,
`ruff check .` is clean, and CI runs ubuntu/macOS/Windows across Python 3.10–3.13
plus a `hermes-integration` job against both `main` and the pinned `v0.23.2`. With
no environment variable and no setting, argv, process count and prompt content are
exactly as they are today.

**If any of it is interesting**, I'm happy to shape it however is easiest for you:

1. Is this worth having upstream, or would you rather keep the provider as it is?
   Either answer is genuinely fine with me.
2. If it is: one PR with the commits grouped so they read one at a time, or a few
   smaller PRs — whichever you'd rather review.
3. The version bump and CHANGELOG heading are in my branch. Easy to drop, or
   I can leave the versioning to you.

Thanks for reading, and thanks again for the provider — either way, I appreciate
what you've built.

---

## タイトル（日本語訳）

オプトインの常駐トランスポートとセッション継続、ご興味ありますか

## 本文（日本語訳）

はじめまして。このプロバイダを毎日使わせていただいていて、おかげでHermesの
環境がずいぶん快適になりました。作っていただきありがとうございます。

毎ターン同じ起動コストを待つことになり、つい手を入れてしまいました。出来上がった
ものが自分の環境では調子よく動いているので、よかったら見ていただければと思って
います。ただ、どうかご負担にはしないでください。プロジェクトに入れる必要は
ありませんし、フォークに置いておくだけでもまったく構いません。気を悪くするような
ことはありません。このコードのことを私よりずっとご存じなのですから、まずは計測値を
見ていただけるだけでもありがたいと思っています。

**ずっと引っかかっていたこと.** 毎ターンゼロから始まっていました。Hermes が
`devin acp` を起動し、`initialize` ハンドシェイクを行い、新しいセッションを開き、
会話履歴を全部送ります。3ターンの会話ならプロセス起動3回・ハンドシェイク3回、
プロンプトは履歴とともに伸びます。

**計測してみて分かったこと.** Windows 11、Hermes `1.0.0+251.g0fb1308`、Devin CLI
`3000.16.16`、モデル `swe-2-1-medium`、固定の会話スクリプト、フォーク内の
`scripts/e2e_real.py`。構造的コストは毎回同じ値でした（上の表）。

大げさに言うつもりはありません。**ここで効くのは速さではありません。** 同じ
プロンプトでも実行ごとに3.2〜20.8秒ぶれ（n=3）、モデル自身の思考時間（約5秒）の
ほうが輸送差より大きいです。確実に良くなるのはプロセス起動回数・ハンドシェイク回数・
送信文字数です。`session/new` が3ターン中2回なのは、3ターン目でツール定義が増えて
正しくセッションを破棄しているためです。

**作ったもの（すべてオプトインなので、指定しない限り何も変わりません）.** 上記の
環境変数・設定のとおりです。`permission_mode=normal` はフラグを一切渡しませんし、
`auto_approve_permissions` が空なら従来どおり `cancelled` を返します。

**気づいた限界.** 結果が不明なターン（タイムアウト・クラッシュ・キャンセル）は
再試行も継続もしません。プロセスを退役させ、次のターンはきれいな状態から始めます。
失敗したターンはセッションの保持内容を進めません。また、CLI側が独自にコンテキストを
圧縮した場合は検知できないため、オプトインかつ連続4回までに制限しています。

**お時間を取る前に知っておいていただきたい点.** `ACPClient` の内部API
（`_session` / `_spawn` / `_handle_server_message` / `_terminate_process` /
`_active_processes` / `_format_messages_as_prompt` / `_effective_timeout`）に依存し、
`render_delta` はtranscript形式を再実装しています（実物と一致することをテストで固定）。
上流が変われば静かに壊れるのではなく落ちる作りにしてありますが、結合であることは
事実です。それを抱えたくないというお気持ちはよく分かります。もし一部だけご興味が
あれば、計測ハーネスと権限フラグは単独でも小さくまとまります。

**現在の状態.** フォーク（`YusukeOshima-5564/hermes-devin-acp`、`main`、14コミット）で
実装・テスト済みです。154テスト通過、`ruff` クリーン、CIは ubuntu/macOS/Windows ×
Python 3.10–3.13 と、`main`／`v0.23.2` 双方に対する `hermes-integration` を実行。
環境変数も設定も入れなければ、argv・プロセス数・送信内容は今とまったく同じです。

**もしご興味があれば**、ご負担の少ない形に合わせます。

1. 上流に取り込む価値がありそうでしょうか。現状のままで良い、というお答えでも
   まったく構いません。
2. 取り込む場合、1つずつ読めるようにコミットを分けた1本のPRと、小さなPRの連作、
   どちらがレビューしやすいでしょうか。
3. バージョン更新とCHANGELOGの見出しはブランチに入れています。外すのも簡単ですし、
   バージョン管理はお任せすることもできます。

最後までお読みいただきありがとうございました。どちらに転んでも、作っていただいた
ことに感謝しています。
