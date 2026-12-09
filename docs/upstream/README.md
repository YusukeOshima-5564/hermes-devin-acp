# Upstream PR 準備物

このディレクトリはフォーク側の下準備で、上流PRには含めない（`upstream/opt-in-transport`
ブランチは `38cb230` で切ってあるので、ここのファイルは入らない）。

| ファイル | 用途 |
|---|---|
| `proposal-issue.md` | 上流に**最初に**出す提案issue（英語＋日本語訳） |
| `pr-body.md` | 提案が通った後のPR本文（リポジトリのテンプレート準拠＋日本語訳） |

## ブランチ

```text
upstream/opt-in-transport   = 38cb230（upstream/main bc46280 から fast-forward 可能）
  upstream/main..upstream/opt-in-transport = 14コミット / 27ファイル / +4695 −51
```

`git merge-base --is-ancestor upstream/main upstream/opt-in-transport` が真なので、
上流の現行 main に対してそのまま差分が出る（rebase不要）。

## 実行手順（承認後に1段ずつ）

```bash
# 1. フォークへブランチをpush（公開だが自分のfork・削除で戻せる）
cd C:/dev/hermes-devin-acp_myrepo
git push -u origin upstream/opt-in-transport

# 2. 提案issue（上流リポジトリへの書き込み＝公開）
gh issue create --repo raffr85/hermes-devin-acp   --title "Proposal: opt-in resident transport and session continuation to cut per-turn ACP overhead"   --body-file docs/upstream/proposal-issue.md

# 3. 合意後にPR（本文の先頭は英語、日本語訳は後半）
gh pr create --repo raffr85/hermes-devin-acp   --head YusukeOshima-5564:upstream/opt-in-transport --base main   --title "feat: opt-in resident ACP transport and session continuation"   --body-file docs/upstream/pr-body.md
```

## 提出前チェック（実行済み）

- `ruff check .` → All checks passed
- `pytest -q` → 154 passed, 2 skipped
- `bash -n install.sh uninstall.sh` → OK
- `shellcheck install.sh uninstall.sh` → OK
- 差分に実クレデンシャルなし（`ghp_...` は「漏れないこと」を検証するテスト用の偽トークン）
