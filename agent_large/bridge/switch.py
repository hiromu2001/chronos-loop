"""INIT-12 第5段階: 隔離複製上での書き手交代・切戻し（レビュー §6）。

今夜は隔離複製上でのみ切替と切戻しを実行する。本番切替は別判定。
- 書き手は常に1つ。非書き手への直接書込みは二重書きとして拒否（修正B）。
- 交代手順: 旧書き手の排他ロック → 最終差分を一方向複製 → 照合 →
  新しい世代（generation）を発行 → 書き手交代。
- 旧世代の書込みは拒否し変更0。
- 全ファイルは sandbox_root（一時ディレクトリ）配下のみ。本番には書かない。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .ledger_read import snapshot
from .replicate import ensure_inside_sandbox, one_way_replicate, reconcile


class DualWriteError(RuntimeError):
    """非書き手への書込み（独立二重書き）を拒否した。"""


class StaleGenerationError(RuntimeError):
    """旧世代からの書込みを拒否した。"""


class WriterLockError(RuntimeError):
    """書き手の排他を確立できない。"""


@dataclass(frozen=True)
class SwitchResult:
    writer: str                 # "legacy" | "new"
    generation: int
    revision: str
    reconciled: bool


class IsolatedSwitch:
    """隔離複製（legacy / new の2ファイル）上での切替・切戻し実験台。"""

    def __init__(self, sandbox_root: Path, initial: bytes):
        self.root = Path(sandbox_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.legacy_path = ensure_inside_sandbox(self.root / "legacy.md", self.root)
        self.new_path = ensure_inside_sandbox(self.root / "new.md", self.root)
        self._lock_path = self.root / ".writer.lock"
        self._state_path = self.root / "switch-state.json"
        # 初期状態: 旧正本が書き手、新台帳は一方向複製で作る。
        self.legacy_path.write_bytes(initial)
        one_way_replicate(snapshot(self.legacy_path), self.new_path, self.root)
        self.writer = "legacy"
        self.generation = 1
        self._save_state()

    # -- 状態 ------------------------------------------------------------
    def _save_state(self) -> None:
        self._state_path.write_text(json.dumps(
            {"writer": self.writer, "generation": self.generation}),
            encoding="utf-8")

    def _path_of(self, who: str) -> Path:
        return self.legacy_path if who == "legacy" else self.new_path

    def _other(self, who: str) -> str:
        return "new" if who == "legacy" else "legacy"

    # -- 書込み（現書き手・現世代のみ） -----------------------------------
    def write(self, who: str, generation: int, content: bytes) -> str:
        if who != self.writer:
            raise DualWriteError(
                f"{who} is not the current writer ({self.writer}); "
                "independent dual-write is forbidden")
        if generation != self.generation:
            raise StaleGenerationError(
                f"generation {generation} != current {self.generation}")
        path = self._path_of(who)
        path.write_bytes(content)
        return snapshot(path).revision

    def read(self, who: Optional[str] = None):
        """共通読取経由で読む（既定は現書き手）。"""
        return snapshot(self._path_of(who or self.writer))

    # -- 交代 ------------------------------------------------------------
    def _handover(self, to: str) -> SwitchResult:
        if to == self.writer:
            raise WriterLockError(f"{to} is already the writer")
        # 旧書き手の排他を確立（ロック取得失敗時は交代しない）。
        try:
            fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise WriterLockError("writer lock already held") from exc
        try:
            src = snapshot(self._path_of(self.writer))
            one_way_replicate(src, self._path_of(to), self.root)
            report = reconcile(src, snapshot(self._path_of(to)))
            if not report.ok:
                raise WriterLockError(f"reconciliation failed: {report}")
            self.writer = to
            self.generation += 1
            self._save_state()
            return SwitchResult(to, self.generation, src.revision, True)
        finally:
            os.close(fd)
            self._lock_path.unlink(missing_ok=True)

    def switch_to_new(self) -> SwitchResult:
        return self._handover("new")

    def rollback_to_legacy(self) -> SwitchResult:
        return self._handover("legacy")
