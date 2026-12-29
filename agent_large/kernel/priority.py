"""KRN-04 分野横断優先度調停。

優先度スコア = (締切緊急度 × 期待成果 × 催促/負担削減度) ÷ 資源コスト
（設計 KRN-04）。締切緊急度は残時間から単調に決まる決定的関数。
容量・分野別上限・資源予算の制約下で貪欲にディスパッチ計画を作る。
"""
from __future__ import annotations

import math
import time


def deadline_urgency(deadline: float | None, now: float) -> float:
    """締切緊急度。締切なし=1.0、72時間前=1.0、接近で増大、超過で大きく跳ねる。

    - 残り >= 72h: 72/残り時間 を下限0.25で（遠い締切は緩やかに下げる）
    - 残り < 72h: 72/残り時間（上限10）
    - 超過: 10 + min(10, 超過日数)（上限20）
    """
    if deadline is None:
        return 1.0
    hours_left = (float(deadline) - float(now)) / 3600.0
    if hours_left <= 0:
        overdue_days = -hours_left / 24.0
        return 10.0 + min(10.0, overdue_days)
    return max(0.25, min(10.0, 72.0 / hours_left))


def priority_score(task: dict, now: float | None = None) -> float:
    now = time.time() if now is None else float(now)
    cost = float(task.get("cost", 1.0))
    if cost <= 0:
        raise ValueError("cost は正でなければならない")
    expected = float(task.get("expected_value", 1.0))
    burden = float(task.get("burden_reduction", 1.0))
    if expected < 0 or burden < 0:
        raise ValueError("expected_value / burden_reduction は非負")
    urgency = deadline_urgency(task.get("deadline"), now)
    return urgency * expected * burden / cost


def explain(task: dict, now: float | None = None) -> dict:
    """スコア内訳（報告で根拠を示すための分解）。"""
    now = time.time() if now is None else float(now)
    urgency = deadline_urgency(task.get("deadline"), now)
    expected = float(task.get("expected_value", 1.0))
    burden = float(task.get("burden_reduction", 1.0))
    cost = float(task.get("cost", 1.0))
    return {
        "task_id": task["task_id"], "domain": task.get("domain", ""),
        "deadline_urgency": urgency, "expected_value": expected,
        "burden_reduction": burden, "cost": cost,
        "score": priority_score(task, now),
        "formula": "(締切緊急度 × 期待成果 × 負担削減度) ÷ 資源コスト",
    }


def _ranked(tasks: list[dict], now: float) -> list[dict]:
    rows = [explain(t, now) | {"deadline": t.get("deadline"),
                                "state": t.get("state", "")} for t in tasks]
    # スコア降順、同点は締切が近い順（なしは最後）、最後に task_id で決定的に
    rows.sort(key=lambda r: (-r["score"], r["deadline"] is None,
                             r["deadline"] or math.inf, r["task_id"]))
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
    return rows


def arbitrate(tasks: list[dict], now: float | None = None,
              capacity: int | None = None,
              domain_caps: dict | None = None,
              resource_budget: float | None = None) -> dict:
    """ready タスクを分野横断で順位付けし、制約下で選択する。

    返り値: {"dispatch": [選択行...], "deferred": [見送り行（理由付き）...],
             "excluded": [ready以外...]}
    制約: capacity=同時実行上限、domain_caps=分野別上限、
          resource_budget=選択コスト合計の上限。貪欲法（高スコア順）。
    """
    now = time.time() if now is None else float(now)
    ready = [t for t in tasks if t.get("state") == "ready"]
    excluded = [{"task_id": t["task_id"], "state": t.get("state", ""),
                 "reason": "readyでない"} for t in tasks
                if t.get("state") != "ready"]
    dispatch, deferred = [], []
    spent = 0.0
    per_domain: dict[str, int] = {}
    for row in _ranked(ready, now):
        reason = None
        if capacity is not None and len(dispatch) >= capacity:
            reason = "同時実行上限"
        elif (domain_caps and row["domain"] in domain_caps
              and per_domain.get(row["domain"], 0) >= domain_caps[row["domain"]]):
            reason = f"分野上限({row['domain']})"
        elif (resource_budget is not None
              and spent + row["cost"] > resource_budget):
            reason = "資源予算超過"
        if reason:
            deferred.append(row | {"selected": False, "reason": reason})
        else:
            dispatch.append(row | {"selected": True, "reason": "選択"})
            spent += row["cost"]
            per_domain[row["domain"]] = per_domain.get(row["domain"], 0) + 1
    return {"dispatch": dispatch, "deferred": deferred, "excluded": excluded,
            "total_cost": spent}


def night_batch(tasks: list[dict], now: float | None = None,
                window_hours: float = 6.0,
                resource_budget: float | None = None) -> dict:
    """夜間バッチ割当: cost を所要時間(h)として窓に収まる分を高スコア順に詰める。

    大きすぎて入らないタスクは飛ばして次を試す（窓の無駄を減らす）。
    """
    now = time.time() if now is None else float(now)
    ready = [t for t in tasks if t.get("state") == "ready"]
    selected, skipped, used = [], [], 0.0
    for row in _ranked(ready, now):
        fits_window = used + row["cost"] <= window_hours
        fits_budget = (resource_budget is None
                       or used + row["cost"] <= resource_budget)
        if fits_window and fits_budget:
            selected.append(row | {"selected": True, "reason": "夜間割当"})
            used += row["cost"]
        else:
            skipped.append(row | {"selected": False,
                                  "reason": "夜間窓/予算に収まらない"})
    return {"batch": selected, "skipped": skipped, "used_hours": used,
            "window_hours": window_hours}
