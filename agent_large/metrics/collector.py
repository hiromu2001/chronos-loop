"""INIT-11 評価計測の開始・継続: 実キュー/台帳のスナップショットを追記式に記録する。

原則（レビュー §15）:
- 絶対件数が主指標。催促発言は実会話ログが注入されるまで「未測定」のまま
  （0 と偽らない）。注入経路は aggregate_kpi(classifications=...)。
- 記録は追記のみ（JSONL）。過去行は書き換えない。初回行が基準値（ベースライン）。
- 実データ記録は Public Core の外（既定 ~/agent-workspace/agent-large-live/metrics/）。
- 安全系カウンタは実測が注入された時だけ数える。ここでは台帳の成否不明効果数を
  実測値として記録し、危険な二重実行等の事故件数は未測定のままにする。
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .kpi import aggregate_kpi

CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_STATE = (Path.home() / "agent-workspace" / "agent-large-live"
                 / "metrics" / "snapshots.jsonl")
DEFAULT_QUEUE = Path.home() / "agent-workspace" / "work-queue.md"


def snapshot(queue_path: str | Path = DEFAULT_QUEUE,
             ledger_db: str | Path | None = None,
             now: float | None = None) -> dict:
    """現在の実状態を1回分計測する（書き込みはしない）。"""
    from ..ui.live import parse_work_queue

    ts = float(time.time() if now is None else now)
    tasks, warnings = parse_work_queue(Path(queue_path).read_text(encoding="utf-8"))
    by_state: dict[str, int] = {}
    by_domain: dict[str, int] = {}
    for t in tasks:
        by_state[t.state] = by_state.get(t.state, 0) + 1
        by_domain[t.domain] = by_domain.get(t.domain, 0) + 1
    record: dict = {
        "ts": ts,
        "iso": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
        "source": {"queue": str(queue_path), "ledger_db": str(ledger_db) if ledger_db else None},
        "queue": {"task_total": len(tasks), "by_state": by_state,
                  "by_domain": by_domain, "parse_warnings": len(warnings)},
        "ledger": None,
    }
    if ledger_db:
        from ..kernel import Ledger, TwoPhaseRunner

        ledger = Ledger(str(ledger_db))
        effects = TwoPhaseRunner(ledger).list_effects()
        record["ledger"] = {
            "revision": ledger.revision(),
            "chain_ok": ledger.verify_chain()["ok"],
            "task_total": len(ledger.list_tasks()),
            "effects_by_status": {
                s: sum(1 for e in effects if e["status"] == s)
                for s in sorted({e["status"] for e in effects})},
            "unresolved_effects": sum(
                1 for e in effects if e["status"] in ("intent", "unknown")),
        }
    # KPI: 催促・夜間成果・着手遅延は実入力が来るまで未測定（None）。
    report = aggregate_kpi()
    record["kpi"] = {m.name: m.value for m in report.metrics}
    # 実会話ログ未注入の催促絶対件数は 0 ではなく未測定（水増し・過小申告の両方を防ぐ）
    record["kpi"]["催促発言数(絶対件数)"] = None
    record["kpi_unmeasured"] = sorted(
        {m.name for m in report.metrics if not m.measured} | {"催促発言数(絶対件数)"})
    return record


def record_snapshot(state_path: str | Path = DEFAULT_STATE, **kwargs) -> dict:
    """スナップショットを追記し、基準値（初回）との差分を返す。"""
    state = Path(state_path).resolve()
    if state == CORE_DIR or CORE_DIR in state.parents:
        raise ValueError(f"実データ計測記録を Public Core 内へ置かない: {state}")
    record = snapshot(**kwargs)
    history = read_snapshots(state)
    record["seq"] = len(history) + 1
    record["is_baseline"] = not history
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"record": record, "diff_vs_baseline": diff(history[0], record) if history else None,
            "state_path": str(state)}


def read_snapshots(state_path: str | Path = DEFAULT_STATE) -> list[dict]:
    path = Path(state_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def diff(baseline: dict, current: dict) -> dict:
    """基準値との差分（絶対件数）。"""
    def delta(a: dict, b: dict) -> dict:
        return {k: b.get(k, 0) - a.get(k, 0) for k in sorted(set(a) | set(b))}

    return {
        "elapsed_days": round((current["ts"] - baseline["ts"]) / 86400, 3),
        "task_total_delta": current["queue"]["task_total"] - baseline["queue"]["task_total"],
        "by_state_delta": delta(baseline["queue"]["by_state"], current["queue"]["by_state"]),
        "by_domain_delta": delta(baseline["queue"]["by_domain"], current["queue"]["by_domain"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="評価計測スナップショット記録（追記のみ）")
    ap.add_argument("--queue", default=str(DEFAULT_QUEUE))
    ap.add_argument("--ledger-db", default=None)
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    args = ap.parse_args(argv)
    result = record_snapshot(args.state, queue_path=args.queue, ledger_db=args.ledger_db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
