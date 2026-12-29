"""UIX-01 実データ接続: 作業キュー正本 / 台帳DB（読み取り専用）→ 一覧画面・朝夜ダイジェスト。

接続方針（担当D）:
- 正本は書き換えない。work-queue.md は読むだけ、台帳DBは Ledger の読み取り経路だけ使う。
- 生成物（実タスク名を含む）は Public Core の外（既定 ~/agent-workspace/agent-large-live/）へ出す。
  agent_large/ 配下へ実データを置くと公開走査の対象に混ざるため、出力先が core 内なら拒否する。
- 外部送信はしない。ダイジェストはファイル生成まで（送信は本番接続の別判定）。
- URL・メール・トークン様式は表示前に伏せ、伏せた件数を出す（黙って落とさない）。
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..contracts.types import TASK_STATES
from .dashboard import ApprovalCard, NightResult, TaskItem, build_dashboard
from .digest import build_digest
from .render import render_html

CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_OUT = Path.home() / "agent-workspace" / "agent-large-live"
DEFAULT_QUEUE = Path.home() / "agent-workspace" / "work-queue.md"

# 分野推定: タスクID・題名・次の一手のキーワード。順序が優先順位（具体的な分野を先に）。
_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("research", ("research", "実験", "論文", "kernel", "提出", "leaderboard")),
    ("routine", ("日常", "習慣", "定例", "ルーティン", "routine")),
    ("study", ("学習", "試験", "資格", "講座", "復習", "study")),
    ("career", ("キャリア", "転職", "志望", "面接", "応募", "career")),
    ("schedule", ("予定", "カレンダー", "旅行", "移動", "schedule")),
    ("hobby", ("趣味", "工作", "創作", "hobby")),
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TOKEN_RE = re.compile(r"\b(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b")


def infer_domain(task_id: str, title: str, detail: str = "") -> str:
    hay = f"{task_id} {title} {detail}".lower()
    for domain, keywords in _DOMAIN_KEYWORDS:
        if any(k in hay for k in keywords):
            return domain
    return "dev"  # 仕組み・開発系が既定（分野不明として捨てない）


def redact(text: str) -> tuple[str, int]:
    """URL・メール・トークン様式を伏せる。(伏せ後, 件数)。"""
    count = 0
    for rx, label in ((_URL_RE, "[URL伏せ]"), (_EMAIL_RE, "[メール伏せ]"),
                      (_TOKEN_RE, "[トークン伏せ]")):
        text, n = rx.subn(label, text)
        count += n
    return text, count


@dataclass
class QueueTask:
    task_id: str
    state: str
    title: str
    next_step: str = ""
    owner: str = ""
    resume: str = ""
    gate: str = ""

    @property
    def domain(self) -> str:
        return infer_domain(self.task_id, self.title, self.next_step)


def parse_work_queue(text: str) -> tuple[list[QueueTask], list[str]]:
    """work-queue.md 形式 `- id | 状態 | 作業 | 次の一手 | 担当 | 再開/期限 | ゲート` を読む。

    解釈できない行は捨てず warnings に残す（黙って落とさない）。
    """
    tasks: list[QueueTask] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line.startswith("- ") or "|" not in line:
            continue
        parts = [p.strip() for p in line[2:].split("|")]
        if len(parts) < 3:
            warnings.append(f"L{lineno}: 列不足のため未取込: {line[:80]}")
            continue
        task_id, state, title = parts[0], parts[1], parts[2]
        if state not in TASK_STATES:
            warnings.append(f"L{lineno}: 未知の状態 {state!r}（{task_id}）は held として取込")
            state = "held"
        if task_id in seen:
            warnings.append(f"L{lineno}: task_id 重複 {task_id}（先勝ちで後続を未取込）")
            continue
        seen.add(task_id)
        rest = parts[3:] + [""] * 4
        tasks.append(QueueTask(task_id, state, title, rest[0], rest[1], rest[2], rest[3]))
    return tasks, warnings


def _dashboard_from_queue_tasks(tasks: list[QueueTask]) -> tuple[dict, int]:
    redactions = 0
    items: list[TaskItem] = []
    approvals: list[ApprovalCard] = []
    loops: list[dict] = []
    for t in tasks:
        title, n1 = redact(t.title)
        detail, n2 = redact(t.next_step[:200])
        redactions += n1 + n2
        items.append(TaskItem(t.task_id, t.domain, title, t.state, detail))
        if t.state in ("blocked-gate", "blocked-user-fact"):
            gate, n3 = redact(t.gate[:200])
            redactions += n3
            approvals.append(ApprovalCard(
                approval_id=f"queue:{t.task_id}", domain=t.domain,
                title=title,
                payload={"task_id": t.task_id, "state": t.state, "gate": gate},
                risk=("ユーザーの了承・事実確認待ち" if t.state == "blocked-user-fact"
                      else "ゲート通過の判断待ち")))
        if t.state == "running":
            loops.append({"loop_id": t.task_id, "domain": t.domain,
                          "title": title, "state": "running"})
    dashboard = build_dashboard(tasks=items, approvals=approvals, running_loops=loops)
    return dashboard, redactions


def dashboard_from_queue(queue_path: str | Path = DEFAULT_QUEUE) -> dict:
    """実キュー → 一覧画面データ＋取込メタ（警告・伏せ件数・出典）。"""
    path = Path(queue_path)
    tasks, warnings = parse_work_queue(path.read_text(encoding="utf-8"))
    dashboard, redactions = _dashboard_from_queue_tasks(tasks)
    dashboard["source"] = {"kind": "work_queue", "path": str(path),
                           "task_count": len(tasks), "warnings": warnings,
                           "redactions": redactions}
    return dashboard


def dashboard_from_ledger(db_path: str | Path) -> dict:
    """台帳DB（KRN-01）→ 一覧画面データ。読み取りのみ。"""
    from ..kernel import Ledger, TwoPhaseRunner

    ledger = Ledger(str(db_path))
    items: list[TaskItem] = []
    loops: list[dict] = []
    redactions = 0
    for t in ledger.list_tasks():
        title, n = redact(str(t["title"]))
        redactions += n
        domain = t["domain"] if t["domain"] else infer_domain(t["task_id"], title)
        items.append(TaskItem(t["task_id"], domain, title, t["state"]))
        if t["state"] == "running":
            loops.append({"loop_id": t["task_id"], "domain": domain,
                          "title": title, "state": "running"})
    # 成否不明の効果は承認待ち（照合判断）として1か所へ集約する
    approvals = [
        ApprovalCard(approval_id=f"effect:{e['effect_key'][:12]}", domain="dev",
                     title=f"成否不明の効果の照合: {e['task_id']}",
                     payload={"effect_key": e["effect_key"], "status": e["status"]},
                     risk="再実行せず照合で確定させる")
        for e in TwoPhaseRunner(ledger).list_effects()
        if e["status"] in ("intent", "unknown")
    ]
    dashboard = build_dashboard(tasks=items, approvals=approvals, running_loops=loops)
    dashboard["source"] = {"kind": "ledger", "path": str(db_path),
                           "task_count": len(items), "warnings": [],
                           "redactions": redactions,
                           "chain_ok": ledger.verify_chain()["ok"],
                           "revision": ledger.revision()}
    return dashboard


def _next_steps(dashboard: dict) -> list[str]:
    steps = []
    for tab in dashboard["tabs"]:
        for t in tab["tasks"]:
            if t["state"] == "ready":
                steps.append(f"✅着手可能【{tab['label']}】{t['title']}")
            elif t["state"] in ("blocked-gate", "blocked-user-fact"):
                steps.append(f"❓要判断【{tab['label']}】{t['title']}")
    return steps[:20]


def generate_live_outputs(queue_path: str | Path = DEFAULT_QUEUE,
                          out_dir: str | Path = DEFAULT_OUT,
                          date_label: str = "",
                          ledger_db: str | Path | None = None) -> dict:
    """一覧HTML/JSON＋朝・夜ダイジェストを生成する（送信しない）。

    出力先が Public Core（agent_large/）内なら実データ混入防止のため拒否する。
    """
    out = Path(out_dir).resolve()
    if out == CORE_DIR or CORE_DIR in out.parents:
        raise ValueError(f"実データ生成物を Public Core 内へ出さない: {out}")
    dashboard = (dashboard_from_ledger(ledger_db) if ledger_db
                 else dashboard_from_queue(queue_path))
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "dashboard_html": out / "dashboard.html",
        "dashboard_json": out / "dashboard.json",
        "digest_morning": out / "digest-morning.md",
        "digest_evening": out / "digest-evening.md",
    }
    files["dashboard_html"].write_text(render_html(dashboard), encoding="utf-8")
    files["dashboard_json"].write_text(
        json.dumps(dashboard, ensure_ascii=False, indent=2), encoding="utf-8")
    steps = _next_steps(dashboard)
    for kind, key in (("morning", "digest_morning"), ("evening", "digest_evening")):
        files[key].write_text(
            build_digest(dashboard, kind, date_label, next_steps=steps) + "\n",
            encoding="utf-8")
    return {"files": {k: str(v) for k, v in files.items()},
            "source": dashboard["source"],
            "overview_counts": dashboard["overview"]["counts"],
            "task_total": dashboard["overview"]["task_total"],
            "approval_count": dashboard["overview"]["approval_count"],
            "running_loop_count": dashboard["overview"]["running_loop_count"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="実データ一覧画面・朝夜ダイジェスト生成（送信なし）")
    ap.add_argument("--queue", default=str(DEFAULT_QUEUE))
    ap.add_argument("--ledger-db", default=None, help="指定時は台帳DBを出典にする")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--date-label", default="")
    args = ap.parse_args(argv)
    result = generate_live_outputs(args.queue, args.out, args.date_label,
                                   ledger_db=args.ledger_db)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
