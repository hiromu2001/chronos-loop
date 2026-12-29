"""SAF-02 クラッシュ復旧: 期限切れリース回収・未完了intent照合・ロールバック実行骨格。

原則: 成否不明(unknown/intent未confirm)の外部効果は再実行せず、まず照合(reconcile)する。
旧世代(epoch)リースの回収後は epoch+1 を新世代とし、旧世代書き込みは呼び出し側で拒否する。
"""
from __future__ import annotations
import json, shutil, time
from dataclasses import dataclass, field
from pathlib import Path


def reclaim_expired_leases(leases, now: float | None = None) -> dict:
    """leases: [{lease_id, task_id, owner, epoch, expires_at, state?}]
    期限切れ(かつ未完了)のみ回収対象。有効・完了済みは残す。入力は変更しない。"""
    now = time.time() if now is None else now
    reclaimed, active = [], []
    for lease in leases or []:
        state = str(lease.get("state", "running"))
        expires = lease.get("expires_at")
        if state in ("done", "failed", "released"):
            continue
        if expires is not None and float(expires) <= now:
            reclaimed.append({**lease, "reclaimed_at": now,
                              "next_epoch": int(lease.get("epoch", 0)) + 1,
                              "action": "requeue_with_new_epoch"})
        else:
            active.append(dict(lease))
    return {"reclaimed": reclaimed, "active": active,
            "reclaimed_count": len(reclaimed), "active_count": len(active)}


def reconcile_list(intents) -> list[dict]:
    """intents: [{intent_id, task_id, state, effect?, created_at?}]
    state が intent/unknown/pending の未完了だけを照合リストにする。再実行は指示しない。"""
    out = []
    for it in intents or []:
        state = str(it.get("state", "unknown")).lower()
        if state in ("confirmed", "done", "failed", "reconciled"):
            continue
        out.append({"intent_id": it.get("intent_id", ""), "task_id": it.get("task_id", ""),
                    "state": state, "effect": it.get("effect", ""),
                    "action": "reconcile_remote_read_do_not_reexecute"})
    return out


def scan_state_dir(root, now: float | None = None) -> dict:
    """root 配下の leases.json / intents.json (あれば) を読み、回収+照合をまとめて返す。
    読めないファイルは errors に記録し、空扱いにしない。"""
    root = Path(root)
    errors, leases, intents = [], [], []
    for name, sink in (("leases.json", "leases"), ("intents.json", "intents")):
        p = root / name
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text())
            if sink == "leases":
                leases = data if isinstance(data, list) else data.get("leases", [])
            else:
                intents = data if isinstance(data, list) else data.get("intents", [])
        except (ValueError, OSError) as e:
            errors.append(f"{name}: {e}")
    rec = reclaim_expired_leases(leases, now=now)
    todo = reconcile_list(intents)
    return {"reclaimed": rec["reclaimed"], "active_leases": rec["active"],
            "reconcile": todo, "errors": errors,
            "needs_attention": bool(rec["reclaimed"] or todo or errors)}


@dataclass
class RollbackStep:
    """1手順: undo(呼び出し可能) か backup_path→target_path のファイル復元。"""
    name: str
    undo: object = None            # callable() -> None、例外で失敗
    backup_path: str = ""
    target_path: str = ""


@dataclass
class RollbackResult:
    ok: bool
    completed: list = field(default_factory=list)
    failed_step: str = ""
    error: str = ""
    remaining: list = field(default_factory=list)


def execute_rollback(steps) -> RollbackResult:
    """逆順に実行。失敗したらそこで止め、残りを報告する(無言で続行しない)。
    バックアップが無いファイル復元は失敗として扱う(捏造しない)。"""
    ordered = list(reversed(list(steps or [])))
    done = []
    for i, step in enumerate(ordered):
        try:
            if step.undo is not None:
                step.undo()
            elif step.backup_path and step.target_path:
                src = Path(step.backup_path)
                if not src.exists():
                    raise FileNotFoundError(f"バックアップなし: {src}")
                dst = Path(step.target_path)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            else:
                raise ValueError("undo も backup/target もない手順")
        except Exception as e:  # noqa: BLE001 骨格として失敗を結果に残す
            return RollbackResult(False, done, step.name, f"{type(e).__name__}: {e}",
                                  [s.name for s in ordered[i + 1:]])
        done.append(step.name)
    return RollbackResult(True, done)


def rollback_plan_from_manifest(manifest) -> list[RollbackStep]:
    """manifest: [{name, backup_path, target_path}] (JSON由来) → 手順列。"""
    return [RollbackStep(name=str(m.get("name", f"step{i}")),
                         backup_path=str(m.get("backup_path", "")),
                         target_path=str(m.get("target_path", "")))
            for i, m in enumerate(manifest or [])]
