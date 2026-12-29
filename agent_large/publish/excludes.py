"""PUB-01 除外条件の単一の正本。

`.gitignore` とクリーン抽出(extractor)は、ここで定義した同じ一覧から作る。
`.gitignore` を手で編集して食い違わせると tests/test_publish_excludes.py が落ちる。
再生成: ``python3 -m agent_large.publish.excludes --write <.gitignore のパス>``

分類:
- 履歴・キャッシュ・仮想環境 / 個人設定 (Private Overlay) / 秘密ファイル
- 実行時の生成物: 実行ログ・台帳・承認状態・ダッシュボード生成物・計測結果・観測状態
- データ・バイナリ拡張子 (許可リスト指定が無い限り公開に含めない)
"""
from __future__ import annotations

import sys
from pathlib import Path

from .scanner import (DATA_SUFFIXES, FORBIDDEN_DIR_NAMES, FORBIDDEN_NAME_PATTERNS,
                      SKIP_DIRS)

# Private Overlay 側とみなすディレクトリ名
PRIVATE_DIR_NAMES = frozenset({"private", "overlay", "private_overlay",
                               "private-overlay", "overlay.private"})
# 実行時に生成されるディレクトリ(ログ・台帳・承認状態・ダッシュボード・計測・観測状態)
GENERATED_DIR_NAMES = frozenset({"logs", "state", "runtime", "dashboard", "transcripts",
                                 "metrics-out", "approvals", "shadow-state",
                                 "quickstart-out", "agent-large-live",
                                 "agent-large-shadow"})
EXCLUDED_DIR_NAMES = frozenset(SKIP_DIRS | FORBIDDEN_DIR_NAMES | PRIVATE_DIR_NAMES
                               | GENERATED_DIR_NAMES)

# 個人設定
PRIVATE_FILE_PATTERNS = ("*.local.json", "*.local.yaml", "*.local.yml",
                         "config/*.local.json", "*.private.*")
# 実行時の生成ファイル
GENERATED_FILE_PATTERNS = (
    "*.pyc", "*.pyo", "*.pyd", "*.log", "*.jsonl", "*.lock", "*.tmp",
    "approval-tokens.json", "dashboard.html", "dashboard.json", "latest.json",
    "switch-state.json", "switch-drill.json", "baseline-14d.*", "next-actions.shadow.md",
    "episodic.jsonl", "semantic.json", "procedural.json", "canonical.json",
    # ライブ出力・作業キュー正本と複製（配布サンプルは専用名を使う）
    "digest-morning.md", "digest-evening.md",
    "work-queue.md", "work-queue.replica.md", "*.replica.md",
    # SQLite 本体は DATA_SUFFIXES 側。付随ファイルも残さない
    "*.sqlite-wal", "*.sqlite-shm", "*.sqlite-journal",
    "*.sqlite3-wal", "*.sqlite3-shm", "*.sqlite3-journal",
    "*.db-wal", "*.db-shm", "*.db-journal",
)
DATA_FILE_PATTERNS = tuple(sorted("*" + s for s in DATA_SUFFIXES))

EXCLUDED_FILE_PATTERNS = tuple(dict.fromkeys(
    tuple(FORBIDDEN_NAME_PATTERNS) + PRIVATE_FILE_PATTERNS + GENERATED_FILE_PATTERNS))


def render_gitignore_lines() -> list[str]:
    """.gitignore の本体行(コメント・空行を除く)。順序は固定。"""
    lines = [f"{d}/" for d in sorted(EXCLUDED_DIR_NAMES)]
    lines += list(EXCLUDED_FILE_PATTERNS)
    lines += list(DATA_FILE_PATTERNS)
    return list(dict.fromkeys(lines))


def render_gitignore() -> str:
    header = ("# 生成元: agent_large/publish/excludes.py (クリーン抽出と同じ一覧)。\n"
              "# 手で編集せず `python3 -m agent_large.publish.excludes --write .gitignore` で再生成。\n")
    return header + "\n".join(render_gitignore_lines()) + "\n"


def gitignore_entries(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write":
        Path(sys.argv[2]).write_text(render_gitignore(), encoding="utf-8")
    else:
        sys.stdout.write(render_gitignore())
