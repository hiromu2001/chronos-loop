"""試験の子プロセス専用 (OPUS6-C10): 同じ工程を別プロセスで実行する模擬。

``tests.lift_child`` を読み込んで保留を解き (模擬の実行器の内部ロジックだけを
検査するため)、ローカル扱いの模擬実行器で工程を1つ走らせる。外部送信はしない。
実行器は ``started`` を作ってから ``release`` が現れるまで待ち、呼出回数を
``calls`` へ1行ずつ追記する。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import tests.lift_child  # noqa: F401  (保留の解除と tests. の信頼登録)
from agent_large.airoute.adapters import ExecutorResult
from agent_large.airoute.execgate import mark_local
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.profile import ProfileStore
from tests.consent_helper import StageWorkflow
from tests.test_model_workflow import READY, design_profile


def make_workflow(root, flags, *, with_journal: bool, local=True):
    flags = Path(flags)

    def run(spec, prompt):
        with open(flags / "calls", "a", encoding="utf-8") as fh:
            fh.write(f"{spec.get('role')}\n")
        (flags / "started").write_text("1")
        deadline = time.time() + 30
        while not (flags / "release").exists() and time.time() < deadline:
            time.sleep(0.02)
        return ExecutorResult(status="ok", answer="ok", sent=True)

    store = ProfileStore(root, "u")
    journal = OperationJournal(store.dir / "operation-journal.local.json") \
        if with_journal else None
    return StageWorkflow(
        design_profile(), executors={"a": mark_local(run), "b": mark_local(run)},
        runtime=READY, pending_store=store, user_id="u", journal=journal,
        send_approved={"one", "two"},
        strict_order=True)


def main(root, flags, with_journal) -> None:
    wf = make_workflow(root, flags, with_journal=with_journal == "1")
    out = wf.run_stage("design", "same prompt", job_id="j1")
    Path(flags, "result.json").write_text(json.dumps(
        {"status": out.get("status"), "reason_code": out.get("reason_code")}))


if __name__ == "__main__":  # pragma: no cover
    main(*sys.argv[1:4])
