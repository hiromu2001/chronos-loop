"""KRN-03 目標DAG分解・次目標逆算。

長期目標を工程DAG（本命枝＋分岐先回り枝）へ分解し、依存解決で ready を算出する。
工程完了時は、後続工程の解放と、完了目標の follow_ups（次目標候補）の起票候補を返す。
"""
from __future__ import annotations

from agent_large.kernel.ledger import DuplicateTask, KernelError, Ledger


class DagError(KernelError):
    pass


def _specs_from_goal(goal: dict) -> list[dict]:
    goal_id = goal.get("goal_id")
    if not goal_id:
        raise DagError("goal_id は必須")
    steps = list(goal.get("steps") or [])
    branches = list(goal.get("branches") or [])
    if not steps and not branches:
        raise DagError(f"目標 {goal_id} に steps/branches がない")
    specs, seen = [], set()
    for branch_flag, group in ((False, steps), (True, branches)):
        for step in group:
            step_id = step.get("step_id")
            if not step_id:
                raise DagError(f"目標 {goal_id} の工程に step_id がない")
            task_id = f"{goal_id}:{step_id}"
            if task_id in seen:
                raise DagError(f"工程重複: {task_id}")
            seen.add(task_id)
            deps = []
            for dep in step.get("depends_on") or ():
                # "step" は同一目標内、"goal:step" は他目標の工程を指す
                deps.append(dep if ":" in str(dep) else f"{goal_id}:{dep}")
            specs.append({
                "task_id": task_id,
                "title": step.get("title", step_id),
                "domain": step.get("domain", goal.get("domain", "")),
                "depends_on": deps,
                "deadline": step.get("deadline", goal.get("deadline")),
                "expected_value": float(step.get("expected_value",
                                                 goal.get("expected_value", 1.0))),
                "burden_reduction": float(step.get("burden_reduction",
                                                   goal.get("burden_reduction", 1.0))),
                "cost": float(step.get("cost", 1.0)),
                "payload": {"goal_id": goal_id, "step_id": step_id,
                            "branch": branch_flag},
            })
    return specs


def topological_sort(specs: list[dict]) -> list[dict]:
    """依存順に並べる。未知依存・循環は DagError（循環ノードを明示）。"""
    by_id = {s["task_id"]: s for s in specs}
    if len(by_id) != len(specs):
        raise DagError("task_id 重複")
    for s in specs:
        for dep in s["depends_on"]:
            if dep not in by_id:
                raise DagError(f"未知の依存: {s['task_id']} -> {dep}")
    indegree = {tid: 0 for tid in by_id}
    children = {tid: [] for tid in by_id}
    for s in specs:
        for dep in s["depends_on"]:
            indegree[s["task_id"]] += 1
            children[dep].append(s["task_id"])
    # 決定的順序: 入次数0を task_id 順に処理
    ready = sorted(t for t, d in indegree.items() if d == 0)
    order = []
    while ready:
        tid = ready.pop(0)
        order.append(by_id[tid])
        for child in sorted(children[tid]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()
    if len(order) != len(specs):
        cyclic = sorted(t for t, d in indegree.items() if d > 0)
        raise DagError(f"DAGに循環がある: {cyclic}")
    return order


def decompose_goal(goal: dict) -> list[dict]:
    """目標dict -> 依存順のタスク仕様リスト（本命枝＋先回り枝）。"""
    return topological_sort(_specs_from_goal(goal))


def critical_path(specs: list[dict]) -> dict:
    """cost を所要量とみなした最長経路（クリティカルパス）。"""
    ordered = topological_sort(specs)
    best: dict[str, tuple[float, list[str]]] = {}
    for s in ordered:
        preds = [best[d] for d in s["depends_on"]]
        base_cost, base_path = max(preds, key=lambda p: p[0]) if preds else (0.0, [])
        best[s["task_id"]] = (base_cost + float(s["cost"]),
                              base_path + [s["task_id"]])
    total, path = max(best.values(), key=lambda p: p[0])
    return {"path": path, "total_cost": total}


def register_dag(ledger: Ledger, specs: list[dict], killswitch=None) -> dict:
    """DAGを台帳へ登録する。依存が全て done/なしなら ready、他は scheduled。

    既存タスクは冪等にスキップする（再登録で二重起票しない）。
    killswitch 指定時は、停止中・状態不明の分野・スキルのタスクを ready に
    せず scheduled で登録する (P0-08: 停止中に実行可能状態を作らない)。
    """
    def _stopped(spec: dict) -> bool:
        if killswitch is None:
            return False
        payload = spec.get("payload") or {}
        skill = str(payload.get("skill") or "") if isinstance(payload, dict) else ""
        try:
            ok, _ = killswitch.check_automatic(str(spec.get("domain") or ""),
                                               skill)
        except Exception:
            return True
        return not ok

    created, skipped = [], []
    for spec in topological_sort(specs):
        if ledger.find_task(spec["task_id"]) is not None:
            skipped.append(spec["task_id"])
            continue
        deps_done = all(
            (dep := ledger.find_task(d)) is not None
            and dep.get("state") == "done"
            and not dep.get("legacy_unverified")
            for d in spec["depends_on"])
        state = "ready" if deps_done and not _stopped(spec) else "scheduled"
        ledger.create_task(state=state, **spec)
        created.append(spec["task_id"])
    return {"created": created, "skipped": skipped}


def _done_ids(tasks: list[dict]) -> set:
    """依存解放に使う完了集合。旧版で完了し未再検証のものは解放しない。"""
    return {t["task_id"] for t in tasks
            if t["state"] == "done" and not t.get("legacy_unverified")}


def compute_ready(tasks: list[dict]) -> list[str]:
    """state=ready かつ依存が全て done のタスクID（実行可能集合）。"""
    done = _done_ids(tasks)
    return sorted(t["task_id"] for t in tasks
                  if t["state"] == "ready"
                  and all(d in done for d in t["depends_on"]))


def promotable(tasks: list[dict]) -> list[str]:
    """scheduled のうち依存が全て done で ready へ昇格できるもの。"""
    done = _done_ids(tasks)
    return sorted(t["task_id"] for t in tasks
                  if t["state"] == "scheduled"
                  and all(d in done for d in t["depends_on"]))


def refresh_ready(ledger: Ledger, killswitch=None) -> list[str]:
    """依存解放された scheduled を ready へ昇格させる。昇格IDを返す。

    killswitch 指定時は後続解放の直前に全体・全自動・分野・スキルの
    停止を確認し、停止中・状態不明ならそのタスクを昇格しない (P0-08)。"""
    def _allowed(task: dict) -> bool:
        if killswitch is None:
            return True
        domain = str(task.get("domain") or "")
        payload = task.get("payload") or {}
        skill = str(payload.get("skill") or "") if isinstance(payload, dict) else ""
        try:
            ok, _ = killswitch.check_automatic(domain, skill)
        except Exception:
            return False
        return bool(ok)

    all_tasks = ledger.list_tasks()
    by_id = {t["task_id"]: t for t in all_tasks}
    if killswitch is not None:
        try:
            ok, _ = killswitch.check_automatic("")
        except Exception:
            return []
        if not ok:
            return []
    promoted = []
    for task_id in promotable(all_tasks):
        if not _allowed(by_id.get(task_id) or {}):
            continue
        ledger.transition(task_id, "ready", component="KRN-03")
        promoted.append(task_id)
    return promoted


def blocked_by(tasks: list[dict]) -> dict[str, list[str]]:
    """未完了依存を持つタスク -> 未完了依存リスト（待ち理由の明示）。"""
    done = _done_ids(tasks)
    result = {}
    for t in tasks:
        if t["state"] in ("done", "failed"):
            continue
        pending = [d for d in t["depends_on"] if d not in done]
        if pending:
            result[t["task_id"]] = pending
    return result


def next_goal_candidates(tasks: list[dict], goals: list[dict],
                         limit: int = 10) -> list[dict]:
    """次目標候補を逆算する。

    候補種別:
    - next_step: 進行中目標で依存が解けた次の工程（まだ ready でないもの含む）
    - follow_up: 全工程 done の目標が宣言する後続目標で、未起票のもの
    - new_goal: 前提目標が全て完了し、工程が未起票の目標
    スコアは 締切なし簡易式 expected*burden/cost（精密調停は KRN-04）。
    """
    by_id = {t["task_id"]: t for t in tasks}
    done = {tid for tid, t in by_id.items()
            if t["state"] == "done" and not t.get("legacy_unverified")}
    candidates = []

    def score(expected, burden, cost):
        return float(expected) * float(burden) / max(float(cost), 1e-9)

    goal_complete = {}
    for goal in goals:
        specs = _specs_from_goal(goal)
        goal_complete[goal["goal_id"]] = all(
            s["task_id"] in done for s in specs if not s["payload"]["branch"])

    for goal in goals:
        goal_id = goal["goal_id"]
        specs = _specs_from_goal(goal)
        main = [s for s in specs if not s["payload"]["branch"]]
        registered = [s for s in specs if s["task_id"] in by_id]
        if goal_complete[goal_id] and registered:
            for follow in goal.get("follow_ups") or ():
                fid = follow.get("goal_id") if isinstance(follow, dict) else follow
                if any(t["payload"].get("goal_id") == fid for t in tasks):
                    continue  # 起票済み
                f = follow if isinstance(follow, dict) else {}
                candidates.append({
                    "kind": "follow_up", "goal_id": fid,
                    "title": f.get("title", fid), "from_goal": goal_id,
                    "domain": f.get("domain", goal.get("domain", "")),
                    "score": score(f.get("expected_value", 1.0),
                                   f.get("burden_reduction", 1.0),
                                   f.get("cost", 1.0)),
                    "reason": f"目標 {goal_id} 完了による次目標",
                })
            continue
        if not registered:
            prereqs = goal.get("depends_on_goals") or ()
            if all(goal_complete.get(p, False) for p in prereqs):
                candidates.append({
                    "kind": "new_goal", "goal_id": goal_id,
                    "title": goal.get("title", goal_id),
                    "domain": goal.get("domain", ""),
                    "score": score(goal.get("expected_value", 1.0),
                                   goal.get("burden_reduction", 1.0),
                                   goal.get("cost", 1.0)),
                    "reason": "前提目標が全て完了し未起票",
                })
            continue
        for spec in specs:
            task = by_id.get(spec["task_id"])
            if task is None or task["state"] in ("done", "running", "failed"):
                continue
            if all(d in done for d in spec["depends_on"]):
                candidates.append({
                    "kind": "next_step", "goal_id": goal_id,
                    "task_id": spec["task_id"], "title": spec["title"],
                    "domain": spec["domain"], "branch": spec["payload"]["branch"],
                    "score": score(spec["expected_value"],
                                   spec["burden_reduction"], spec["cost"]),
                    "reason": "依存が解けた次工程",
                })
    candidates.sort(key=lambda c: (-c["score"], c["goal_id"],
                                   c.get("task_id", "")))
    return candidates[:limit]


def parallel_branch_candidates(tasks: list[dict]) -> list[dict]:
    """待ち時間中の並行候補: blocked/running がある分野と独立に進められる
    ready タスク（依存が解けているもの）を返す（直列待ちを作らない）。"""
    ready_ids = set(compute_ready(tasks))
    waiting_domains = {t["domain"] for t in tasks
                       if t["state"].startswith("blocked") or t["state"] == "running"}
    return [{"task_id": t["task_id"], "domain": t["domain"],
             "reason": "待ちと独立に並行実行可能"}
            for t in tasks if t["task_id"] in ready_ids
            and t["domain"] not in waiting_domains]
