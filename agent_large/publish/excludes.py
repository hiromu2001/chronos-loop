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
import os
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
                                 "agent-large-shadow",
                                 # P0-09: 証拠・成果物・対話本文・停止記録・スキル取得物は
                                 # 非公開領域。ドット始まりでも明示的に除外する。
                                 ".chronos-evidence", ".chronos-artifacts",
                                 ".chronos-private", "skill-fetch", "skill-cache",
                                 "dialogue-logs"})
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
    # P0-09: 停止記録・操作ジャーナル・承認保留・対話本文・スキル取得結果
    "disabled.json", "DISABLED", "DISABLED.fullauto",
    "DISABLED.domain.*", "DISABLED.skill.*",
    ".killswitch-generation", ".killswitch.lock", ".profile.lock",
    "meta.local.*", "operation-journal*", "pending.local.*",
    "dialogue-*.json*", "dialogue-*.md", "*-prompt.md", "*-answer.md",
    "stop-*.json", "manifest-*.json", "skill-manifest*.json", "*.evidence.json",
    ".chronos-ledger-registry.json",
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


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _has_excluded_below_root(resolved: Path, trusted_root: Path | None) -> bool:
    """公開リポジトリ (または trusted_root) より上位の祖先ディレクトリ名だけで
    除外名一致と誤判定しないように、検査対象の末尾側だけを見る (P0-09)。"""
    if trusted_root is not None:
        base = Path(os.path.realpath(os.fspath(trusted_root)))
        try:
            rel = resolved.relative_to(base)
        except ValueError:
            return False
        return any(part in EXCLUDED_DIR_NAMES for part in rel.parts)
    try:
        rel = resolved.relative_to(_REPO_ROOT)
        return any(part in EXCLUDED_DIR_NAMES for part in rel.parts)
    except ValueError:
        # リポジトリ外のパス (テストの一時ディレクトリ等): 最上位の親ディレクトリ
        # 群 (/tmp/private 等) に惑わされないよう、末尾3階層だけを見る。
        tail = resolved.parts[-3:]
        return any(part in EXCLUDED_DIR_NAMES for part in tail)


def _require_private_overlay_if_in_repo(resolved: Path) -> None:
    """実体パスが公開リポジトリ配下なら、リポジトリ直下の Private Overlay
    (private / overlay 等) の中に限って許可する。それ以外は拒否する。

    Private Overlay の中でも、最終的な実体が配布対象 (除外名を含まない公開側の
    ディレクトリ) へ移っていないことを、呼出元が最終候補に対して再確認する。"""
    try:
        rel_repo = resolved.relative_to(_REPO_ROOT)
    except ValueError:
        return
    if not (rel_repo.parts and rel_repo.parts[0] in PRIVATE_DIR_NAMES):
        raise ValueError("保存先が公開リポジトリ配下のため拒否する")


def private_store_path(path, default_dir: str = "dialogue-logs", *,
                       trusted_root=None) -> Path:
    """原文・対話本文などの保存先を信頼済み非公開ルート配下に限定する (PRE-C09)。

    - ``trusted_root`` (信頼済み非公開ルート) の指定が必須。未指定の任意
      パスは、末尾に除外名 (dialogue-logs 等) を付けても許可しない。
    - 実体パス (symlink・``..`` 解決後) が trusted_root 配下でなければ拒否。
    - 公開リポジトリ配下は、除外名があっても原則拒否する。例外は
      trusted_root 自体がリポジトリ直下の Private Overlay
      (private / overlay 等) 配下にある場合だけ。
    - trusted_root 配下でも除外ディレクトリ名が無ければ ``default_dir``
      を下に付け、その実体も同じ検査を通す。"""
    if trusted_root is None:
        raise ValueError(
            "保存先には信頼済み非公開ルート (trusted_root) の指定が必須")
    if not default_dir or "/" in str(default_dir) or "\\" in str(default_dir) \
            or str(default_dir) in (".", ".."):
        raise ValueError(f"不正な既定ディレクトリ名: {default_dir!r}")
    base = Path(os.path.realpath(os.fspath(trusted_root)))
    # 信頼済みルート自体が公開リポジトリ配下なら、Private Overlay 直下
    # (repo/private/... 等) でなければ信頼しない。
    try:
        base_rel = base.relative_to(_REPO_ROOT)
    except ValueError:
        base_rel = None
    if base_rel is not None and not (
            base_rel.parts and base_rel.parts[0] in PRIVATE_DIR_NAMES):
        raise ValueError(
            "信頼済み非公開ルートが公開リポジトリ配下のため拒否する")
    resolved = Path(os.path.realpath(os.fspath(path)))
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError(
            "保存先が信頼済み非公開ルートの外のため拒否する") from exc
    # 公開リポジトリ配下 (Private Overlay 例外を除く) は除外名があっても拒否。
    _require_private_overlay_if_in_repo(resolved)
    if _has_excluded_below_root(resolved, base):
        return resolved
    # 見かけ上は非公開領域 (private/link 等) でも実体が非公開領域の外へ
    # 解決される場合は、末尾に除外名を付けて許可しない (PRE-C09)。
    lexical = Path(os.path.abspath(os.fspath(path)))
    try:
        lexical_rel = lexical.relative_to(base)
    except ValueError:
        lexical_rel = None
    if lexical_rel is not None and any(
            part in EXCLUDED_DIR_NAMES for part in lexical_rel.parts):
        raise ValueError(
            "保存先が非公開領域の外 (リンク先) へ解決されるため拒否する")
    candidate = Path(os.path.realpath(os.fspath(resolved / default_dir)))
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(
            "保存先が信頼済み非公開ルートの外のため拒否する") from exc
    # 既定ディレクトリを付けた最終候補にも、リポジトリ配下の判定をやり直す。
    # 信頼ルートがリポジトリの祖先のとき、付加したディレクトリがリンクで
    # リポジトリ内の別の除外名ディレクトリ (公開領域側) へ移れる経路を閉じる。
    _require_private_overlay_if_in_repo(candidate)
    if not _has_excluded_below_root(candidate, base):
        raise ValueError(
            "保存先の実体が非公開領域として解決できないため拒否する")
    return candidate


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
