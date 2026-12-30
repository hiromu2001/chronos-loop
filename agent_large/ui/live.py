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
import sys
import time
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
            saw_content = True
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
                       gate: str = "", question: str = "",
                       targets=()) -> ApprovalCard:
    kind = "user_fact" if state == "blocked-user-fact" else "gate"
    # CL-08: 表示する質問・対象・判断種別は、承認が束縛する payload と同じ値にする
    payload = {"task_id": task_id, "state": state, "gate": gate,
               "decision_kind": kind}
    if question:
        payload["question"] = question
    if targets:
        payload["target_ids"] = [str(t) for t in targets]
    return ApprovalCard(
        approval_id=f"task:{task_id}:{kind}", domain=domain, title=title,
        payload=payload,
        risk=("ユーザーの回答待ち" if kind == "user_fact"
              else "ゲート通過の判断待ち"),
        kind=kind, task_id=task_id)


def _dashboard_from_queue_tasks(tasks: list[QueueTask], warnings=None,
                                night_results=None,
                                disabled_domains=None,
                                stop_reasons=None,
                                proposals=None) -> tuple[dict, int]:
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
                                stop_reasons=stop_reasons,
                                proposals=proposals,
                                warnings=list(warnings or []))
    return dashboard, redactions


def dashboard_from_queue(queue_path: str | Path = DEFAULT_QUEUE,
                         night_results=None, disabled_domains=None,
                         stop_reasons=None, proposals=None) -> dict:
    """実キュー → 一覧画面データ＋取込メタ（警告・伏せ件数・出典）。"""
    path = Path(queue_path)
    tasks, warnings = parse_work_queue(path.read_text(encoding="utf-8"))
    dashboard, redactions = _dashboard_from_queue_tasks(
        tasks, warnings, night_results, disabled_domains, stop_reasons,
        proposals)
    # 解析警告 (読取不能行・件数不一致など) があるキューは自動処理へ回さず保留する
    dashboard["source"] = {"kind": "work_queue", "path": path.name,
                           "task_count": len(tasks), "warnings": warnings,
                           "quarantined": bool(warnings),
                           "redactions": redactions}
    return dashboard


def read_ledger_snapshot(db_path: str | Path, now: float | None = None) -> dict:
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
            task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            payload_col = ",payload" if "payload" in task_cols else ""
            tasks = [dict(r) for r in conn.execute(
                f"SELECT task_id,title,domain,state,depends_on,deadline{payload_col} "
                "FROM tasks ORDER BY task_id")]
            eff_cols = {r[1] for r in conn.execute("PRAGMA table_info(effects)")}
            lease_col = "lease_resource" if "lease_resource" in eff_cols \
                else "'' AS lease_resource"
            epoch_col = "epoch" if "epoch" in eff_cols else "0 AS epoch"
            effects = [dict(r) for r in conn.execute(
                "SELECT effect_key,task_id,input_version,status,result,attempts,"
                f"{lease_col},{epoch_col} FROM effects ORDER BY effect_key")]
            # 実行中か回復待ちかの判定に使う。同じ読取トランザクション内で読む
            leases = {}
            if "leases" in tables:
                for r in conn.execute(
                        "SELECT resource_id,expires_at,epoch FROM leases"):
                    leases[r["resource_id"]] = (float(r["expires_at"]),
                                                int(r["epoch"]))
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
        try:
            payload = json.loads(t["payload"]) if t.get("payload") else {}
            t["payload"] = payload if isinstance(payload, dict) else {}
        except (TypeError, ValueError):
            t["payload"] = {}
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
            "leases": leases,
            "taken_at": float(time.time() if now is None else now),
            "revision": int(events[-1]["seq"]) if events else 0,
            "chain_ok": chain_ok, "event_count": len(events)}


def dispatching_is_alive(effect: dict, leases: dict, taken_at: float) -> bool:
    """dispatching 効果が有効なリースに束縛された実行中か (R11 共通判定)。

    資源・世代・期限・取得時刻の一致を要求し、欠落・期限切れ・世代不一致は
    回復待ち (False) へ分類する。"""
    resource = effect.get("lease_resource") or ""
    if not resource:
        return False
    lease_info = (leases or {}).get(resource)
    if not isinstance(lease_info, tuple) or len(lease_info) != 2:
        return False
    lease_until, lease_epoch = lease_info
    return (float(lease_until) > float(taken_at)
            and int(lease_epoch) == int(effect.get("epoch") or 0))


def _step_review_classification(db_path, goals, root):
    """現行の目標設定に照らした確認依頼の分類を、ローカル実行経路と同じ関数で行う。

    (現在要求中のタスクID集合, 現在は聞かない依頼の一覧, 件数, 照合待ち行,
     照合待ちタスクID集合)。goals と同じ root の台帳だけを対象にする (CL-04)。"""
    from .. import local_loop as ll
    root = Path(root)
    if Path(db_path).resolve() != ll._paths(root)["ledger"].resolve():
        raise ValueError("goals と台帳が同じルートのものではありません")
    ll_snap = ll._ledger_snapshot(root)
    plans = ll._plans(root, ll._validate_goals({"goals": goals}),
                      tasks=ll_snap["tasks"])
    inspected = ll._inspect_runtime_state(root, plans, ll_snap)
    effective = ll._resolve_effective(
        plans, inspected["by_id"], inspected["reconcile_reasons"],
        inspected["legacy_unverified_ids"])
    classified = ll._classify_requests(ll_snap["tasks"], plans, effective)
    counts, non_current = ll._request_summary(classified)
    reconcile_rows = [
        {"task_id": tid,
         "domain": (inspected["by_id"].get(tid) or {}).get("domain") or "dev",
         "title": (inspected["by_id"].get(tid) or {}).get("title") or tid,
         "reasons": list(inspected["reconcile_reasons"].get(tid) or [])}
        for tid in inspected["needs_reconcile_tasks"]]
    return ({t["task_id"] for t, _ in classified["current"]}, non_current,
            counts, reconcile_rows, set(inspected["needs_reconcile_tasks"]))


def dashboard_from_ledger(db_path: str | Path, night_results=None,
                          disabled_domains=None, stop_reasons=None,
                          snapshot: dict | None = None,
                          proposals=None, goals=None, root=None,
                          night_window=None) -> dict:
    """台帳DB → 一覧画面データ。読取専用で、要判断を種類別に集約する。

    snapshot を渡すと、その読取結果だけから生成する (投影・集計・表示を
    同一スナップショットにするため)。省略時は1回の読取で取る。

    目標設定から作られた確認依頼 (goals_step) は、現行の目標設定 (goals と root)
    に照らして「現在要求中」だけを要判断に数える。現行依頼の分類はローカル
    実行経路と同じ関数を使う。goals を渡さない場合、目標設定から作られた確認
    依頼は現行か判定できないため要判断に数えず、``unclassified_requests`` に
    分けて示す。夜間成果は検証済みの出所・対象版・検証日時・対象時間帯を持つ
    ものだけを数える (CL-04)。"""
    from ..local_loop import _is_step_review
    snap = snapshot if snapshot is not None else read_ledger_snapshot(db_path)
    current_ids = non_current = request_counts = None
    reconcile_rows: list[dict] = []
    reconcile_ids: set[str] = set()
    if goals is not None:
        if root is None:
            raise ValueError("goals を渡す時は root も必要です")
        (current_ids, non_current, request_counts, reconcile_rows,
         reconcile_ids) = _step_review_classification(db_path, goals, root)
    unclassified: list[dict] = []
    items: list[TaskItem] = []
    loops: list[dict] = []
    approvals: list[ApprovalCard] = []
    redactions = 0
    domain_by_task: dict[str, str] = {}
    title_by_task: dict[str, str] = {}
    leases = snap.get("leases") or {}
    taken_at = float(snap.get("taken_at", 0.0))
    # 期限切れ・世代不一致の dispatching 効果を持つタスクは実行中から外し、
    # 回復待ちへ一本化する (二重表示と見落としの双方を防ぐ。R11)。
    stale_dispatching_tasks: set[str] = {
        e["task_id"] for e in snap["effects"]
        if e["status"] == "dispatching"
        and not dispatching_is_alive(e, leases, taken_at)
    }
    for t in snap["tasks"]:
        title, n = redact(str(t["title"]))
        redactions += n
        domain = t["domain"] if t["domain"] else infer_domain(t["task_id"], title)
        domain_by_task[t["task_id"]] = domain
        title_by_task[t["task_id"]] = title
        items.append(TaskItem(t["task_id"], domain, title, t["state"],
                              current=not (t["state"] == "done"
                                           and t["task_id"] in reconcile_ids)))
        if t["state"] in ("blocked-gate", "blocked-user-fact"):
            task_payload = t.get("payload") or {}
            if _is_step_review(t):
                if current_ids is None:
                    unclassified.append({
                        "task_id": t["task_id"], "status": "unclassified",
                        "state": t["state"], "title": title,
                        "reason": "現行の目標設定と照合できないため、要判断に"
                                  "数えません"})
                    continue
                if t["task_id"] not in current_ids:
                    continue  # 現在は聞かない依頼 (non_current_requests に出る)
            question, _ = redact(str(task_payload.get("question") or ""))
            approvals.append(_approval_for_task(
                t["task_id"], domain, title, t["state"], question=question,
                targets=list(t.get("depends_on") or [])))
        if t["state"] == "running" and t["task_id"] not in stale_dispatching_tasks:
            loops.append({"loop_id": t["task_id"], "domain": domain,
                          "title": title, "state": "running"})
    # 成否不明の効果は「照合待ち」。再実行を促さず、所属分野で表示する。
    # 同じタスクに要承認/要回答があっても、照合は別の判断として区別する。
    for e in snap["effects"]:
        if e["status"] == "dispatching":
            if dispatching_is_alive(e, leases, taken_at):
                continue  # 実行中として running_loops 側に出ている
            approvals.append(ApprovalCard(
                approval_id=f"recovery:{e['effect_key'][:12]}",
                domain=domain_by_task.get(e["task_id"], "dev"),
                title=f"回復待ち: {title_by_task.get(e['task_id'], e['task_id'])}",
                payload={"effect_key": e["effect_key"], "status": "dispatching",
                         "task_id": e["task_id"]},
                risk="実行主体がいない送信中の効果。再実行せず照合で確定させる",
                kind="recovery", task_id=e["task_id"]))
            continue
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
    # 実際に比較するスナップショットにも空入力検査を適用する (R09)。
    # タスク行が0件なのに効果・イベントがある台帳を「0件で正常」にしない。
    if not snap["tasks"] and (snap["effects"] or snap["events"]):
        warnings.append("no_task_rows: 効果・イベントがあるのにタスク行を読めない")
    dashboard = build_dashboard(tasks=items, approvals=approvals,
                                night_results=night_results,
                                running_loops=loops,
                                disabled_domains=disabled_domains,
                                stop_reasons=stop_reasons,
                                proposals=proposals,
                                warnings=warnings,
                                reconcile_items=reconcile_rows,
                                night_window=night_window)
    dashboard["unclassified_requests"] = unclassified
    if non_current is not None:
        dashboard["non_current_requests"] = non_current
        dashboard["review_requests"] = request_counts
    dashboard["source"] = {"kind": "ledger", "path": Path(db_path).name,
                           "task_count": len(items), "warnings": warnings,
                           "redactions": redactions,
                           "chain_ok": snap["chain_ok"],
                           "quarantined": bool(warnings),
                           "revision": snap["revision"]}
    return dashboard


def _stop_from_killswitch(killswitch_dir) -> tuple[list[str], list[str]]:
    """共通の停止窓口 (KillSwitch) から (停止中の分野, 停止理由) を作る。
    全体停止・破損・読めない場合は全分野を停止扱いにし、理由を先頭に出す。"""
    from ..safety.killswitch import KillSwitch
    summary = KillSwitch(killswitch_dir).summary()
    domains: list[str] = []
    reasons: list[str] = []
    if summary["all"]:
        domains = list(DOMAIN_IDS)
    else:
        domains = [d for d in summary["domains"] if d in DOMAIN_IDS]
    if summary["all"] or summary["domains"] or summary["skills"] \
            or summary["unreadable"]:
        text = summary["reason"] or "理由の記録なし"
        if summary["unreadable"]:
            text = "停止情報を読めないため全体停止として扱います: " + text
        reasons.append(text)
    return domains, reasons


def _next_steps(dashboard: dict) -> list[str]:
    # 解析警告のあるキューは自動処理へ回さない (読取不能・件数不一致を0件正常にしない)
    if dashboard.get("source", {}).get("quarantined"):
        return ["⚠️キューに解析警告があるため、次工程の自動提案を保留します"
                "（警告を確認してください）"]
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
                          disabled_domains=None,
                          killswitch_dir: str | Path | None = None,
                          domain_config: str | Path | None = None,
                          domain_inputs: dict | None = None) -> dict:
    """一覧HTML/JSON＋朝・夜ダイジェストを生成する（送信しない）。

    出力先が Public Core（agent_large/）内なら実データ混入防止のため拒否する。
    """
    out = Path(out_dir).resolve()
    if out == CORE_DIR or CORE_DIR in out.parents:
        raise ValueError(f"実データ生成物を Public Core 内へ出さない: {out}")
    stop_reasons: list[str] = []
    if killswitch_dir is not None:
        stop_domains, stop_reasons = _stop_from_killswitch(killswitch_dir)
        disabled_domains = sorted(set(disabled_domains or []) | set(stop_domains))
    # 実設定 (config/domains.local.json) の閾値で作った分野提案を表示に載せる
    proposals = None
    config_labels = None
    if domain_config is not None:
        # 設定は1回だけ読み、表示名 (label) と提案の両方に同じ検証済み設定を使う (R14)。
        from ..domains.config_loader import load_domain_config
        cfg = load_domain_config(domain_config)
        config_labels = dict(cfg.labels)
        if domain_inputs is not None:
            from ..domains.pipeline import (propose_from_config,
                                            proposals_for_display)
            proposals = proposals_for_display(
                propose_from_config(cfg, domain_inputs))
    elif domain_inputs is not None:
        raise ValueError("分野入力には分野設定 (--domain-config) が必要です")
    # 一覧・JSON・朝夜ダイジェストはすべてこの1つの dashboard (=1回の読取) から作る
    if ledger_db:
        dashboard = dashboard_from_ledger(ledger_db, night_results,
                                          disabled_domains, stop_reasons,
                                          proposals=proposals)
    else:
        dashboard = dashboard_from_queue(
            DEFAULT_QUEUE if queue_path is None else queue_path,
            night_results, disabled_domains, stop_reasons, proposals)
    if config_labels:
        from .dashboard import apply_domain_labels
        apply_domain_labels(dashboard, config_labels)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "dashboard_html": out / "dashboard.html",
        "dashboard_json": out / "dashboard.json",
        "digest_morning": out / "digest-morning.md",
        "digest_evening": out / "digest-evening.md",
    }
    steps = _next_steps(dashboard)
    payloads = {
        "dashboard.html": render_html(dashboard).encode("utf-8"),
        "dashboard.json": json.dumps(dashboard, ensure_ascii=False,
                                     indent=2).encode("utf-8"),
    }
    for kind, key in (("morning", "digest_morning"), ("evening", "digest_evening")):
        payloads[files[key].name] = (
            build_digest(dashboard, kind, date_label, next_steps=steps)
            + "\n").encode("utf-8")
    # 一式を作業用に生成・検証してから置換する。途中失敗で新旧が混在しない (R10/R11)
    from .atomic import pinned_paths, publish_set
    publish_set(out, payloads)
    # 返すパスは、確定した版を1回だけ固定した実体パス (複数ファイルを開く間に
    # 版が変わらない。R10)。公開パス out/<name> も従来どおり同じ版を指す。
    pinned = pinned_paths(out, [v.name for v in files.values()])
    files = {k: Path(pinned[v.name]) for k, v in files.items()}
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
    ap.add_argument("--killswitch-dir", default=None,
                    help="停止情報の置き場。指定すると停止理由を朝報の先頭に出す")
    ap.add_argument("--domain-config", default=None,
                    help="分野設定JSON (config/domains.local.json 等)。表示名と閾値に使う")
    ap.add_argument("--domain-inputs", default=None,
                    help="分野別の生入力JSON ({分野ID: {...}})。--domain-config と併用")
    args = ap.parse_args(argv)
    domain_inputs = None
    if args.domain_inputs is not None:
        try:
            with open(args.domain_inputs, encoding="utf-8") as fh:
                domain_inputs = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"分野入力を読めません: {exc}", file=sys.stderr)
            return 2
        if not isinstance(domain_inputs, dict):
            print("分野入力はJSONオブジェクトで指定してください", file=sys.stderr)
            return 2
    try:
        result = generate_live_outputs(args.queue, args.out, args.date_label,
                                       ledger_db=args.ledger_db,
                                       killswitch_dir=args.killswitch_dir,
                                       domain_config=args.domain_config,
                                       domain_inputs=domain_inputs)
    except ValueError as exc:
        print(f"生成できません: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
