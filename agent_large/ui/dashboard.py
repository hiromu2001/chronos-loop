"""UIX-01 一覧画面データ生成。

全分野オーバービュー（夜間成果・稼働ループ・承認待ち1か所集約）＋
7分野別タブの画面データを、台帳集計入力から純粋関数で作る。
承認カードはペイロードSHA束縛（事前レビュー修正I）: 承認操作は表示内容と
同一ペイロードであることをSHAで照合できなければ成立しない。
このモジュールは表示データ生成のみで、外部送信・承認実行はしない。
"""
from __future__ import annotations

from dataclasses import dataclass, field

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


@dataclass
class ApprovalCard:
    """承認待ちカード。payload_sha が表示内容への束縛（修正I）。"""

    approval_id: str
    domain: str
    title: str
    payload: dict = field(default_factory=dict)
    risk: str = ""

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
            "payload_sha": self.payload_sha,
            # 承認ボタンはトークン束縛前提の表示のみ。実送信経路は持たない。
            "action": {"kind": "approve", "mode": "display_only",
                       "binding": "payload_sha", "payload_sha": self.payload_sha},
        }


@dataclass
class NightResult:
    domain: str
    title: str
    summary: str = ""
    evidence_count: int = 0


def _empty_counts() -> dict[str, int]:
    return {s: 0 for s in TASK_STATES}


def build_dashboard(
    tasks: list[TaskItem] | None = None,
    approvals: list[ApprovalCard] | None = None,
    night_results: list[NightResult] | None = None,
    running_loops: list[dict] | None = None,
    disabled_domains: list[str] | None = None,
    kpis: dict[str, dict] | None = None,
) -> dict:
    """一覧画面データを生成する。未知分野のタスクは捨てず unknown へ集約し件数を出す。"""
    tasks = tasks or []
    approvals = approvals or []
    night_results = night_results or []
    running_loops = running_loops or []
    disabled = [d for d in (disabled_domains or []) if d in DOMAIN_IDS]
    kpis = kpis or {}

    tabs: dict[str, dict] = {}
    for domain_id, label in DOMAINS:
        domain_tasks = [t for t in tasks if t.domain == domain_id]
        counts = _empty_counts()
        for t in domain_tasks:
            if t.state in counts:
                counts[t.state] += 1
        tabs[domain_id] = {
            "domain": domain_id,
            "label": label,
            "disabled": domain_id in disabled,
            "counts": counts,
            "tasks": [
                {"task_id": t.task_id, "title": t.title, "state": t.state,
                 "detail": t.detail, "component": t.component}
                for t in domain_tasks
            ],
            "approvals": [a.to_dict() for a in approvals if a.domain == domain_id],
            "night_results": [
                {"title": n.title, "summary": n.summary,
                 "evidence_count": n.evidence_count}
                for n in night_results if n.domain == domain_id
            ],
            "kpi": dict(kpis.get(domain_id, {})),
        }

    total_counts = _empty_counts()
    for tab in tabs.values():
        for state, n in tab["counts"].items():
            total_counts[state] += n
    unknown_tasks = [t for t in tasks if t.domain not in DOMAIN_IDS]

    return {
        "component": "UIX-01",
        "scope": "local_or_private_only",  # 修正I: 公開ホストへ出さない
        "overview": {
            # 障害分野は最上段（事前レビュー修正Dと連動）
            "disabled_domains": [
                {"domain": d, "label": DOMAIN_LABELS[d]} for d in disabled
            ],
            "counts": total_counts,
            "task_total": sum(total_counts.values()),
            "unknown_domain_task_count": len(unknown_tasks),
            "night_results": [
                {"domain": n.domain,
                 "domain_label": DOMAIN_LABELS.get(n.domain, n.domain),
                 "title": n.title, "summary": n.summary,
                 "evidence_count": n.evidence_count}
                for n in night_results
            ],
            "night_result_count": len(night_results),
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
            # 承認待ちは全分野を1か所へ集約
            "approvals": [a.to_dict() for a in approvals],
            "approval_count": len(approvals),
        },
        "tabs": [tabs[d] for d in DOMAIN_IDS],
    }
