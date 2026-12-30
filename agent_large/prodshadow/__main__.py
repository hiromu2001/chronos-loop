"""CLI: python3 -m agent_large.prodshadow {cycle|baseline|drill|demo|all}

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
from .runner import ShadowPreflightError, preflight_shadow, run_cycle, run_demo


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
    ap.add_argument("cmd", choices=("cycle", "baseline", "drill", "demo", "all"))
    ap.add_argument("--ops", default=str(Path.home() / "agent-workspace"),
                    help="既存運用環境のルート（cycle/drill/baseline 用）")
    ap.add_argument("--state", default=None)
    ap.add_argument("--end", default=None,
                    help="省略時は実行日（ローカルTZ）")
    ap.add_argument("--approve-reference-sha256", default=None,
                    help="事前に承認した参照実装 (queue-advance.py) の SHA-256。"
                         "一致するバイト列だけを隔離して実行する")
    a = ap.parse_args(argv)
    ops = Path(a.ops)
    state = Path(a.state) if a.state else ops / "agent-large-shadow"
    out: dict = {}
    if a.cmd == "demo":
        # 新規導入デモ: 固定入力と既知の期待値。旧運用環境に依存しない。
        result = run_demo(state)
        print(f"SHADOW_DEMO ok={int(result['ok'])} "
              f"matched={result['matched']}/{result['total']}")
        return 0 if result["ok"] else 1
    if a.cmd in ("cycle", "all"):
        # 前提不足は複製・状態作成の前に、対応方法付きで止める。
        try:
            pre = preflight_shadow(ops)
        except ShadowPreflightError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if a.cmd in ("drill", "all") and not (ops / "work-queue.md").is_file():
        print(f"error: 作業キューがありません: {ops / 'work-queue.md'}。"
              "対応: 既存運用環境のルートを --ops で指定してください",
              file=sys.stderr)
        return 2
    state.mkdir(parents=True, exist_ok=True)
    rc = 0  # R09/R16: 比較失敗・切戻しドリル失敗は非0終了にする
    if a.cmd in ("cycle", "all"):
        # 参照実装は preflight で1回だけ取得したものを再利用する (二重読込なし)
        result = run_cycle(ops, state, preflight=pre,
                           approved_reference_sha256=a.approve_reference_sha256)
        out["cycle"] = result.render()
        print(result.render())
        reasons = result.failure_reasons()
        if reasons:
            rc = 1
            print("SHADOW_FAILED " + " | ".join(reasons), file=sys.stderr)
    if a.cmd in ("drill", "all"):
        try:
            d = drill(state, (ops / "work-queue.md").read_bytes())
        except Exception as exc:  # 生の例外文は出さない (型名のみ)
            d = {"ok": False, "error": type(exc).__name__,
                 "switch_generation": None, "rollback_generation": None,
                 "rejected": {}}
        out["drill"] = d
        (state / "switch-drill.json").write_text(
            json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"SWITCH_DRILL ok={int(d['ok'])} gen={d['switch_generation']}"
              f"->{d['rollback_generation']} rejected={d['rejected']}")
        if not d["ok"]:
            rc = 1
            print("SWITCH_DRILL_FAILED 切戻しドリルが成立しませんでした",
                  file=sys.stderr)
    if a.cmd in ("baseline", "all"):
        b = build_baseline(ops, Path.home(),
                           dt.date.fromisoformat(a.end) if a.end else None)
        (state / "baseline-14d.json").write_text(
            json.dumps(b, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        (state / "baseline-14d.md").write_text(
            render_baseline_md(b), encoding="utf-8")
        print(f"BASELINE window={b['window']} "
              f"feedback={b['sources']['feedback_log']['rows']} "
              f"nudge_proxy={b['nudge_proxy']['total']} "
              f"lint={b['sources']['lint_ledger']['entries']}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
