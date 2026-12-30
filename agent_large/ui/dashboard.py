"""UIX-01 一覧画面データ生成。

全分野オーバービュー（夜間成果・稼働ループ・承認待ち1か所集約）＋
7分野別タブの画面データを、台帳集計入力から純粋関数で作る。
承認カードはペイロードSHA束縛（事前レビュー修正I）: 承認操作は表示内容と
同一ペイロードであることをSHAで照合できなければ成立しない。
このモジュールは表示データ生成のみで、外部送信・承認実行はしない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..contracts.types import TASK_STATES, canonical, sha256_hex

# 7分野（設計 DOM-01）。表示名は汎用日本語のみ。
DOMAINS: tuple[tuple[str, str], ...] = (
    ("research", "研究"),
    ("study", "学習"),
    ("routine", "日常"),
    ("schedule", "予定"),
    ("dev", "個人開発"),
    ("hobby", "趣味"),
    ("career", "キャリア"),
)
DOMAIN_IDS = tuple(d for d, _ in DOMAINS)
DOMAIN_LABELS = dict(DOMAINS)


@dataclass
class TaskItem:
    task_id: str
    domain: str
    title: str
    state: str = "ready"
    detail: str = ""
    component: str = ""
    # False: 台帳上は完了だが、成果物・記録の再検証を通っていない（照合待ち）。
    # 現在有効な完了としては数えない (CL-03)。
    current: bool = True


@dataclass
class ApprovalCard:
    """承認待ちカード。payload_sha が表示内容への束縛（修正I）。"""

    approval_id: str
    domain: str
    title: str
    payload: dict = field(default_factory=dict)
    risk: str = ""
    # gate=要承認 / user_fact=要回答 / reconcile=照合待ち / recovery=回復待ち
    # (実行主体がいない dispatching) / other=その他要判断
    kind: str = "other"
    task_id: str = ""

    @property
    def payload_sha(self) -> str:
        return sha256_hex(canonical(self.payload))

    def verify(self, presented_sha: str) -> bool:
        """承認時に提示されたSHAが表示ペイロードと一致するか。"""
        return bool(presented_sha) and presented_sha == self.payload_sha

    def to_dict(self) -> dict:
        return {
            "approval_id": self.approval_id,
            "domain": self.domain,
            "domain_label": DOMAIN_LABELS.get(self.domain, self.domain),
            "title": self.title,
            "risk": self.risk,
            "kind": self.kind,
            "decision_kind": self.kind,
            "task_id": self.task_id,
            # CL-08: 表示する質問・対象は、承認が束縛する payload と同じ値から取る。
            # 表示と承認対象（payload_sha）が別の内容にならない。
            "question": str(self.payload.get("question") or ""),
            "target_ids": [str(x) for x in (
                self.payload.get("target_ids")
                or ([self.payload["task_id"]] if self.payload.get("task_id")
                    else []))],
            "payload_sha": self.payload_sha,
            # 承認ボタンはトークン束縛前提の表示のみ。実送信経路は持たない。
            "action": {"kind": "approve", "mode": "display_only",
                       "binding": "payload_sha", "payload_sha": self.payload_sha},
        }


@dataclass
class NightResult:
    """夜間成果。成果として数えるには、検証済みの出所・対象版・検証日時・対象時間帯が
    すべて必要 (CL-04)。足りないものは数えず、参考情報として分けて示す。"""
    domain: str
    title: str
    summary: str = ""
    evidence_count: int = 0
    verified_at: str = ""      # 検証日時 (時差つきISO8601)
    outcome_id: str = ""       # 成果ID（検証記録・成果物に対応する識別子）
    reference: str = ""        # 出所（成果物・検証記録の参照先）
    input_version: str = ""    # 対象の入力版
    window_start: str = ""     # 対象時間帯の始まり (時差つきISO8601)
    window_end: str = ""       # 対象時間帯の終わり (時差つきISO8601)


def _aware_epoch(text: str) -> float | None:
    """時差つきISO8601だけを epoch にする。時差なし・解釈不能は None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo is not None else None


def night_result_problems(n: NightResult) -> list[str]:
    """成果として数えられない理由（空なら検証済み）。"""
    problems: list[str] = []
    if not isinstance(n.evidence_count, int) or isinstance(n.evidence_count, bool) \
            or n.evidence_count < 1:
        problems.append("evidence_count")
    if _aware_epoch(n.verified_at) is None:
        problems.append("verified_at")
    if not str(n.outcome_id or "").strip():
        problems.append("outcome_id")
    if not str(n.reference or "").strip():
        problems.append("reference")
    if not str(n.input_version or "").strip():
        problems.append("input_version")
    start, end = _aware_epoch(n.window_start), _aware_epoch(n.window_end)
    if start is None or end is None or end < start:
        problems.append("window")
    return problems


def _empty_counts() -> dict[str, int]:
    return {s: 0 for s in TASK_STATES}


def apply_domain_labels(dashboard: dict, labels) -> dict:
    """設定ファイルの分野表示名 (domains.local.json の label) を画面データへ反映する。

    分野IDは変えず、表示ラベルだけを置き換える (R14)。一覧・朝夜ダイジェスト・
    JSON が同じ dashboard から作られるので、ここで1回反映すれば全出力に効く。
    未知の分野ID・設定にない分野はそのまま。"""
    mapping = {str(k): str(v) for k, v in dict(labels or {}).items()
               if isinstance(v, str) and v.strip()}

    def walk(node):
        if isinstance(node, dict):
            domain = node.get("domain")
            if isinstance(domain, str) and domain in mapping:
                if "domain_label" in node:
                    node["domain_label"] = mapping[domain]
                if "label" in node:
                    node["label"] = mapping[domain]
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(dashboard)
    return dashboard


def build_dashboard(
    tasks: list[TaskItem] | None = None,
    approvals: list[ApprovalCard] | None = None,
    night_results: list[NightResult] | None = None,
    running_loops: list[dict] | None = None,
    disabled_domains: list[str] | None = None,
    kpis: dict[str, dict] | None = None,
    warnings: list[str] | None = None,
    stop_reasons: list[str] | None = None,
    proposals: list[dict] | None = None,
    reconcile_items: list[dict] | None = None,
    earlier_results: list[dict] | None = None,
    night_window: tuple[float, float] | None = None,
) -> dict:
    """一覧画面データを生成する。

    - 未知分野・未知状態のタスクも総数から落とさない（警告件数として出す）。
    - night_results=None は「未測定」、[] は「観測済みで成果0件」。混同しない。
    - approval_count は従来どおり要判断カード総数。種類別件数を併記する。
    - 夜間成果は、検証済みの出所・対象版・検証日時・対象時間帯を持つものだけ数える
      (CL-04)。足りないものは ``unverified_night_results`` に参考情報として分ける。
    - 照合待ち (reconcile_items) は集計の前に組み込み、件数・状態・理由を
      HTML・JSON・朝夜報で一致させる (CL-03)。完了は履歴上の件数 (done_history)
      と現在有効な件数を分ける（TaskItem.current=False は有効な完了に数えない）。
    """
    tasks = list(tasks or [])
    approvals = list(approvals or [])
    night_measured = night_results is not None
    night_input = list(night_results or [])
    night_results = []
    unverified_night: list[dict] = []
    earlier_results = list(earlier_results or [])
    for n in night_input:
        problems = night_result_problems(n)
        if problems:
            unverified_night.append({
                "domain": n.domain, "title": n.title, "summary": n.summary,
                "reason": "検証済みの証拠が足りないため成果に数えません",
                "missing": problems})
            continue
        if night_window is not None:
            seen = _aware_epoch(n.verified_at)
            if seen is None or not (night_window[0] <= seen <= night_window[1]):
                # 有効な成果でも、対象時間帯より前のものは今夜の新成果に数えない
                earlier_results.append({"title": n.title, "domain": n.domain,
                                        "verified_at": n.verified_at,
                                        "artifact_ref": n.reference})
                continue
        night_results.append(n)
    reconcile_rows = [
        {"task_id": str(r.get("task_id", "")), "domain": str(r.get("domain", "")),
         "title": str(r.get("title", "")),
         "reasons": [str(x) for x in (r.get("reasons") or [])]}
        for r in (reconcile_items or [])]
    running_loops = list(running_loops or [])
    disabled = [d for d in (disabled_domains or []) if d in DOMAIN_IDS]
    unknown_disabled = [d for d in (disabled_domains or []) if d not in DOMAIN_IDS]
    kpis = kpis or {}
    warnings = list(warnings or [])
    # 停止理由は朝報の先頭に出す (長さだけ制限し、黙って落とさない)
    stop_reasons = [str(r)[:200] for r in (stop_reasons or []) if str(r).strip()]
    # 分野アダプタの提案 (設定の閾値が効いた結果)。本文ペイロードは受け取らない
    proposal_rows = [
        {"domain": str(p.get("domain", "")),
         "domain_label": DOMAIN_LABELS.get(str(p.get("domain", "")),
                                           str(p.get("domain", ""))),
         "action": str(p.get("action", "")),
         "rationale": str(p.get("rationale", ""))[:200],
         "priority": float(p.get("priority", 0.0)),
         "gate": str(p.get("gate", ""))}
        for p in (proposals or [])]

    def night_dict(n: NightResult) -> dict:
        return {"domain": n.domain,
                "domain_label": DOMAIN_LABELS.get(n.domain, n.domain),
                "title": n.title, "summary": n.summary,
                "evidence_count": n.evidence_count,
                "verified_at": n.verified_at, "outcome_id": n.outcome_id,
                "reference": n.reference, "input_version": n.input_version,
                "window_start": n.window_start, "window_end": n.window_end}

    tabs: dict[str, dict] = {}
    for domain_id, label in DOMAINS:
        domain_tasks = [t for t in tasks if t.domain == domain_id]
        counts = _empty_counts()
        unverified_done = 0
        for t in domain_tasks:
            if t.state in counts:
                if t.state == "done" and not t.current:
                    unverified_done += 1
                else:
                    counts[t.state] += 1
        tabs[domain_id] = {
            "domain": domain_id,
            "label": label,
            "disabled": domain_id in disabled,
            "counts": counts,
            "done_unverified": unverified_done,
            "task_total": len(domain_tasks),
            "tasks": [
                {"task_id": t.task_id, "title": t.title, "state": t.state,
                 "detail": t.detail, "component": t.component}
                for t in domain_tasks
            ],
            "approvals": [a.to_dict() for a in approvals if a.domain == domain_id],
            "night_results": [night_dict(n) for n in night_results
                              if n.domain == domain_id],
            "kpi": dict(kpis.get(domain_id, {})),
        }

    # 総数は全タスクから数える。未知分野をタブ外として落とさない。
    total_counts = _empty_counts()
    unknown_state_count = 0
    done_unverified_total = 0
    for t in tasks:
        if t.state in total_counts:
            if t.state == "done" and not t.current:
                done_unverified_total += 1
            else:
                total_counts[t.state] += 1
        else:
            unknown_state_count += 1
    unknown_tasks = [t for t in tasks if t.domain not in DOMAIN_IDS]
    approval_by_kind = {"gate": 0, "user_fact": 0, "reconcile": 0,
                        "recovery": 0, "other": 0}
    for a in approvals:
        approval_by_kind[a.kind if a.kind in approval_by_kind else "other"] += 1

    blocked = sum(v for k, v in total_counts.items() if k.startswith("blocked-"))
    # 同じタスクの照合待ちが行と承認カードの両方にあっても1件と数える
    needs_reconcile = len(
        {r["task_id"] or f"row:{i}" for i, r in enumerate(reconcile_rows)}
        | {a.task_id or a.approval_id for a in approvals
           if a.kind in ("reconcile", "recovery")})
    if disabled or unknown_disabled:
        status = "disabled"
    elif needs_reconcile:
        # 照合待ちは正常な完了・待機に見せない (CL-03)
        status = "needs_reconcile"
    elif warnings or unknown_tasks or unknown_state_count:
        status = "warning"
    elif approvals:
        status = "waiting_for_user"
    elif total_counts["failed"] or total_counts["held"] or blocked:
        status = "blocked"
    elif running_loops or total_counts["running"]:
        status = "running"
    elif total_counts["ready"]:
        status = "ready"
    else:
        status = "waiting"  # 実行中0・次工程0。稼働中とは言わない

    return {
        "component": "UIX-01",
        "scope": "local_or_private_only",  # 修正I: 公開ホストへ出さない
        "overview": {
            "status": status,
            "warnings": warnings,
            "warning_count": len(warnings),
            # 障害分野は最上段（事前レビュー修正Dと連動）
            "stop_reasons": stop_reasons,
            "proposals": proposal_rows,
            "proposal_count": len(proposal_rows),
            "disabled_domains": [
                {"domain": d, "label": DOMAIN_LABELS[d]} for d in disabled
            ] + [{"domain": d, "label": d} for d in unknown_disabled],
            "counts": total_counts,
            "task_total": len(tasks),
            "unknown_domain_task_count": len(unknown_tasks),
            "unknown_domain_tasks": [
                {"task_id": t.task_id, "domain": t.domain, "title": t.title,
                 "state": t.state} for t in unknown_tasks],
            "unknown_state_task_count": unknown_state_count,
            "night_results": [night_dict(n) for n in night_results],
            "night_results_measured": night_measured,
            "night_result_count": len(night_results) if night_measured else None,
            "unverified_night_results": unverified_night,
            "unverified_night_result_count": len(unverified_night),
            "earlier_results": [dict(e) for e in earlier_results],
            "needs_reconcile": needs_reconcile,
            "needs_reconcile_items": reconcile_rows,
            "completed_history": total_counts["done"] + done_unverified_total,
            "completed_current": total_counts["done"],
            "running_loops": [
                {"loop_id": str(l.get("loop_id", "")),
                 "domain": str(l.get("domain", "")),
                 "domain_label": DOMAIN_LABELS.get(str(l.get("domain", "")),
                                                   str(l.get("domain", ""))),
                 "state": str(l.get("state", "running")),
                 "title": str(l.get("title", ""))}
                for l in running_loops
            ],
            "running_loop_count": len(running_loops),
            "ready_count": total_counts["ready"],
            # 承認待ちは全分野を1か所へ集約
            "approvals": [a.to_dict() for a in approvals],
            "approval_count": len(approvals),
            "approval_counts_by_kind": approval_by_kind,
        },
        "tabs": [tabs[d] for d in DOMAIN_IDS],
    }
