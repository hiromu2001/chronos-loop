"""UIX-01 実データ接続: 作業キュー正本 / 台帳DB（読み取り専用）→ 一覧画面・朝夜ダイジェスト。

接続方針:
- 正本は書き換えない。work-queue.md は読むだけ、台帳DBは Ledger の読み取り経路だけ使う。
- 生成物（実タスク名を含む）は Public Core の外（既定: 実行ディレクトリ直下の agent-large-live/）へ出す。
  agent_large/ 配下へ実データを置くと公開走査の対象に混ざるため、出力先が core 内なら拒否する。
- 外部送信はしない。ダイジェストはファイル生成まで（送信は本番接続の別判定）。
- URL・メール・トークン様式は表示前に伏せ、伏せた件数を出す（黙って落とさない）。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..contracts.types import TASK_STATES
from .dashboard import (DOMAIN_IDS, ApprovalCard, NightResult, TaskItem,
                        build_dashboard)
from .digest import build_digest
from .render import render_html

CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_OUT = Path("agent-large-live")
DEFAULT_QUEUE = Path("work-queue.md")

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
    explicit_domain: str = ""
    deadline: float | None = None
    depends_on: tuple[str, ...] = ()

    @property
    def domain(self) -> str:
        # 明示分野を優先し、キーワード推定は分野がない場合に限る。
        return self.explicit_domain or infer_domain(
            self.task_id, self.title, self.next_step)


def _split_escaped_pipes(text: str) -> list[str]:
    """Markdown表/箇条書きの `\\|` を区切りと誤認せず分割する。"""
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            buf.append("|")
            i += 2
        elif text[i] == "|":
            parts.append("".join(buf).strip())
            buf = []
            i += 1
        else:
            buf.append(text[i])
            i += 1
    parts.append("".join(buf).strip())
    return parts


_STATE_HEADING_RE = re.compile(r"^##\s+(\S+)\s*\((\d+)\)\s*$")
_DECLARED_TASKS_RE = re.compile(r"^tasks:\s*(\d+)\s*$")
_DECLARED_REVISION_RE = re.compile(r"^revision:\s*(\d+)\s*$")
_TABLE_HEADER = ["task_id", "domain", "title", "deadline", "depends_on"]


def parse_work_queue(text: str) -> tuple[list[QueueTask], list[str]]:
    """2形式の共通読取。

    1. 従来箇条書き `- id | 状態 | 作業 | 次の一手 | 担当 | 再開/期限 | ゲート`
    2. 台帳投影（状態別見出し＋Markdown表。`\\|`・空欄・コロン入りID対応）

    警告は行番号と理由コードだけを残し、入力行・ID・URL等をそのまま出さない。
    読み取れない行や宣言件数との不一致を「0件正常」にしない。
    """
    tasks: list[QueueTask] = []
    warnings: list[str] = []
    seen: set[str] = set()
    declared_total: int | None = None
    declared_by_state: dict[str, int] = {}
    current_state: str | None = None
    in_table = False
    saw_content = False

    def add(task: QueueTask, lineno: int) -> None:
        if not task.task_id:
            warnings.append(f"L{lineno}: empty_task_id")
            return
        if task.state not in TASK_STATES:
            warnings.append(f"L{lineno}: unknown_state (heldとして取込)")
            task.state = "held"
        if task.explicit_domain and task.explicit_domain not in DOMAIN_IDS:
            warnings.append(f"L{lineno}: unknown_domain")
        if task.task_id in seen:
            warnings.append(f"L{lineno}: duplicate_task_id (先勝ちで後続を未取込)")
            return
        seen.add(task.task_id)
        tasks.append(task)

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        m = _DECLARED_TASKS_RE.match(line)
        if m:
            declared_total = int(m.group(1))
            saw_content = True
            continue
        if _DECLARED_REVISION_RE.match(line):
            saw_content = True
            continue
        m = _STATE_HEADING_RE.match(line)
        if m:
            current_state = m.group(1)
            declared_by_state[current_state] = int(m.group(2))
            if current_state not in TASK_STATES:
                warnings.append(f"L{lineno}: unknown_state_heading")
            in_table = False
            saw_content = True
            continue
        if line.startswith("#"):
            continue
        saw_content = True
        if line.startswith("|"):
            cells = _split_escaped_pipes(line)
            # 先頭/末尾の区切りで生じる空セルを落とす（中間の空欄は保持）
            if cells and cells[0] == "":
                cells = cells[1:]
            if cells and cells[-1] == "" and line.endswith("|") \
                    and not line.endswith("\\|"):
                cells = cells[:-1]
            if cells == _TABLE_HEADER:
                in_table = True
                continue
            if cells and all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                continue
            if not in_table or current_state is None:
                warnings.append(f"L{lineno}: table_row_without_header")
                continue
            if len(cells) != len(_TABLE_HEADER):
                warnings.append(f"L{lineno}: table_column_count")
                continue
            task_id, domain, title, deadline_raw, deps_raw = cells
            deadline = None
            if deadline_raw:
                try:
                    deadline = float(deadline_raw)
                except ValueError:
                    warnings.append(f"L{lineno}: invalid_deadline")
            deps = tuple(d.strip() for d in deps_raw.split(",") if d.strip())
            add(QueueTask(task_id, current_state, title,
                          explicit_domain=domain, deadline=deadline,
                          depends_on=deps), lineno)
            continue
        in_table = False
        if line.startswith("- "):
            parts = _split_escaped_pipes(line[2:])
            if parts:
                parts[0] = re.sub(r"^\[[ xX]\]\s*", "", parts[0])
            if len(parts) < 3:
                warnings.append(f"L{lineno}: column_shortage")
                continue
            task_id, state, title = parts[0], parts[1], parts[2]
            rest = parts[3:7] + [""] * 4
            gate = "|".join(parts[6:]) if len(parts) > 6 else rest[3]
            add(QueueTask(task_id, state, title, rest[0], rest[1], rest[2],
                          gate), lineno)
            continue
        # 見出し以外の散文は旧キューでは注記として許容するが、
        # タスクが1件も読めなければ末尾で警告する。

    if declared_total is not None and declared_total != len(tasks):
        warnings.append(
            f"declared_task_count_mismatch: declared={declared_total} "
            f"parsed={len(tasks)}")
    for state, declared in declared_by_state.items():
        parsed = sum(1 for t in tasks if t.state == state)
        if declared != parsed:
            warnings.append(
                f"declared_state_count_mismatch[{state}]: "
                f"declared={declared} parsed={parsed}")
    if saw_content and not tasks and not warnings:
        warnings.append("no_task_rows: 非空入力からタスク行を読めない")
    return tasks, warnings


def _approval_for_task(task_id: str, domain: str, title: str, state: str,
                       gate: str = "") -> ApprovalCard:
    kind = "user_fact" if state == "blocked-user-fact" else "gate"
    return ApprovalCard(
        approval_id=f"task:{task_id}:{kind}", domain=domain, title=title,
        payload={"task_id": task_id, "state": state, "gate": gate},
        risk=("ユーザーの回答待ち" if kind == "user_fact"
              else "ゲート通過の判断待ち"),
        kind=kind, task_id=task_id)


def _dashboard_from_queue_tasks(tasks: list[QueueTask], warnings=None,
                                night_results=None,
                                disabled_domains=None) -> tuple[dict, int]:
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
            approvals.append(_approval_for_task(
                t.task_id, t.domain, title, t.state, gate))
        if t.state == "running":
            loops.append({"loop_id": t.task_id, "domain": t.domain,
                          "title": title, "state": "running"})
    dashboard = build_dashboard(tasks=items, approvals=approvals,
                                night_results=night_results,
                                running_loops=loops,
                                disabled_domains=disabled_domains,
                                warnings=list(warnings or []))
    return dashboard, redactions


def dashboard_from_queue(queue_path: str | Path = DEFAULT_QUEUE,
                         night_results=None, disabled_domains=None) -> dict:
    """実キュー → 一覧画面データ＋取込メタ（警告・伏せ件数・出典）。"""
    path = Path(queue_path)
    tasks, warnings = parse_work_queue(path.read_text(encoding="utf-8"))
    dashboard, redactions = _dashboard_from_queue_tasks(
        tasks, warnings, night_results, disabled_domains)
    dashboard["source"] = {"kind": "work_queue", "path": path.name,
                           "task_count": len(tasks), "warnings": warnings,
                           "redactions": redactions}
    return dashboard


def read_ledger_snapshot(db_path: str | Path) -> dict:
    """台帳を1つの読取トランザクションで読む。閲覧でDB・親Dirを作らない。

    ディレクトリ作成・DDL・ジャーナルモード変更は行わない（mode=ro）。
    欠落は FileNotFoundError、スキーマ不一致は ValueError で失敗する。
    """
    path = Path(db_path).resolve(strict=True)
    if not path.is_file():
        raise FileNotFoundError(f"ledger db is not a file: {path}")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            required = {
                "tasks": {"task_id", "title", "domain", "state",
                          "depends_on", "deadline"},
                "effects": {"effect_key", "task_id", "input_version",
                            "status", "result", "attempts"},
                "events": {"seq", "event_id", "ts", "component", "type",
                           "task_id", "epoch", "payload", "prev_hash", "hash"},
            }
            for table, columns in required.items():
                if table not in tables:
                    raise ValueError(f"ledger schema missing table: {table}")
                actual = {r[1] for r in conn.execute(
                    f"PRAGMA table_info({table})")}
                if not columns <= actual:
                    raise ValueError(
                        f"ledger schema mismatch: {table} "
                        f"missing={sorted(columns - actual)}")
            tasks = [dict(r) for r in conn.execute(
                "SELECT task_id,title,domain,state,depends_on,deadline "
                "FROM tasks ORDER BY task_id")]
            effects = [dict(r) for r in conn.execute(
                "SELECT effect_key,task_id,input_version,status,result,attempts "
                "FROM effects ORDER BY effect_key")]
            events = [dict(r) for r in conn.execute(
                "SELECT seq,event_id,ts,component,type,task_id,epoch,payload,"
                "prev_hash,hash FROM events ORDER BY seq")]
        finally:
            conn.execute("ROLLBACK")
    finally:
        conn.close()
    for t in tasks:
        try:
            t["depends_on"] = json.loads(t["depends_on"] or "[]")
        except (TypeError, ValueError):
            t["depends_on"] = []
    for e in effects:
        if e.get("result"):
            try:
                e["result"] = json.loads(e["result"])
            except (TypeError, ValueError):
                pass
    # ハッシュ連鎖は同じスナップショットのイベントで検証する。
    from ..contracts.types import Event
    prev = "0" * 64
    chain_ok = True
    for r in events:
        try:
            payload = json.loads(r["payload"])
        except (TypeError, ValueError):
            chain_ok = False
            break
        ev = Event(component=r["component"], type=r["type"],
                   task_id=r["task_id"], epoch=r["epoch"], payload=payload,
                   ts=r["ts"], event_id=r["event_id"],
                   prev_hash=r["prev_hash"], hash=r["hash"])
        if r["prev_hash"] != prev or not ev.verify():
            chain_ok = False
            break
        prev = r["hash"]
    return {"tasks": tasks, "effects": effects, "events": events,
            "revision": int(events[-1]["seq"]) if events else 0,
            "chain_ok": chain_ok, "event_count": len(events)}


def dashboard_from_ledger(db_path: str | Path, night_results=None,
                          disabled_domains=None) -> dict:
    """台帳DB → 一覧画面データ。読取専用で、要判断を種類別に集約する。"""
    snap = read_ledger_snapshot(db_path)
    items: list[TaskItem] = []
    loops: list[dict] = []
    approvals: list[ApprovalCard] = []
    redactions = 0
    domain_by_task: dict[str, str] = {}
    title_by_task: dict[str, str] = {}
    for t in snap["tasks"]:
        title, n = redact(str(t["title"]))
        redactions += n
        domain = t["domain"] if t["domain"] else infer_domain(t["task_id"], title)
        domain_by_task[t["task_id"]] = domain
        title_by_task[t["task_id"]] = title
        items.append(TaskItem(t["task_id"], domain, title, t["state"]))
        if t["state"] in ("blocked-gate", "blocked-user-fact"):
            approvals.append(_approval_for_task(
                t["task_id"], domain, title, t["state"]))
        if t["state"] == "running":
            loops.append({"loop_id": t["task_id"], "domain": domain,
                          "title": title, "state": "running"})
    # 成否不明の効果は「照合待ち」。再実行を促さず、所属分野で表示する。
    # 同じタスクに要承認/要回答があっても、照合は別の判断として区別する。
    for e in snap["effects"]:
        if e["status"] in ("intent", "unknown"):
            approvals.append(ApprovalCard(
                approval_id=f"effect:{e['effect_key'][:12]}",
                domain=domain_by_task.get(e["task_id"], "dev"),
                title=f"照合待ち: {title_by_task.get(e['task_id'], e['task_id'])}",
                payload={"effect_key": e["effect_key"], "status": e["status"],
                         "task_id": e["task_id"]},
                risk="再実行せず受領照合で確定させる",
                kind="reconcile", task_id=e["task_id"]))
    warnings = [] if snap["chain_ok"] else ["ledger_chain_broken"]
    dashboard = build_dashboard(tasks=items, approvals=approvals,
                                night_results=night_results,
                                running_loops=loops,
                                disabled_domains=disabled_domains,
                                warnings=warnings)
    dashboard["source"] = {"kind": "ledger", "path": Path(db_path).name,
                           "task_count": len(items), "warnings": warnings,
                           "redactions": redactions,
                           "chain_ok": snap["chain_ok"],
                           "revision": snap["revision"]}
    return dashboard


def _next_steps(dashboard: dict) -> list[str]:
    steps = []
    for tab in dashboard["tabs"]:
        for t in tab["tasks"]:
            if t["state"] == "ready":
                steps.append(f"✅着手可能【{tab['label']}】{t['title']}")
            elif t["state"] == "blocked-gate":
                steps.append(f"❓要承認【{tab['label']}】{t['title']}")
            elif t["state"] == "blocked-user-fact":
                steps.append(f"❓要回答【{tab['label']}】{t['title']}")
    for t in dashboard["overview"].get("unknown_domain_tasks", []):
        if t["state"] == "ready":
            steps.append(f"✅着手可能【分野不明】{t['title']}")
    return steps[:20]


def generate_live_outputs(queue_path: str | Path | None = None,
                          out_dir: str | Path = DEFAULT_OUT,
                          date_label: str = "",
                          ledger_db: str | Path | None = None,
                          night_results=None,
                          disabled_domains=None) -> dict:
    """一覧HTML/JSON＋朝・夜ダイジェストを生成する（送信しない）。

    出力先が Public Core（agent_large/）内なら実データ混入防止のため拒否する。
    """
    out = Path(out_dir).resolve()
    if out == CORE_DIR or CORE_DIR in out.parents:
        raise ValueError(f"実データ生成物を Public Core 内へ出さない: {out}")
    if ledger_db:
        dashboard = dashboard_from_ledger(ledger_db, night_results,
                                          disabled_domains)
    else:
        dashboard = dashboard_from_queue(
            DEFAULT_QUEUE if queue_path is None else queue_path,
            night_results, disabled_domains)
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
    ap.add_argument("--queue", default=None,
                    help="未指定かつ台帳指定時はキューを開かない")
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
