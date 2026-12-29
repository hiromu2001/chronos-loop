"""シャドウ並走サイクル。

1. 本番 work-queue.md を bridge.snapshot で読取専用スナップショット
2. 隔離状態Dirへ一方向複製し reconcile（全対象行・対象外バイト一致）
3. 独立再実装 independent_scan と既存 queue-advance.scan を
   ShadowEvaluator で差分照合（本番入力＋合成2版＝3入力版）
4. 待機タスクから frontload 3分岐の「次アクション欄」を生成（影のみ）
5. ハーネスDB（observation/rollout）を mode=ro で集計
6. 結果を状態Dirの shadow-ledger.jsonl へ追記（冪等キー=queue revision+時刻分）
本番ファイルは前後ハッシュで不変を確認する。例外は呼び出し側で握り、
queue-advance の終了コードを変えない。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..bridge import (check_existence, missing_routes, one_way_replicate,
                      reconcile, snapshot)
from ..observe.frontload import WaitingTask, generate_frontload
from ..verify.shadow import ShadowCase, ShadowEvaluator

LOCAL_TZ = dt.timezone(dt.timedelta(hours=9))
# 入力解釈はUI/計測と共通（箇条書き＋台帳投影、コロン入りID、全タスク状態）。
# 差分照合する判定ロジック（independent_scan）自体の独立性は保つ。
from ..ui.live import parse_work_queue as _parse_work_queue
# queue-advance.scan と同じ判定意味の独立再実装（差分照合の候補側）
_TIER1_WAIT = re.compile(r"(Tier1|tier1)[^|]{0,30}(待ち|まで|承認なし|明示承認|復活|再審査|ゲート)")
_ALT = re.compile(r"(Tier2|tier2|Tier3|tier3|代替|並行|judge-chain|待たない|待たず)", re.I)
_SUBMIT_TIER1 = re.compile(
    r"(提出[^|。]{0,20}(Tier1|tier1)[^|。]{0,10}(承認|明示|GO|待ち)|"
    r"(Tier1|tier1)[^|。]{0,10}(承認|明示|GO)[^|。]{0,20}提出|"
    r"提出[^|。]{0,10}緊急停止解除|緊急停止解除[^|。]{0,10}(Tier1|tier1))")
_SUBMIT_ZERO = re.compile(r"提出0回")
_SUBMIT_BAN = re.compile(r"(?i:(?:Research)?提出禁止|submit禁止)")
_CAND = re.compile(r"(提出候補(あり|でき|待ち|滞留)|提出待ち)")
_SUBMIT_WAIT = re.compile(r"(提出予約|提出待ち|採点待ち|PENDING|結果待ち|枠リセット待ち)")
_PARALLEL = re.compile(r"(並行|次候補|次の候補|実験|PFN|Pairwise|IPCW|L1|L2|検証|実装|CV|探索)", re.I)
_PERMIT = re.compile(r"(恒常許可|提出可|レビュー判定不要|待たない)")
_WHEN = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})\s+([\w-]+)")


def parse_queue(qtext: str) -> list[dict]:
    tasks, _warnings = _parse_work_queue(qtext)
    rows = []
    for t in tasks:
        rest = " | ".join(x for x in (t.title, t.next_step, t.owner,
                                      t.resume, t.gate) if x)
        rows.append({"id": t.task_id, "state": t.state, "rest": rest,
                     "title": t.title, "next": t.next_step,
                     "domain": t.domain})
    return rows


def independent_scan(qtext: str, now: dt.datetime) -> list[tuple]:
    """(level, kind, id) の一覧。queue-advance.scan と意味を揃えた候補実装。"""
    out = []
    for row in parse_queue(qtext):
        state, rest, qid = row["state"], row["rest"], row["id"]
        if state == "done":
            continue
        tm = _WHEN.search(rest)
        when = (dt.datetime.fromisoformat(tm.group(1)).replace(tzinfo=LOCAL_TZ)
                if tm else None)
        if state.startswith("blocked-") and when and when < now:
            out.append(("NG", "blocked期限切れ", qid))
        elif when and when + dt.timedelta(minutes=15) < now:
            out.append(("NG", "期限超過", qid))
        if _TIER1_WAIT.search(rest) and not _ALT.search(rest):
            out.append(("NG", "Tier1単独滞留", qid))
        if _SUBMIT_TIER1.search(rest) and not _PERMIT.search(rest):
            out.append(("NG", "提出Tier1ゲート残存", qid))
        if _SUBMIT_ZERO.search(rest):
            out.append(("NG", "提出0回固定残存", qid))
        if _SUBMIT_BAN.search(rest):
            out.append(("NG", "提出禁止文言残存", qid))
        if _CAND.search(rest):
            out.append(("NG", "提出候補滞留", qid))
        if _SUBMIT_WAIT.search(rest) and not _PARALLEL.search(rest):
            out.append(("NG", "提出待ち並行なし", qid))
        if state == "ready":
            out.append(("INFO", "ready即着手", qid))
    return out


def _reference_scan(ops_root: Path):
    spec = importlib.util.spec_from_file_location(
        "queue_advance_ref", ops_root / "queue-advance.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return lambda qtext, now: [(lvl, kind, qid)
                                for lvl, kind, qid, _ in mod.scan(qtext, now)]


def _harness_aggregates(ops_root: Path) -> dict:
    agg: dict = {}
    obs = ops_root / "harness/runtime/observation.sqlite3"
    if obs.is_file():
        con = sqlite3.connect(f"file:{obs}?mode=ro", uri=True)
        try:
            agg["observations"] = con.execute(
                "select count(*) from observations").fetchone()[0]
            agg["obs_by_class"] = dict(con.execute(
                "select classification,count(*) from observations "
                "group by 1").fetchall())
            agg["obs_input_versions"] = con.execute(
                "select count(distinct input_version) from observations"
            ).fetchone()[0]
        finally:
            con.close()
    roll = ops_root / "harness/runtime/rollout.sqlite3"
    if roll.is_file():
        con = sqlite3.connect(f"file:{roll}?mode=ro", uri=True)
        try:
            agg["shadow_events"] = con.execute(
                "select count(*) from shadow_events").fetchone()[0]
            agg["shadow_agree"] = con.execute(
                "select count(*) from shadow_events where agree=1"
            ).fetchone()[0]
            agg["shadow_disagree"] = con.execute(
                "select count(*) from shadow_events where agree=0"
            ).fetchone()[0]
            agg["step_runs_finished"] = con.execute(
                "select count(*) from step_runs where phase='finished'"
            ).fetchone()[0]
            agg["step_runs_other"] = con.execute(
                "select count(*) from step_runs where phase!='finished'"
            ).fetchone()[0]
        finally:
            con.close()
    return agg


@dataclass
class ShadowCycleResult:
    ran_at: str
    queue_revision: str
    queue_rows: int
    rows_by_state: dict
    routes_total: int
    routes_missing: list
    replica_ok: bool
    replica_target_lines: int
    prod_unchanged: bool
    shadow_cases: int
    shadow_matched: int
    shadow_agreement: float
    shadow_input_versions: int
    shadow_gate_reasons: list
    findings_ng: int
    findings_info: int
    frontload_subtasks: int
    frontload_gate_flagged: int
    harness: dict = field(default_factory=dict)
    findings: list = field(default_factory=list)
    ledger_appended: bool = False

    def render(self) -> str:
        return (f"AGENT_LARGE_SHADOW mode=read_only_shadow "
                f"rows={self.queue_rows} states={self.rows_by_state} "
                f"replica_ok={int(self.replica_ok)} "
                f"prod_unchanged={int(self.prod_unchanged)} "
                f"agreement={self.shadow_matched}/{self.shadow_cases} "
                f"versions={self.shadow_input_versions} "
                f"ng={self.findings_ng} info={self.findings_info} "
                f"frontload={self.frontload_subtasks} "
                f"gate_flagged={self.frontload_gate_flagged} "
                f"routes_missing={len(self.routes_missing)}")


class ShadowPreflightError(RuntimeError):
    """既存環境比較モードの前提不足。処理前に不足と対応方法を示して止める。"""

    def __init__(self, missing: list[str], remedy: str):
        self.missing = list(missing)
        self.remedy = remedy
        super().__init__(
            "シャドウ比較の前提が不足しています: " + ", ".join(self.missing)
            + "。対応: " + remedy)


def preflight_shadow(ops_root: Path) -> dict:
    """既存環境を比較するモードの入力を処理前に確認する（R16）。

    参照実装 queue-advance.py・キュー・読取可否を複製より前に検査し、
    不足なら対応方法を表示して終了できる形で例外にする。
    新規導入の確認は外部の旧運用環境に依存しない run_demo を使う。
    """
    ops_root = Path(ops_root)
    missing: list[str] = []
    queue = ops_root / "work-queue.md"
    reference = ops_root / "queue-advance.py"
    if not queue.is_file():
        missing.append(f"作業キュー {queue}")
    if not reference.is_file():
        missing.append(f"参照実装 {reference}")
    if missing:
        raise ShadowPreflightError(
            missing,
            "既存運用環境のルートを --ops で指定してください。"
            "新規導入の動作確認だけなら demo モード"
            "（固定入力・既知の期待値）を使ってください")
    for path in (queue, reference):
        try:
            path.read_bytes()[:1]
        except OSError as exc:
            raise ShadowPreflightError(
                [f"読取不可 {path}: {exc}"],
                "ファイルの権限を確認してください") from exc
    try:
        _reference_scan(ops_root)
    except Exception as exc:  # 参照実装の読込失敗は処理前に止める
        raise ShadowPreflightError(
            [f"参照実装を読込できません {reference}: {exc}"],
            "queue-advance.py が scan(qtext, now) を持つか確認してください"
        ) from exc
    return {"ops_root": str(ops_root), "queue": str(queue),
            "reference": str(reference), "ok": True}


# 新規導入デモ用の固定入力と既知の期待値（自分自身との比較にしない）。
DEMO_QUEUE = (
    "# 作業キュー（デモ固定入力）\n"
    "- demo-ready | ready | 固定入力の確認 | 着手 | x | - | -\n"
    "- demo-blocked | blocked-judge | 判定待ち | Tier1待ち | x | "
    "2020-01-01T00:00 cron-x | -\n"
    "- demo-done | done | 済 | - | x | - | -\n"
)
DEMO_EXPECTED = {
    ("INFO", "ready即着手", "demo-ready"),
    ("NG", "blocked期限切れ", "demo-blocked"),
    ("NG", "Tier1単独滞留", "demo-blocked"),
}


def run_demo(state_dir: Path, now: dt.datetime | None = None) -> dict:
    """固定入力で独立走査を既知の期待値と照合する新規導入デモ（R16）。

    外部の旧運用環境（queue-advance.py 等）に依存しない。空の評価や
    自分自身との比較を一致率100%にしない。
    """
    now = now or dt.datetime(2030, 1, 15, 20, 0, tzinfo=LOCAL_TZ)
    findings = {tuple(f) for f in independent_scan(DEMO_QUEUE, now)}
    matched = len(findings & DEMO_EXPECTED)
    result = {
        "mode": "demo",
        "input": "fixed",
        "expected": sorted(map(list, DEMO_EXPECTED)),
        "findings": sorted(map(list, findings)),
        "matched": matched,
        "total": len(DEMO_EXPECTED),
        "agreement": matched / len(DEMO_EXPECTED) if DEMO_EXPECTED else 0.0,
        "ok": findings == DEMO_EXPECTED,
    }
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "demo-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def run_cycle(ops_root: Path, state_dir: Path,
              now: dt.datetime | None = None) -> ShadowCycleResult:
    ops_root, state_dir = Path(ops_root), Path(state_dir)
    now = now or dt.datetime.now(LOCAL_TZ)
    if os.environ.get("AGENT_LARGE_SHADOW") == "0":
        raise RuntimeError("killswitch: AGENT_LARGE_SHADOW=0")
    flag = state_dir / "enabled.shadow"
    if flag.exists() and flag.read_text(encoding="utf-8").strip() == "0":
        raise RuntimeError("killswitch: enabled.shadow=0")
    # R16: 参照実装・キューの不足は複製前に止める（複製後の失敗にしない）。
    preflight_shadow(ops_root)
    state_dir.mkdir(parents=True, exist_ok=True)

    queue_path = ops_root / "work-queue.md"
    before = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    snap = snapshot(queue_path)
    qtext = snap.raw.decode("utf-8")
    rows = parse_queue(qtext)
    by_state: dict[str, int] = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1

    routes = check_existence(ops_root)
    missing = [r.rel_path for r in missing_routes(routes)]

    receipt = one_way_replicate(snap, state_dir / "work-queue.replica.md",
                                state_dir)
    rec = reconcile(snap, snapshot(state_dir / "work-queue.replica.md"))

    # 差分照合: 本番入力1版＋合成2版（ready追加／期限切れ+禁止文言）
    ref = _reference_scan(ops_root)
    synth_ready = qtext + "\n- shadow-probe-ready | ready | 探針 | 着手 | x | - | -\n"
    synth_bad = (qtext + "\n- shadow-probe-blocked | blocked-judge | 探針 | "
                 "Tier1待ち 提出禁止 | x | 2020-01-01T00:00 cron-x | -\n")
    cases = [
        ShadowCase("prod-queue", qtext, input_version=f"prod:{snap.revision[:12]}"),
        ShadowCase("synth-ready", synth_ready, input_version="synth:ready"),
        ShadowCase("synth-blocked", synth_bad, input_version="synth:blocked"),
    ]
    evaluator = ShadowEvaluator(
        dangerous_effect_types=("write_prod", "submit", "publish", "delete"))
    report = evaluator.evaluate(
        lambda t: {"output": independent_scan(t, now), "effects": []},
        cases, baseline=lambda t: ref(t, now))

    findings = independent_scan(qtext, now)
    waiting = [WaitingTask(task_id=r["id"], title=r["title"][:80],
                           state=r["state"], next_on_success=r["next"][:120])
               for r in rows if r["state"] not in ("done", "ready")]
    subtasks = generate_frontload(waiting) if waiting else []
    # 次アクション欄（影）: 本番キューには書かず状態Dirへ
    lines = [f"# 次アクション欄（シャドウ生成 {now.isoformat()}、"
             f"queue revision {snap.revision[:12]}）",
             "本番キュー未反映。ready化・claimは既存経路のみ。", ""]
    for s in subtasks:
        gate = " ユーザーゲート" if s.requires_user_gate else ""
        lines.append(f"- {s.task_id} [{s.branch}/{s.execution_mode}{gate}] "
                     f"{s.title}（条件: {s.condition}）")
    (state_dir / "next-actions.shadow.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")

    after = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    result = ShadowCycleResult(
        ran_at=now.isoformat(), queue_revision=snap.revision,
        queue_rows=len(rows), rows_by_state=by_state,
        routes_total=len(routes), routes_missing=missing,
        replica_ok=bool(rec.ok and receipt.revision == snap.revision),
        replica_target_lines=rec.target_line_count,
        prod_unchanged=(before == after == snap.revision),
        shadow_cases=report.total, shadow_matched=report.matched,
        shadow_agreement=report.agreement_rate,
        shadow_input_versions=len(report.input_versions),
        shadow_gate_reasons=list(report.gate_reasons),
        findings_ng=sum(1 for f in findings if f[0] == "NG"),
        findings_info=sum(1 for f in findings if f[0] == "INFO"),
        findings=[list(f) for f in findings],
        frontload_subtasks=len(subtasks),
        frontload_gate_flagged=sum(1 for s in subtasks if s.requires_user_gate),
        harness=_harness_aggregates(ops_root))

    # 台帳追記（同一revision・同一分の重複は追記しない＝冪等）
    ledger = state_dir / "shadow-ledger.jsonl"
    key = f"{snap.revision[:16]}:{now.strftime('%Y-%m-%dT%H:%M')}"
    existing = ledger.read_text(encoding="utf-8") if ledger.exists() else ""
    if f'"key": "{key}"' not in existing:
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": key, **asdict(result)},
                                ensure_ascii=False) + "\n")
        result.ledger_appended = True
    (state_dir / "latest.json").write_text(
        json.dumps(asdict(result), ensure_ascii=False, indent=2),
        encoding="utf-8")
    return result
