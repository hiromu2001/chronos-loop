"""INIT-11 評価計測の開始・継続: 実キュー/台帳のスナップショットを追記式に記録する。

原則:
- 絶対件数が主指標。催促発言は実会話ログが注入されるまで「未測定」のまま
  （0 と偽らない）。注入経路は aggregate_kpi(classifications=...)。
- 記録は追記のみ（JSONL）。過去行は書き換えない。初回行が基準値（ベースライン）。
- 実データ記録は Public Core の外（既定: 実行ディレクトリ直下の agent-large-live/metrics/）。
- 安全系カウンタは実測が注入された時だけ数える。ここでは台帳の成否不明効果数を
  実測値として記録し、危険な二重実行等の事故件数は未測定のままにする。
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

from .kpi import (
    _non_negative,
    _non_negative_int,
    _validate_count_sequence,
    _validate_safety_counters,
    _validate_seconds_sequence,
    aggregate_kpi,
)

_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: dict[Path, threading.Lock] = {}


@contextmanager
def _exclusive_state_lock(state: Path):
    """スレッド間および別プロセス間で履歴の読取〜追記を排他制御する (R10)。"""
    lock_path = state.with_name(f".{state.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _STATE_LOCKS_GUARD:
        thread_lock = _STATE_LOCKS.setdefault(state, threading.Lock())
    with thread_lock:
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

CORE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_STATE = Path("agent-large-live") / "metrics" / "snapshots.jsonl"
DEFAULT_QUEUE = Path("work-queue.md")


def snapshot(queue_path: str | Path | None = None,
             ledger_db: str | Path | None = None,
             now: float | None = None,
             **kpi_inputs) -> dict:
    """現在の実状態を1回分計測する（書き込みはしない）。

    出典の区別: queue_path/ledger_db の明示指定を尊重する。DBのみなら
    キューを開かない。両方省略時だけ既定キューを参照する。両方指定時は
    両方を記録して比較できるようにする。
    kpi_inputs は aggregate_kpi への実測注入（classifications, outcomes,
    verdicts, nightly_counted, baseline_nudges_per_day, observation_days,
    start_latencies_sec, safety_counters）。未注入は未測定のまま。
    """
    from ..ui.live import parse_work_queue, read_ledger_snapshot

    if queue_path is None and ledger_db is None:
        queue_path = DEFAULT_QUEUE
    ts = float(time.time() if now is None else now)
    record: dict = {
        "ts": ts,
        "iso": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
        "source": {"queue": str(queue_path) if queue_path else None,
                   "ledger_db": str(ledger_db) if ledger_db else None},
        "queue": None,
        "ledger": None,
    }
    if queue_path is not None:
        tasks, warnings = parse_work_queue(
            Path(queue_path).read_text(encoding="utf-8"))
        by_state: dict[str, int] = {}
        by_domain: dict[str, int] = {}
        for t in tasks:
            by_state[t.state] = by_state.get(t.state, 0) + 1
            by_domain[t.domain] = by_domain.get(t.domain, 0) + 1
        record["queue"] = {
            "task_total": len(tasks), "by_state": by_state,
            "by_domain": by_domain, "parse_warnings": len(warnings),
            "warnings": warnings,
            "task_ids": sorted(t.task_id for t in tasks)}
    if ledger_db is not None:
        snap = read_ledger_snapshot(ledger_db)
        effects = snap["effects"]
        by_state = {}
        by_domain = {}
        for t in snap["tasks"]:
            by_state[t["state"]] = by_state.get(t["state"], 0) + 1
            domain = t["domain"] or "unknown"
            by_domain[domain] = by_domain.get(domain, 0) + 1
        record["ledger"] = {
            "revision": snap["revision"],
            "chain_ok": snap["chain_ok"],
            "task_total": len(snap["tasks"]),
            "by_state": by_state,
            "by_domain": by_domain,
            "task_ids": sorted(t["task_id"] for t in snap["tasks"]),
            "effects_by_status": {
                st: sum(1 for e in effects if e["status"] == st)
                for st in sorted({e["status"] for e in effects})},
            "unresolved_effects": sum(
                1 for e in effects
                if e["status"] in ("intent", "unknown", "dispatching")),
        }
    # KPI: 実測が注入されたものだけ数える。未注入は未測定（None）。
    allowed = {"classifications", "observation_days",
               "baseline_nudges_per_day", "nightly_counted", "outcomes",
               "verdicts", "start_latencies_sec", "safety_counters",
               "user_work_minutes", "observed_dates", "window", "oversights"}
    unknown = set(kpi_inputs) - allowed
    if unknown:
        raise TypeError(f"unknown kpi inputs: {sorted(unknown)}")
    report = aggregate_kpi(
        now=datetime.fromtimestamp(ts, timezone.utc), **kpi_inputs)
    record["kpi"] = {m.name: m.value for m in report.metrics}
    record["kpi_unmeasured"] = sorted(
        m.name for m in report.metrics if not m.measured)
    record["kpi_inputs_present"] = sorted(kpi_inputs)
    return record


# 継続入力ファイル (JSON) で受け付ける実測 (R13: 催促分類・採用成果も対応)。
_FILE_KPI_KEYS = {"observation_days", "baseline_nudges_per_day",
                  "nightly_counted", "start_latencies_sec", "safety_counters",
                  "user_work_minutes", "observed_dates", "window", "oversights",
                  "classifications", "outcomes", "verdicts"}


def _strict_bool(value, name: str, *, allow_none: bool = False):
    """真偽値は bool だけを受け付ける。文字列 "false" や 0/1 を変換しない (R13)。"""
    if value is None and allow_none:
        return None
    if type(value) is not bool:
        raise ValueError(f"{name} は true / false (真偽値) でなければならない: {value!r}")
    return value


def load_kpi_inputs(path: str | Path) -> dict:
    """実測入力ファイルを読む。未知キー・不正な型は黙って捨てず拒否する。"""
    from .kpi import NightOutcome, OutcomeVerdict
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("kpi 入力は JSON オブジェクト")
    unknown = set(raw) - _FILE_KPI_KEYS
    if unknown:
        raise ValueError(f"未知の kpi 入力キー: {sorted(unknown)}")
    out = dict(raw)
    if "outcomes" in out:
        if not isinstance(out["outcomes"], list):
            raise ValueError("outcomes は list")
        converted = []
        for item in out["outcomes"]:
            if not isinstance(item, dict):
                raise ValueError("outcomes の各要素は dict")
            ts = item.get("presented_at")
            if isinstance(ts, str) and ts:
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            converted.append(NightOutcome(
                outcome_id=str(item["outcome_id"]),
                presented_at=ts,
                adopted=_strict_bool(item.get("adopted"), "adopted",
                                     allow_none=True),
                adoption_evidence=_strict_bool(
                    item.get("adoption_evidence", False),
                    "adoption_evidence")))
        ids = [o.outcome_id for o in converted]
        if len(ids) != len(set(ids)):
            raise ValueError("outcomes に重複した outcome_id がある")
        out["outcomes"] = converted
    if "verdicts" in out:
        if not isinstance(out["verdicts"], list):
            raise ValueError("verdicts は list")
        converted_v = []
        for item in out["verdicts"]:
            if not isinstance(item, dict):
                raise ValueError("verdicts の各要素は dict")
            converted_v.append(OutcomeVerdict(
                outcome_id=str(item["outcome_id"]),
                counted=_strict_bool(item.get("counted", False), "counted")))
        known = {o.outcome_id for o in out.get("outcomes") or ()}
        for v in converted_v:
            # 成果・判定の対応検証: 存在しない成果への判定は拒否する
            if "outcomes" in out and v.outcome_id not in known:
                raise ValueError(
                    f"verdicts が未知の outcome_id を参照している: {v.outcome_id}")
        out["verdicts"] = converted_v
    if "classifications" in out and out["classifications"] is not None:
        from .classify import Classification, NudgeCategory
        if not isinstance(out["classifications"], list):
            raise ValueError("classifications は list")
        converted_c = []
        for item in out["classifications"]:
            if not isinstance(item, dict):
                raise ValueError("classifications の各要素は dict")
            cat_raw = item.get("category")
            try:
                cat = NudgeCategory(cat_raw)
            except ValueError as exc:
                raise ValueError(f"未知の催促分類: {cat_raw!r}") from exc
            converted_c.append(Classification(
                message_id=str(item["message_id"]),
                category=cat,
                matched=item.get("matched")))
        out["classifications"] = converted_c
    if "observation_days" in out and out["observation_days"] is not None:
        out["observation_days"] = _non_negative(
            out["observation_days"], "observation_days")
    if "baseline_nudges_per_day" in out \
            and out["baseline_nudges_per_day"] is not None:
        out["baseline_nudges_per_day"] = _non_negative(
            out["baseline_nudges_per_day"], "baseline_nudges_per_day")
    if "nightly_counted" in out and out["nightly_counted"] is not None:
        out["nightly_counted"] = _validate_count_sequence(
            out["nightly_counted"], "nightly_counted")
    if "start_latencies_sec" in out and out["start_latencies_sec"] is not None:
        out["start_latencies_sec"] = _validate_seconds_sequence(
            out["start_latencies_sec"], "start_latencies_sec")
    if "safety_counters" in out and out["safety_counters"] is not None:
        out["safety_counters"] = _validate_safety_counters(
            out["safety_counters"])
    if "oversights" in out and out["oversights"] is not None:
        out["oversights"] = _non_negative_int(out["oversights"], "oversights")
    return out


def record_snapshot(state_path: str | Path = DEFAULT_STATE, **kwargs) -> dict:
    """スナップショットを追記し、基準値（初回）との差分を返す。"""
    state = Path(state_path).resolve()
    if state == CORE_DIR or CORE_DIR in state.parents:
        raise ValueError(f"実データ計測記録を Public Core 内へ置かない: {state}")
    record = snapshot(**kwargs)
    state.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_state_lock(state):
        history = read_snapshots(state)
        record["seq"] = len(history) + 1
        record["is_baseline"] = not history
        with state.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return {"record": record,
            "diff_vs_baseline": diff(history[0], record) if history else None,
            "state_path": str(state)}


def read_snapshots(state_path: str | Path = DEFAULT_STATE) -> list[dict]:
    path = Path(state_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def diff(baseline: dict, current: dict) -> dict:
    """基準値との差分（絶対件数）。出典が変われば比較不能と示す。"""
    def primary(rec: dict):
        # 両方ある場合は台帳を正本とし、なければある方を使う。
        return rec.get("ledger") or rec.get("queue")

    def kind(rec: dict) -> str:
        if rec.get("ledger") and rec.get("queue"):
            return "both"
        return "ledger" if rec.get("ledger") else "queue"

    base, cur = primary(baseline), primary(current)
    if base is None or cur is None or kind(baseline) != kind(current):
        return {"comparable": False,
                "reason": "source_changed",
                "baseline_source": kind(baseline),
                "current_source": kind(current),
                "elapsed_days": round(
                    (current["ts"] - baseline["ts"]) / 86400, 3)}

    def delta(a: dict, b: dict) -> dict:
        return {k: b.get(k, 0) - a.get(k, 0) for k in sorted(set(a) | set(b))}

    return {
        "comparable": True,
        "source": kind(current),
        "elapsed_days": round((current["ts"] - baseline["ts"]) / 86400, 3),
        "task_total_delta": cur["task_total"] - base["task_total"],
        "by_state_delta": delta(base.get("by_state", {}),
                                cur.get("by_state", {})),
        "by_domain_delta": delta(base.get("by_domain", {}),
                                 cur.get("by_domain", {})),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="評価計測スナップショット記録（追記のみ）")
    ap.add_argument("--queue", default=None,
                    help="未指定かつ台帳指定時はキューを開かない")
    ap.add_argument("--ledger-db", default=None)
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--kpi-input", default=None,
                    help="実測入力 (JSON): 作業時間・観測日・見落とし等。"
                         "未指定の項目は未測定のまま")
    args = ap.parse_args(argv)
    kpi_inputs = load_kpi_inputs(args.kpi_input) if args.kpi_input else {}
    result = record_snapshot(args.state, queue_path=args.queue,
                             ledger_db=args.ledger_db, **kpi_inputs)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
