#!/usr/bin/env python3
"""実データなしで完結するクイックスタート(外部送信・公開・課金なし)。

使い方(リポジトリのルートで):
    PYTHONDONTWRITEBYTECODE=1 python3 -B examples/quickstart.py [--out quickstart-out]

やること(すべて examples/ の架空入力だけを使う):
  1. config/domains.example.json の7分野設定をアダプタへ渡し、架空の観測から提案を出す
  2. 安全ゲートに架空の要求を通し、期待どおり ALLOW / HOLD / HARD_DENY になるか確かめる
  3. 二相ランナーで、外部効果は承認トークンなしでは実行されないことを確かめる
  4. 作業キュー例から一覧画面・朝夜ダイジェストを生成し、計測スナップショットを1回記録する
期待と違う結果があれば終了コード1で終わる。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_large.domains import all_adapters  # noqa: E402
from agent_large.kernel import Ledger, TwoPhaseRunner  # noqa: E402
from agent_large.metrics.collector import record_snapshot  # noqa: E402
from agent_large.safety import ApprovalTokenStore, classify  # noqa: E402
from agent_large.ui.live import generate_live_outputs  # noqa: E402

EXAMPLES = ROOT / "examples"


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def step_domains(log) -> bool:
    config = _load(ROOT / "config" / "domains.example.json")
    observations = _load(EXAMPLES / "observations.example.json")
    adapters = all_adapters({d["id"]: d["thresholds"] for d in config["domains"]})
    ok = set(adapters) == {k for k in observations if not k.startswith("_")}
    log(f"[1/4] 分野アダプタ {len(adapters)} 件 (設定例から注入)")
    for domain_id, adapter in adapters.items():
        obs = adapter.normalize(observations[domain_id])
        proposals = adapter.propose(obs)
        top = (f"{proposals[0].action} (優先度 {proposals[0].priority:.0f}, "
               f"ゲート {proposals[0].gate.decision})") if proposals else "提案なし"
        log(f"      {domain_id:9s} -> {top}")
    return ok


def step_gate(log) -> bool:
    cases = _load(EXAMPLES / "gate-requests.example.json")
    ok = True
    log(f"[2/4] 安全ゲート {len(cases)} 件")
    for case in cases:
        decision = classify(case["request"]).decision
        match = decision == case["expect"]
        ok &= match
        log(f"      {'OK' if match else 'NG'} {decision:20s} {case['name']}")
    return ok


def step_runner(work: Path, log) -> bool:
    """二相ランナー。公開版は外部実行をコード上で保留する (実行0回)。

    承認トークンを付けた外部操作 (公開) でも、関数は一度も呼ばれず台帳も書かない。
    外部効果を持たない登録済み組み込み処理 (local_only) だけが実行できる。"""
    ledger = Ledger(str(work / "ledger.db"))
    runner = TwoPhaseRunner(ledger)
    store = ApprovalTokenStore(work / "tokens")
    calls: list[str] = []

    ext_effect = lambda: calls.append("external")  # 外部操作の模擬 (呼ばれない)

    action = {"action": "publish", "destination": "public", "payload": {"repo": "demo"}}
    op = ("public", "demo-task", "publish", "demo-publish-001")  # 業務上の操作ID
    token = store.issue_for_action(action, "公開")
    held = runner.run("demo-task", {"v": 1}, ext_effect, gate_action=action,
                      approval_store=store, approval_token=token,
                      operation_key=op)
    from agent_large.kernel.builtins import register_local_recorder
    effect = register_local_recorder(runner, calls)
    local = runner.run("demo-local", {"v": 1}, effect, local_only=True)
    log("[3/4] 二相ランナー")
    log(f"      外部操作 (承認トークンあり) -> {held['status']} (実行回数 0)")
    log(f"      ローカル組み込み処理 -> {local['status']} (実行回数 {len(calls)})")
    return held["status"] == "external_execution_held" \
        and local["status"] == "confirmed" and calls == ["run"]


def step_ui_metrics(out: Path, log) -> bool:
    queue = EXAMPLES / "work-queue.example.md"
    result = generate_live_outputs(queue, out, date_label="2030-01-15")
    snap = record_snapshot(out / "metrics" / "snapshots.jsonl", queue_path=queue)
    files_ok = all(Path(p).is_file() for p in result["files"].values())
    log("[4/4] 一覧画面・ダイジェスト・計測")
    log(f"      タスク {result['task_total']} 件 / 承認待ち {result['approval_count']} 件")
    for key, path in result["files"].items():
        log(f"      {key}: {path}")
    log(f"      計測スナップショット seq={snap['record']['seq']}")
    return files_ok and result["task_total"] == 10 and result["approval_count"] == 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="架空入力だけで動くクイックスタート")
    ap.add_argument("--out", default="quickstart-out",
                    help="生成物の出力先(既定: 実行ディレクトリ直下の quickstart-out/)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    log = (lambda *_: None) if args.quiet else print
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        results = {
            "domains": step_domains(log),
            "gate": step_gate(log),
            "runner": step_runner(Path(tmp), log),
            "ui_metrics": step_ui_metrics(out, log),
        }
    failed = [name for name, passed in results.items() if not passed]
    log("結果: " + ("すべて期待どおり" if not failed else f"不一致あり {failed}"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
