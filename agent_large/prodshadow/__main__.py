"""CLI: python3 -m agent_large.prodshadow {cycle|baseline|drill|all}

書込み先は状態Dir（既定 ops/agent-large-shadow/）のみ。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from ..bridge import DualWriteError, IsolatedSwitch, StaleGenerationError
from .baseline import build_baseline, render_baseline_md
from .runner import run_cycle


def drill(state_dir: Path, queue_bytes: bytes) -> dict:
    """隔離複製上で切替→切戻し→旧世代/二重書き拒否を実証する。"""
    root = state_dir / "switch-drill"
    sw = IsolatedSwitch(root, queue_bytes)
    gen0 = sw.generation
    r1 = sw.switch_to_new()
    rejected = {"dual_write": 0, "stale_generation": 0}
    try:
        sw.write("legacy", r1.generation, b"dual")
    except DualWriteError:
        rejected["dual_write"] += 1
    try:
        sw.write("new", gen0, b"stale")
    except StaleGenerationError:
        rejected["stale_generation"] += 1
    r2 = sw.rollback_to_legacy()
    ok = (r1.reconciled and r2.reconciled and sw.writer == "legacy"
          and rejected == {"dual_write": 1, "stale_generation": 1}
          and sw.read().raw == queue_bytes)
    return {"ok": ok, "switch_generation": r1.generation,
            "rollback_generation": r2.generation, "rejected": rejected,
            "final_writer": sw.writer, "reconciled": r1.reconciled and r2.reconciled}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("cycle", "baseline", "drill", "all"))
    ap.add_argument("--ops", default=str(Path.home() / "agent-workspace"))
    ap.add_argument("--state", default=None)
    ap.add_argument("--end", default="2030-01-15")
    a = ap.parse_args(argv)
    ops = Path(a.ops)
    state = Path(a.state) if a.state else ops / "agent-large-shadow"
    state.mkdir(parents=True, exist_ok=True)
    out: dict = {}
    if a.cmd in ("cycle", "all"):
        result = run_cycle(ops, state)
        out["cycle"] = result.render()
        print(result.render())
    if a.cmd in ("drill", "all"):
        d = drill(state, (ops / "work-queue.md").read_bytes())
        out["drill"] = d
        (state / "switch-drill.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"SWITCH_DRILL ok={int(d['ok'])} gen={d['switch_generation']}"
              f"->{d['rollback_generation']} rejected={d['rejected']}")
    if a.cmd in ("baseline", "all"):
        b = build_baseline(ops, Path.home(),
                           dt.date.fromisoformat(a.end))
        (state / "baseline-14d.json").write_text(
            json.dumps(b, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        (state / "baseline-14d.md").write_text(
            render_baseline_md(b), encoding="utf-8")
        print(f"BASELINE window={b['window']} "
              f"feedback={b['sources']['feedback_log']['rows']} "
              f"nudge_proxy={b['nudge_proxy']['total']} "
              f"lint={b['sources']['lint_ledger']['entries']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
