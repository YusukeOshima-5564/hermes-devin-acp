# Upstream PR draft

> Follows the repository's `.github/pull_request_template.md` (Summary /
> Verification). Japanese translation follows the English.
> Open only after the proposal issue has an answer.

## Title (EN)

feat: opt-in resident ACP transport and session continuation

## Body (EN)

## Summary

Thanks for the provider — I've been using it daily. I kept running into the per-turn
overhead below and ended up fixing it for my own use; this PR just offers it in case
it's useful to you too, and it's perfectly fine to leave it in my fork instead.

Every turn currently pays for a fresh `devin acp` process, an `initialize` handshake,
a new session, and the whole transcript. The change adds three things, all opt-in, so
the default path is unchanged:

1. **Resident transport** (`HERMES_DEVIN_ACP_RESIDENT=1`): one process per
   (command, args, cwd, auth) key, `initialize` once, a session per turn. Bounded
   by `HERMES_DEVIN_ACP_MAX_PROCESSES` (default 4, LRU) and
   `HERMES_DEVIN_ACP_IDLE_TIMEOUT` (default 900 s). Unknown outcomes (timeout,
   crash, cancel) retire the process instead of retrying it.
2. **Session continuation** (`HERMES_DEVIN_ACP_SESSION_REUSE=1`): the session is
   kept and receives only the messages it has not seen; the assistant reply it
   produced is never re-sent. Model, workspace, tool schema, system instruction,
   edited/compressed history, a failed turn, a restarted process, or four
   consecutive continuations each open a fresh session with the full history.
3. **Permission pass-through** (`permission_mode` setting or
   `HERMES_DEVIN_ACP_PERMISSION_MODE`): forwarded as the CLI's own global
   `--permission-mode`. `normal` (the default) passes no flag, and
   `auto_approve_permissions` stays empty, so Hermes still answers every
   `session/request_permission` with `cancelled` unless the user opts in.

Measured on Windows 11 / Devin CLI `3000.16.16` / `swe-2-1-medium`, three turns:

| Transport | Process starts | ACP requests | Characters sent |
|---|---|---|---|
| current | 3 | — | 451 / 542 / 1020 |
| resident | 1 | `initialize` 1, `session/new` 3 | 451 / 542 / 1020 |
| resident + continuation | 1 | `initialize` 1, `session/new` 2 | 451 / 154 / 1020 |

No speed-up is claimed: the same prompt ranged 3.2–20.8 s across runs (n=3) and the
model's thinking time dominates. What improves deterministically is process
starts, handshakes and characters sent. Full report in `docs/e2e-report.md`.

The commits are grouped so they can be read one at a time:

| Commit | What it adds |
|---|---|
| `test: measure the stateless ACP baseline` | JSONL turn log in the fake CLI, `tests/acp_measure.py` |
| `feat: reuse one devin acp process across turns` | resident transport |
| `feat: continue a conversation's ACP session` | session registry and the reuse verdict |
| `feat: send a continuing session only what it has not seen` | `render_delta`, fingerprints |
| `feat: recover, cancel and bound the resident transport` | recovery, cancel, idle/LRU bounds |
| `feat: permission modes and an opt-in permission answer` | `--permission-mode`, permission reply |
| `feat: stream session/update chunks to a caller that asks for them` | chunk forwarding |
| `feat: real E2E harness, measurements and release prep` | `scripts/e2e_real.py`, report, docs |

The branch is `upstream/opt-in-transport` on my fork — [full diff](https://github.com/raffr85/hermes-devin-acp/compare/main...YusukeOshima-5564:upstream/opt-in-transport).

## Verification

- [x] `pytest -q` — 154 passed, 2 skipped (Windows, Hermes `1.0.0+251`)
- [x] `bash -n install.sh uninstall.sh`
- [x] `shellcheck install.sh uninstall.sh`
- [x] `ruff check .`
- [x] Documentation updated when user-facing behavior changed — README
      (resident, permissions, streaming, troubleshooting), CHANGELOG,
      `docs/latency-baseline.md`, `docs/e2e-report.md`
- [x] No credentials, private code, or session data included — the fake CLI's
      token strings are test fixtures that assert they never reach a log

CI: ubuntu/macOS/Windows across Python 3.10–3.13, `hermes-integration` against
both `main` and the pinned `v0.23.2`, plus `shellcheck`.

With no environment variable and no setting, argv stays `acp --model <id>`,
one process per turn, one session per turn, and the prompt is the full history —
pinned by `tests/test_provider.py` and `tests/test_acp_mock.py`.

---

## タイトル（日本語訳）

feat: オプトインの常駐ACPトランスポートとセッション継続

## 本文（日本語訳）

### 概要

プロバイダを毎日使わせていただいています。下記のターン毎のオーバーヘッドが
気になって自分のために直したもので、よかったら使っていただけるかと思い提案して
います（フォークに置いたままで構いません）。現状は毎ターン、新しい `devin acp`
プロセス・`initialize` ハンドシェイク・新規セッション・全会話履歴の送信を
払っています。3点を追加します（すべてオプトインで、既定経路は不変）。

1. **常駐トランスポート**（`HERMES_DEVIN_ACP_RESIDENT=1`）: (command, args, cwd,
   認証) 単位で1プロセス、`initialize` は1回、セッションはターン毎。上限は
   `HERMES_DEVIN_ACP_MAX_PROCESSES`（既定4・LRU）と
   `HERMES_DEVIN_ACP_IDLE_TIMEOUT`（既定900秒）。結果不明（タイムアウト・
   クラッシュ・キャンセル）は再試行せずプロセスを退役させます。
2. **セッション継続**（`HERMES_DEVIN_ACP_SESSION_REUSE=1`）: セッションを保持し、
   未送信のメッセージだけを送ります。自分が生成した回答は再送しません。モデル・
   ワークスペース・ツール定義・システム指示・履歴の編集/圧縮・失敗ターン・
   プロセス再起動・連続4回の継続では、全履歴付きで新しいセッションを開きます。
3. **権限のパススルー**（`permission_mode` 設定または
   `HERMES_DEVIN_ACP_PERMISSION_MODE`）: CLI自身のグローバル
   `--permission-mode` として渡します。既定 `normal` はフラグを渡さず、
   `auto_approve_permissions` も空なので、利用者が明示しない限り Hermes は
   従来どおり `cancelled` を返します。

計測値は上の表のとおり（Windows 11 / Devin CLI `3000.16.16` /
`swe-2-1-medium`、3ターン）。**速度向上は主張しません**: 同一プロンプトで
3.2〜20.8秒のばらつき（n=3）があり、モデルの思考時間が支配的です。確実に改善する
のはプロセス起動・ハンドシェイク・送信文字数です。詳細は `docs/e2e-report.md`。

コミットは1つずつ読めるように分割しています（上の表）。

### 検証

- [x] `pytest -q` — 154 passed / 2 skipped（Windows、Hermes `1.0.0+251`）
- [x] `bash -n install.sh uninstall.sh`
- [x] `shellcheck install.sh uninstall.sh`
- [x] `ruff check .`
- [x] 利用者向け挙動が変わる箇所のドキュメント更新（README / CHANGELOG /
      `docs/latency-baseline.md` / `docs/e2e-report.md`）
- [x] 認証情報・私有コード・セッションデータを含まない（偽CLIのトークン文字列は
      「ログに出ないこと」を検証するテスト用フィクスチャ）

CI: ubuntu/macOS/Windows × Python 3.10–3.13、`main` と `v0.23.2` 双方の
`hermes-integration`、`shellcheck`。

環境変数も設定も入れなければ、argv は `acp --model <id>` のまま、プロセスは
ターン毎、セッションはターン毎、プロンプトは全履歴です（`tests/test_provider.py`
と `tests/test_acp_mock.py` で固定）。
