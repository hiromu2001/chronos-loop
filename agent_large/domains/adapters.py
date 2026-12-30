"""DOM-01 7分野アダプタ (Public Core)。

分野名と汎用制約のみを置く。対象名・個人数値・閾値は config 注入であり、
既定値は汎用的なものに限る。どのアダプタも外部効果を持たず、提案を返すだけ。
"""
from __future__ import annotations

from typing import Any, Mapping

from .base import (
    ActionProposal,
    DomainAdapter,
    Observation,
    backlog_priority,
    deadline_plan,
    floor_guard,
    free_slots,
    goal_gap,
    is_number,
    overlapping_pairs,
    progress_drift,
    require_bool,
    require_count,
    require_number,
    total_cost,
)


def _items(raw: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    v = raw.get(key, [])
    if v is None:
        return []
    if not isinstance(v, (list, tuple)) or any(not isinstance(x, Mapping) for x in v):
        raise ValueError(f"{key} must be a list of mappings")
    return list(v)


def _item_id(item: Mapping[str, Any], fallback: str) -> str:
    v = item.get("id", fallback)
    return str(v)[:64]


# ---------------------------------------------------------------- Research

class ResearchAdapter(DomainAdapter):
    """順位・スコア・締切・残提出枠から次実験/候補検証を提案する。

    提出そのものは提案に含めても必ずユーザーゲート (submit) になり、
    このアダプタが提出を実行することはない。
    config: target_rank_fraction (目標順位帯の割合), score_min/score_max,
            experiments_capacity_per_day
    """
    domain_id = "research"

    def _normalize(self, raw):
        metrics = {
            "score": require_number(raw, "score"),
            "rank": require_count(raw, "rank", minimum=1),
            "total_teams": require_count(raw, "total_teams", minimum=1),
            "deadline_ts": require_number(raw, "deadline_ts"),
            "remaining_submissions": require_count(raw, "remaining_submissions"),
            "experiments_planned": require_count(raw, "experiments_planned"),
            "experiments_done": require_count(raw, "experiments_done"),
            "candidate_verified": 1.0 if require_bool(
                raw, "candidate_verified", default=False) else 0.0,
        }
        if metrics["rank"] is not None and metrics["total_teams"] is not None \
                and metrics["rank"] > metrics["total_teams"]:
            raise ValueError("rank must be <= total_teams")
        lo, hi = self.cfg_number("score_min"), self.cfg_number("score_max")
        if metrics["score"] is not None:
            if lo is not None and metrics["score"] < lo:
                raise ValueError("score below configured minimum")
            if hi is not None and metrics["score"] > hi:
                raise ValueError("score above configured maximum")
        fields: dict[str, Any] = {}
        if metrics["rank"] is not None and metrics["total_teams"]:
            fields["rank_fraction"] = metrics["rank"] / metrics["total_teams"]
        return metrics, fields

    def _propose(self, obs):
        out: list[ActionProposal] = []
        target_frac = self.cfg_number("target_rank_fraction")
        rank_frac = obs.fields.get("rank_fraction")
        deadline = obs.metric("deadline_ts")
        planned = obs.metric("experiments_planned", 0.0) or 0.0
        done = obs.metric("experiments_done", 0.0) or 0.0
        remaining_exp = max(0.0, planned - done)
        plan = None
        if deadline is not None:
            plan = deadline_plan(obs.ts, deadline, remaining_exp,
                                 self.cfg_number("experiments_capacity_per_day"))
        urgency = plan["urgency"] if plan else 30.0

        if rank_frac is not None and target_frac is not None and rank_frac > target_frac:
            out.append(self.make_proposal(
                "run_experiment",
                "current rank fraction is outside the configured target band",
                max(50.0, urgency),
                {"rank_fraction": rank_frac, "target_rank_fraction": target_frac,
                 "remaining_experiments": remaining_exp},
                ("experiment_record", "local_validation")))
        if remaining_exp > 0 and plan is not None and plan["feasible"] is False:
            out.append(self.make_proposal(
                "replan_experiments",
                "remaining experiments exceed capacity before the deadline",
                85.0, {"days_left": plan["days_left"], "slack_days": plan["slack_days"]},
                ("replan_record",)))
        if not obs.metric("candidate_verified", 0.0):
            out.append(self.make_proposal(
                "verify_candidate",
                "no verified candidate yet; validate format and integrity locally",
                max(40.0, urgency - 10.0), {},
                ("integrity_check", "format_check")))
        else:
            remaining_subs = obs.metric("remaining_submissions")
            if remaining_subs is None:
                # 欠測を「残枠あり」と扱わない。先に残数確認を促す。
                out.append(self.make_proposal(
                    "check_remaining_submissions",
                    "candidate is verified but remaining submissions are unknown; "
                    "confirm the remaining count before proposing submission",
                    max(45.0, urgency), {},
                    ("submission_count_record",)))
            elif remaining_subs > 0:
                out.append(self.make_proposal(
                    "submit", "verified candidate is ready; submission needs the user gate",
                    max(45.0, urgency), {},
                    ("integrity_check", "submission_receipt")))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action == "submit":
            if not obs.metric("candidate_verified", 0.0):
                v.append("submission proposed without a verified candidate")
            remaining = obs.metric("remaining_submissions")
            if remaining is None:
                v.append("submission proposed with unknown remaining submissions")
            elif remaining <= 0:
                v.append("submission proposed with no remaining submissions")
        return v


# ---------------------------------------------------------------- 学習

class StudyAdapter(DomainAdapter):
    """進捗ズレ・締切逆算・模擬ゲート・復習可否を提案する。

    config: pass_threshold (0..1), capacity_units_per_day, drift_tolerance
    入力 fields: completed_topics (件数のみ使う。教材名は保持しない)
    """
    domain_id = "study"

    def _normalize(self, raw):
        metrics = {
            "planned_units": require_number(raw, "planned_units", minimum=0),
            "completed_units": require_number(raw, "completed_units", minimum=0),
            "total_units": require_number(raw, "total_units", minimum=0),
            "deadline_ts": require_number(raw, "deadline_ts"),
            "mock_score": require_number(raw, "mock_score", minimum=0, maximum=1),
            "free_slot_available": 1.0 if require_bool(
                raw, "free_slot_available", default=False) else 0.0,
        }
        if metrics["total_units"] is not None and metrics["completed_units"] is not None \
                and metrics["completed_units"] > metrics["total_units"]:
            raise ValueError("completed_units must be <= total_units")
        topics = raw.get("completed_topics", [])
        if not isinstance(topics, (list, tuple)):
            raise ValueError("completed_topics must be a list")
        # 件数だけ保持し、教材・分野の固有名は Public Core に残さない。
        fields = {"completed_topic_count": len(topics)}
        if metrics["total_units"]:
            fields["coverage"] = (metrics["completed_units"] or 0.0) / metrics["total_units"]
        return metrics, fields

    def _propose(self, obs):
        out: list[ActionProposal] = []
        planned = obs.metric("planned_units")
        completed = obs.metric("completed_units")
        tol = self.cfg_number("drift_tolerance", 0.05) or 0.0
        if planned is not None and completed is not None:
            drift = progress_drift(planned, completed, tol)
            if drift["status"] == "behind":
                out.append(self.make_proposal(
                    "catch_up_study", "completed units are behind the plan",
                    70.0, {"ratio": drift["ratio"], "drift": drift["drift"]},
                    ("study_record",)))
            elif drift["status"] == "ahead":
                out.append(self.make_proposal(
                    "advance_study", "completed units are ahead of the plan",
                    35.0, {"ratio": drift["ratio"], "drift": drift["drift"]},
                    ("study_record",)))
        total, deadline = obs.metric("total_units"), obs.metric("deadline_ts")
        if total is not None and completed is not None and deadline is not None:
            plan = deadline_plan(obs.ts, deadline, max(0.0, total - completed),
                                 self.cfg_number("capacity_units_per_day"))
            if plan["feasible"] is False or plan["overdue"]:
                out.append(self.make_proposal(
                    "replan_study", "remaining units do not fit capacity before the deadline",
                    85.0, {"days_left": plan["days_left"],
                           "required_per_day": plan["required_per_day"]},
                    ("replan_record",)))
        threshold = self.cfg_number("pass_threshold")
        mock = obs.metric("mock_score")
        if threshold is not None and mock is not None:
            if mock >= threshold:
                out.append(self.make_proposal(
                    "mock_gate_passed", "mock score meets the configured threshold",
                    60.0, {"mock_score": mock, "pass_threshold": threshold},
                    ("mock_record",)))
            else:
                out.append(self.make_proposal(
                    "focus_weak_areas", "mock score is below the configured threshold",
                    75.0, {"mock_score": mock, "pass_threshold": threshold},
                    ("mock_record", "study_record")))
        # 復習は既習範囲があり、かつ空きがある時だけ (深夜繰越をしない)。
        if obs.fields.get("completed_topic_count", 0) > 0 \
                and obs.metric("free_slot_available", 0.0):
            out.append(self.make_proposal(
                "review_quiz", "completed topics exist and a free slot is available",
                30.0, {"completed_topic_count": obs.fields["completed_topic_count"]},
                ("quiz_record",)))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action == "review_quiz":
            if not obs.fields.get("completed_topic_count", 0):
                v.append("review quiz proposed with no completed topics")
            if not obs.metric("free_slot_available", 0.0):
                v.append("review quiz proposed without a free slot")
        return v


# ---------------------------------------------------------------- 日常

class RoutineAdapter(DomainAdapter):
    """下限ガード・指標C不足・記録欠測・推移ズレを提案する。

    config: amount_floor, amount_ceiling, secondary_target, trend_tolerance
    目標値そのものの変更は goal_change としてユーザーゲートになる。
    """
    domain_id = "routine"
    extra_crossing_actions = frozenset({"change_amount_target", "change_training_load"})

    def _normalize(self, raw):
        metrics = {
            "amount": require_number(raw, "amount", minimum=0),
            "secondary": require_number(raw, "secondary", minimum=0),
            "metric_a": require_number(raw, "metric_a", minimum=0),
            "planned_a": require_number(raw, "planned_a", minimum=0),
            "days_since_record": require_number(raw, "days_since_record", minimum=0),
        }
        return metrics, {}

    def _propose(self, obs):
        out: list[ActionProposal] = []
        floor = self.cfg_number("amount_floor")
        ceiling = self.cfg_number("amount_ceiling")
        amount = obs.metric("amount")
        if amount is not None and (floor is not None or ceiling is not None):
            guard = floor_guard(amount, floor, ceiling)
            if guard["below_floor"]:
                out.append(self.make_proposal(
                    "raise_amount_to_floor",
                    "amount is below the configured floor; never propose below it",
                    90.0, {"amount": amount, "floor": floor,
                           "shortfall": guard["shortfall"],
                           "proposed_amount": guard["guarded"]},
                    ("routine_record",)))
            elif guard["above_ceiling"]:
                out.append(self.make_proposal(
                    "review_amount_ceiling", "amount is above the configured ceiling",
                    55.0, {"amount": amount, "ceiling": ceiling,
                           "proposed_amount": guard["guarded"]},
                    ("routine_record",)))
        secondary_target = self.cfg_number("secondary_target")
        secondary = obs.metric("secondary")
        if secondary_target is not None and secondary is not None and secondary < secondary_target:
            out.append(self.make_proposal(
                "add_secondary", "secondary is below the configured target",
                65.0, {"secondary": secondary, "secondary_target": secondary_target,
                       "shortfall": secondary_target - secondary},
                ("routine_record",)))
        days = obs.metric("days_since_record")
        if days is not None and days >= 1:
            out.append(self.make_proposal(
                "request_record", "daily record is missing; ask once with minimal friction",
                min(80.0, 40.0 + days * 10.0), {"days_since_record": days},
                ("record_receipt",)))
        metric_a, planned = obs.metric("metric_a"), obs.metric("planned_a")
        tol = self.cfg_number("trend_tolerance")
        if metric_a is not None and planned is not None and tol is not None \
                and abs(metric_a - planned) > tol:
            out.append(self.make_proposal(
                "review_trend", "metric_a deviates from plan beyond the configured tolerance",
                60.0, {"metric_a": metric_a, "planned_a": planned,
                       "deviation": metric_a - planned},
                ("metric_record", "trend_review")))
        return out

    def _invariants(self, obs, proposal):
        v = []
        floor = self.cfg_number("amount_floor")
        if proposal is not None and floor is not None:
            proposed = proposal.payload.get("proposed_amount")
            if is_number(proposed) and proposed < floor:
                v.append("proposed amount is below the configured floor")
        return v


# ---------------------------------------------------------------- 予定

class ScheduleAdapter(DomainAdapter):
    """空き時間算出・睡眠確保・重なり検出を提案する。予定変更はユーザーゲート。

    config: min_sleep_minutes, min_block_minutes, buffer_minutes
    入力: window=[start,end], busy=[[start,end],...] (epoch秒。予定名は保持しない),
          sleep_minutes
    """
    domain_id = "schedule"

    def _normalize(self, raw):
        window = raw.get("window")
        busy_raw = raw.get("busy", [])
        if not isinstance(busy_raw, (list, tuple)):
            raise ValueError("busy must be a list of [start, end] intervals")
        busy: list[list[float]] = []
        for iv in busy_raw:
            if not isinstance(iv, (list, tuple)) or len(iv) < 2 \
                    or not is_number(iv[0]) or not is_number(iv[1]) or iv[0] > iv[1]:
                raise ValueError("busy intervals must be [start, end] with start <= end")
            busy.append([float(iv[0]), float(iv[1])])  # 予定名等は捨てる
        fields: dict[str, Any] = {"busy": sorted(busy),
                                  "overlap_count": len(overlapping_pairs(busy))}
        metrics = {"sleep_minutes": require_number(raw, "sleep_minutes", minimum=0),
                   "busy_minutes": sum(e - s for s, e in busy) / 60.0}
        if window is not None:
            min_block = self.cfg_number("min_block_minutes", 0.0) or 0.0
            slots = free_slots(busy, window, min_block)
            fields["free_slots"] = [[s, e] for s, e in slots]
            metrics["free_minutes"] = sum(e - s for s, e in slots) / 60.0
            metrics["window_minutes"] = (float(window[1]) - float(window[0])) / 60.0
        return metrics, fields

    def _propose(self, obs):
        out: list[ActionProposal] = []
        min_sleep = self.cfg_number("min_sleep_minutes")
        sleep = obs.metric("sleep_minutes")
        if min_sleep is not None and sleep is not None and sleep < min_sleep:
            out.append(self.make_proposal(
                "calendar_change",
                "sleep is below the configured minimum; schedule change needs the user gate",
                95.0, {"sleep_minutes": sleep, "min_sleep_minutes": min_sleep,
                       "shortfall_minutes": min_sleep - sleep},
                ("schedule_check",)))
        if obs.fields.get("overlap_count", 0):
            out.append(self.make_proposal(
                "resolve_overlap", "busy intervals overlap each other",
                85.0, {"overlap_count": obs.fields["overlap_count"]},
                ("schedule_check",)))
        slots = obs.fields.get("free_slots") or []
        if slots:
            longest = max(slots, key=lambda s: s[1] - s[0])
            out.append(self.make_proposal(
                "fill_free_slot", "a free slot at or above the configured block size exists",
                40.0, {"slot_start": longest[0], "slot_end": longest[1],
                       "slot_minutes": (longest[1] - longest[0]) / 60.0,
                       "free_slot_count": len(slots)},
                ("schedule_check",)))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action == "fill_free_slot":
            start, end = proposal.payload.get("slot_start"), proposal.payload.get("slot_end")
            for s, e in obs.fields.get("busy", []):
                if is_number(start) and is_number(end) and start < e and s < end:
                    v.append("proposed slot overlaps a busy interval")
                    break
        return v


# ---------------------------------------------------------------- 個人開発

class DevAdapter(DomainAdapter):
    """バックログ優先度と試験状態から次タスクを提案する。

    入力: backlog=[{id, impact, effort, risk, urgency}], tests_passed, tests_failed
    マージ・公開はユーザーゲート。試験失敗中はマージ提案を不変制約で止める。
    """
    domain_id = "dev"

    def _normalize(self, raw):
        items = []
        for i, item in enumerate(_items(raw, "backlog")):
            impact = require_number(item, "impact", required=True, minimum=0, maximum=10)
            effort = require_number(item, "effort", required=True)
            if effort is None or effort <= 0:
                raise ValueError("backlog effort must be > 0")
            urgency = require_number(item, "urgency", minimum=0, maximum=10) or 0.0
            risk = require_number(item, "risk", minimum=0, maximum=10) or 0.0
            items.append({"id": _item_id(item, f"item-{i}"), "impact": impact,
                          "effort": effort, "urgency": urgency, "risk": risk,
                          "priority": backlog_priority(impact, effort, urgency, risk)})
        items.sort(key=lambda x: (-x["priority"], x["id"]))
        metrics = {
            "tests_passed": require_count(raw, "tests_passed"),
            "tests_failed": require_count(raw, "tests_failed"),
            "backlog_size": float(len(items)),
        }
        return metrics, {"backlog": items}

    def _propose(self, obs):
        out: list[ActionProposal] = []
        failed = obs.metric("tests_failed")  # None=欠測。0と混同しない
        if failed is not None and failed > 0:
            out.append(self.make_proposal(
                "fix_failing_tests", "tests are failing; fix before new work",
                95.0, {"tests_failed": failed}, ("test_report",)))
        backlog = obs.fields.get("backlog") or []
        if backlog:
            top = backlog[0]
            out.append(self.make_proposal(
                "start_backlog_item", "highest priority backlog item by impact/effort/risk",
                max(30.0, top["priority"]), {"item_id": top["id"],
                                             "priority": top["priority"]},
                ("implementation_record", "test_report")))
        passed = obs.metric("tests_passed")
        if failed is None and (passed is not None or backlog):
            out.append(self.make_proposal(
                "check_test_results",
                "test failure count is unknown; confirm test results "
                "before proposing merge",
                60.0, {"tests_passed": passed}, ("test_report",)))
        elif failed == 0 and passed is not None and passed > 0 and backlog:
            out.append(self.make_proposal(
                "merge", "tests pass; merging needs the user gate",
                45.0, {"tests_passed": passed}, ("test_report", "review_record")))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action in ("merge", "publish"):
            failed = obs.metric("tests_failed")
            if failed is None:
                v.append("merge/publish proposed with unknown test results")
            elif failed > 0:
                v.append("merge/publish proposed while tests are failing")
        return v


# ---------------------------------------------------------------- 趣味

class HobbyAdapter(DomainAdapter):
    """実質総額比較と閾値監視を提案する。購入は常にユーザーゲート。

    config: budget, notify_threshold
    入力: offers=[{id, base_price, fees=[...] または fees_total, usable}]
    usable は真偽値のみ。欠測 (キーなし/None) は「在庫・購入可否が未確認」で、
    購入候補・通知の対象にせず、確認待ち (confirm_availability) にする。
    """
    domain_id = "hobby"

    def _normalize(self, raw):
        offers = []
        for i, offer in enumerate(_items(raw, "offers")):
            base = require_number(offer, "base_price", required=True, minimum=0)
            fees = offer.get("fees", [])
            if fees is None:
                fees = []
            if not isinstance(fees, (list, tuple)):
                raise ValueError("fees must be a list of numbers")
            fees_total = require_number(offer, "fees_total", minimum=0)
            fee_list = list(fees) + ([fees_total] if fees_total is not None else [])
            offers.append({"id": _item_id(offer, f"offer-{i}"),
                           "base_price": base,
                           "total_cost": total_cost(base, fee_list),
                           # 欠測は肯定扱いしない (None=未確認)
                           "usable": require_bool(
                               offer, "usable", default=None)})
        usable = [o for o in offers if o["usable"] is True]
        usable.sort(key=lambda o: (o["total_cost"], o["id"]))
        unconfirmed = sorted(o["id"] for o in offers if o["usable"] is None)
        metrics = {"offer_count": float(len(offers)),
                   "usable_offer_count": float(len(usable)),
                   "unconfirmed_offer_count": float(len(unconfirmed)),
                   "cheapest_total": usable[0]["total_cost"] if usable else None}
        return metrics, {"offers": offers, "usable_offers": usable,
                         "unconfirmed_offer_ids": unconfirmed}

    def _propose(self, obs):
        out: list[ActionProposal] = []
        usable = obs.fields.get("usable_offers") or []
        unconfirmed = obs.fields.get("unconfirmed_offer_ids") or []
        if unconfirmed:
            out.append(self.make_proposal(
                "confirm_availability",
                "usable is missing for some offers; confirm availability before "
                "any notification or purchase",
                60.0, {"offer_ids": list(unconfirmed)}, ("availability_record",)))
        if not usable:
            if obs.metric("offer_count", 0.0) and not unconfirmed:
                out.append(self.make_proposal(
                    "keep_watching", "offers exist but none are usable; keep watching",
                    25.0, {}, ("watch_record",)))
            return out
        cheapest = usable[0]
        threshold = self.cfg_number("notify_threshold")
        budget = self.cfg_number("budget")
        payload = {"offer_id": cheapest["id"], "total_cost": cheapest["total_cost"],
                   "base_price": cheapest["base_price"]}
        if threshold is not None and cheapest["total_cost"] <= threshold:
            out.append(self.make_proposal(
                "notify_price_drop",
                "cheapest usable total cost is at or below the configured threshold",
                80.0, payload, ("price_record",)))
            if budget is None or cheapest["total_cost"] <= budget:
                out.append(self.make_proposal(
                    "purchase", "buying needs the user gate; never auto-purchase",
                    70.0, payload, ("price_record", "purchase_receipt")))
        elif budget is not None and cheapest["total_cost"] > budget:
            out.append(self.make_proposal(
                "keep_watching", "cheapest usable total cost exceeds the configured budget",
                25.0, payload, ("watch_record",)))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action == "purchase":
            budget = self.cfg_number("budget")
            cost = proposal.payload.get("total_cost")
            if budget is not None and is_number(cost) and cost > budget:
                v.append("purchase proposed above the configured budget")
            usable_ids = {o["id"] for o in obs.fields.get("usable_offers", [])}
            if proposal.payload.get("offer_id") not in usable_ids:
                v.append("purchase proposed for an unusable offer")
        return v


# ---------------------------------------------------------------- キャリア

class CareerAdapter(DomainAdapter):
    """目標差分マッピングと締切逆算から次アクションを提案する。

    config: max_level, factors={key: metric_a}
    入力: current={key: level}, target={key: level}, deadline_ts,
          asset_current, asset_target
    応募・外部連絡はユーザーゲート。
    """
    domain_id = "career"

    def _normalize(self, raw):
        current, target = raw.get("current", {}), raw.get("target", {})
        if not isinstance(current, Mapping) or not isinstance(target, Mapping):
            raise ValueError("current/target must be mappings of key -> level")
        max_level = self.cfg_number("max_level")
        for label, table in (("current", current), ("target", target)):
            for key, v in table.items():
                if not is_number(v) or v < 0 or (max_level is not None and v > max_level):
                    raise ValueError(f"{label} level out of range: {key}")
        factors = self.cfg("factors") or {}
        if not isinstance(factors, Mapping):
            raise ValueError("config factors must be a mapping")
        gaps = goal_gap({str(k): float(v) for k, v in current.items()},
                        {str(k): float(v) for k, v in target.items()},
                        {str(k): float(v) for k, v in factors.items()})
        metrics = {
            "deadline_ts": require_number(raw, "deadline_ts"),
            "asset_current": require_number(raw, "asset_current", minimum=0),
            "asset_target": require_number(raw, "asset_target", minimum=0),
            "open_gap_count": float(sum(1 for g in gaps if g["gap"] > 0)),
            "total_gap": float(sum(g["gap"] for g in gaps)),
        }
        fields: dict[str, Any] = {"gaps": gaps}
        if metrics["asset_target"]:
            fields["asset_ratio"] = (metrics["asset_current"] or 0.0) / metrics["asset_target"]
        return metrics, fields

    def _propose(self, obs):
        out: list[ActionProposal] = []
        gaps = [g for g in obs.fields.get("gaps", []) if g["gap"] > 0]
        deadline = obs.metric("deadline_ts")
        urgency = 40.0
        if deadline is not None and gaps:
            urgency = deadline_plan(obs.ts, deadline,
                                    sum(g["gap"] for g in gaps))["urgency"]
        if gaps:
            top = gaps[0]
            out.append(self.make_proposal(
                "close_top_gap", "largest factored gap between current and target levels",
                max(50.0, urgency),
                {"key": top["key"], "current": top["current"],
                 "target": top["target"], "gap": top["gap"]},
                ("progress_record",)))
        elif obs.fields.get("gaps"):
            out.append(self.make_proposal(
                "apply", "all target levels are met; applying needs the user gate",
                65.0, {}, ("application_record",)))
        ratio = obs.fields.get("asset_ratio")
        if ratio is not None and ratio < 1.0:
            out.append(self.make_proposal(
                "review_asset_plan", "asset progress is below the configured target",
                35.0, {"asset_ratio": ratio}, ("asset_record",)))
        return out

    def _invariants(self, obs, proposal):
        v = []
        if proposal is not None and proposal.action == "apply":
            if any(g["gap"] > 0 for g in obs.fields.get("gaps", [])):
                v.append("application proposed while target gaps remain")
        return v


ADAPTER_CLASSES: dict[str, type[DomainAdapter]] = {
    cls.domain_id: cls
    for cls in (ResearchAdapter, StudyAdapter, RoutineAdapter, ScheduleAdapter,
                DevAdapter, HobbyAdapter, CareerAdapter)
}
DOMAIN_IDS = tuple(ADAPTER_CLASSES)
# 後方互換の別名のみ(旧IDは入力として受けるだけで、登録・出力は正規ID dev に統一)。
PersonalDevAdapter = DevAdapter
DOMAIN_ALIASES = {"personal_dev": "dev"}


def canonical_domain_id(domain_id: str) -> str:
    return DOMAIN_ALIASES.get(domain_id, domain_id)


def get_adapter(domain_id: str, config: Mapping[str, Any] | None = None) -> DomainAdapter:
    try:
        return ADAPTER_CLASSES[canonical_domain_id(domain_id)](config)
    except KeyError:
        raise ValueError(f"unknown domain: {domain_id}") from None


def all_adapters(configs: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, DomainAdapter]:
    configs = {canonical_domain_id(k): v for k, v in (configs or {}).items()}
    return {d: get_adapter(d, configs.get(d)) for d in DOMAIN_IDS}
