"""INIT-12 第3・4段階: 一方向複製と照合（レビュー §6、修正B）。

独立した二重書きは禁止。既存正本の確定結果から新台帳へ一方向に複製し、
全対象行一致・対象外バイト一致・未確定操作ゼロを照合する。
書込み先は呼び出し側が指定する隔離領域（sandbox_root）配下のみ許可し、
本番キューへは構造的に書けない。
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from .ledger_read import Snapshot, default_is_target, snapshot


class OutsideSandboxError(RuntimeError):
    """隔離領域の外への書込みを拒否した。"""


def ensure_inside_sandbox(dest: Path, sandbox_root: Path) -> Path:
    dest_resolved = Path(dest).resolve()
    root_resolved = Path(sandbox_root).resolve()
    if dest_resolved != root_resolved and root_resolved not in dest_resolved.parents:
        raise OutsideSandboxError(f"{dest} is outside sandbox {sandbox_root}")
    return dest_resolved


@dataclass(frozen=True)
class ReplicationReceipt:
    dest: str
    revision: str
    size: int


def one_way_replicate(
    source: Snapshot,
    dest: Path,
    sandbox_root: Path,
) -> ReplicationReceipt:
    """確定済みスナップショットを一方向複製する（原子的に置換）。"""
    dest = ensure_inside_sandbox(Path(dest), Path(sandbox_root))
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".replicate-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(source.raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    # 複製結果を読み戻して世代一致を確認する（書けたつもりにしない）。
    check = snapshot(dest, revision=source.revision)
    return ReplicationReceipt(str(dest), check.revision, len(check.raw))


@dataclass(frozen=True)
class Reconciliation:
    target_lines_match: bool
    non_target_bytes_match: bool
    pending_ops: int
    target_line_count: int
    mismatched_target_lines: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return (self.target_lines_match and self.non_target_bytes_match
                and self.pending_ops == 0)


def reconcile(
    source: Snapshot,
    replica: Snapshot,
    *,
    is_target: Callable[[str], bool] = default_is_target,
    pending_ops: Iterable[str] = (),
) -> Reconciliation:
    """照合: 全対象行一致（順序含む）・対象外バイト一致・未確定ゼロ。"""
    src_targets = source.target_lines(is_target)
    dst_targets = replica.target_lines(is_target)
    mismatched = tuple(
        i for i in range(max(len(src_targets), len(dst_targets)))
        if (src_targets[i] if i < len(src_targets) else None)
        != (dst_targets[i] if i < len(dst_targets) else None)
    )
    return Reconciliation(
        target_lines_match=not mismatched,
        non_target_bytes_match=(
            source.non_target_bytes(is_target)
            == replica.non_target_bytes(is_target)),
        pending_ops=len(list(pending_ops)),
        target_line_count=len(src_targets),
        mismatched_target_lines=mismatched,
    )
