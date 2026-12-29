"""INIT-12 第1段階: キュー読取・書込経路の棚卸し（レビュー §6）。

対象パス一覧をデータとして持ち、実ファイルは読取専用で存在確認のみ行う
（内容は読まない・書かない）。事前レビューが挙げた5経路に限定せず、レビュー指定の
9経路＋正本データ＋間接経路の受け皿を持つ。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional


class RouteKind(str, Enum):
    READER = "読取"
    WRITER = "書込"
    READ_WRITE = "読取・書込"
    CANONICAL_DATA = "正本データ"
    INDIRECT = "間接(シェル/監視)"


@dataclass(frozen=True)
class RouteEntry:
    rel_path: str               # ops/ からの相対パス
    kind: RouteKind
    note: str = ""


# レビュー §6 第1段階の最低調査対象（9経路）＋正本データ。
QUEUE_ROUTES: tuple[RouteEntry, ...] = (
    RouteEntry("work-queue.md", RouteKind.CANONICAL_DATA, "既存キューの正本"),
    RouteEntry("queuectl.py", RouteKind.READ_WRITE, "キュー操作CLI"),
    RouteEntry("queue-advance.py", RouteKind.READ_WRITE, "毎時advance"),
    RouteEntry("never-stop-check.py", RouteKind.READER, "整合性検査"),
    RouteEntry("tier3-frontload-check.sh", RouteKind.INDIRECT, "先取り確認シェル"),
    RouteEntry("harness/observe.py", RouteKind.READER, "ハーネス観測"),
    RouteEntry("harness/driver.py", RouteKind.READ_WRITE, "ハーネス駆動"),
    RouteEntry("harness/rollout.py", RouteKind.READ_WRITE, "限定自動化の展開"),
    RouteEntry("harness/fullauto.py", RouteKind.READ_WRITE, "全自動経路"),
    RouteEntry("harness/queue_update.py", RouteKind.WRITER, "キュー更新"),
)


@dataclass(frozen=True)
class ExistenceResult:
    entry: RouteEntry
    exists: bool
    is_file: bool


def check_existence(
    ops_root: Path,
    routes: Iterable[RouteEntry] = QUEUE_ROUTES,
) -> list[ExistenceResult]:
    """存在確認のみ（stat）。内容は読まない。"""
    results = []
    for entry in routes:
        p = Path(ops_root) / entry.rel_path
        results.append(ExistenceResult(entry, p.exists(), p.is_file()))
    return results


def missing_routes(results: Iterable[ExistenceResult]) -> list[RouteEntry]:
    return [r.entry for r in results if not r.exists]


def with_indirect_routes(
    extra_rel_paths: Iterable[str],
    base: Iterable[RouteEntry] = QUEUE_ROUTES,
) -> tuple[RouteEntry, ...]:
    """間接的にキューを読むシェル・監視処理を棚卸しへ追加する受け皿。"""
    known = {e.rel_path for e in base}
    added = tuple(
        RouteEntry(p, RouteKind.INDIRECT, "間接経路(追加調査分)")
        for p in extra_rel_paths if p not in known
    )
    return tuple(base) + added
