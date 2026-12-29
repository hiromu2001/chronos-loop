"""OBS-02 Speculative Frontload Engine: 分岐先回り生成。

待機中タスク（採点待ち・判定待ち・制限待ち・ユーザー事実待ち・実行中）の
待ち時間を直列にしないため、3分岐の ready サブタスクを先回り生成する:
  - success_branch: 成功時次工程の「準備」（成果物が来たら即昇格できる形）
  - failure_branch: 失敗時切り分け工程の「準備」
  - independent_verification: 結果に依存しない独立検証（即実行可）
分岐は準備（prepare_only）までで、越境操作は含めない。生成は決定的IDで
冪等（既存IDとは重複生成しない）。各サブタスクに巻き戻し手順を付ける。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from ..contracts.types import TASK_STATES

WAITING_STATES = frozenset({
    "running", "scheduled", "blocked-judge", "blocked-limit",
    "blocked-gate", "blocked-user-fact",
})
BRANCHES = ("success_branch", "failure_branch", "independent_verification")

# 越境操作を示す語。これを含む分岐は準備のみ＋ユーザーゲート必須に落とす。
_GATE_WORDS = ("submit", "提出", "publish", "公開", "delete", "削除",
               "purchase", "課金", "send", "送信", "push")


@dataclass
class WaitingTask:
    task_id: str
    title: str
    state: str
    domain: str = ""
    priority: int = 50            # 大きいほど優先
    deadline_ts: Optional[float] = None
    next_on_success: str = ""     # 成功時次工程の説明（空なら汎用文を生成）
    failure_triage: str = ""      # 失敗時切り分けの説明
    independent_verification: str = ""  # 独立検証の説明
    epoch: int = 0

    def __post_init__(self):
        if self.state not in TASK_STATES:
            raise ValueError(f"未知のタスク状態: {self.state}")


@dataclass
class SubTask:
    task_id: str
    parent_id: str
    branch: str
    title: str
    state: str = "ready"
    domain: str = ""
    priority: int = 50
    speculative: bool = True       # 結果確定前の先回りか
    execution_mode: str = "prepare_only"  # prepare_only / execute
    requires_user_gate: bool = False
    condition: str = ""            # 昇格条件（例: parent done）
    rollback: str = ""             # auto-actions.log 用の巻き戻し手順
    epoch: int = 0

    def auto_action_log_line(self) -> str:
        return (f"frontload {self.task_id} branch={self.branch} "
                f"parent={self.parent_id} rollback: {self.rollback}")


def _branch_specs(task: WaitingTask) -> list[tuple[str, str, str, bool]]:
    """(branch, title, condition, speculative) の3分岐。"""
    success = task.next_on_success or f"{task.title} 成功時の次工程を準備する"
    failure = task.failure_triage or f"{task.title} 失敗時の切り分け手順を準備する"
    verify = task.independent_verification or f"{task.title} の結果に依存しない検証を進める"
    return [
        ("success_branch", success, f"{task.task_id} が done になったら昇格", True),
        ("failure_branch", failure, f"{task.task_id} が failed になったら昇格", True),
        ("independent_verification", verify, "条件なし（即実行可）", False),
    ]


def generate_frontload(
    waiting: Iterable[WaitingTask],
    existing_ids: Iterable[str] = (),
    *,
    now_ts: float = 0.0,
    max_total: Optional[int] = None,
    branches: tuple = BRANCHES,
) -> list[SubTask]:
    """待機タスク群から ready サブタスクを生成する（冪等・優先度順）。

    - 待機状態でないタスク（ready/done/failed/held）は対象外。
    - 既存IDと衝突する分岐は生成しない（再実行しても増えない）。
    - 優先度: 締切が近いほど・priority が大きいほど先。max_total で上限。
    """
    existing = set(existing_ids)
    scored: list[tuple[float, SubTask]] = []
    for task in waiting:
        if task.state not in WAITING_STATES:
            continue
        urgency = 0.0
        if task.deadline_ts is not None:
            hours_left = max((task.deadline_ts - now_ts) / 3600.0, 0.0)
            urgency = 100.0 / (1.0 + hours_left)  # 締切直前で最大+100
        for branch, title, condition, speculative in _branch_specs(task):
            if branch not in branches:
                continue
            sub_id = f"{task.task_id}:frontload:{branch}"
            if sub_id in existing:
                continue
            gate = any(w in title.lower() for w in _GATE_WORDS)
            sub = SubTask(
                task_id=sub_id, parent_id=task.task_id, branch=branch,
                title=title, domain=task.domain,
                priority=task.priority, speculative=speculative,
                execution_mode="execute" if branch == "independent_verification"
                               and not gate else "prepare_only",
                requires_user_gate=gate, condition=condition,
                rollback=f"{sub_id} の準備成果物を破棄し親タスクのみ残す",
                epoch=task.epoch,
            )
            # 独立検証は即効くので同親内では最優先、次に成功分岐、失敗分岐
            branch_bonus = {"independent_verification": 30,
                            "success_branch": 20, "failure_branch": 10}[branch]
            scored.append((task.priority + urgency + branch_bonus, sub))
    scored.sort(key=lambda x: (-x[0], x[1].task_id))
    result = [s for _, s in scored]
    return result[:max_total] if max_total is not None else result
