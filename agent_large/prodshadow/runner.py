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

import ast
import datetime as dt
import hashlib
import inspect
import json
import os
import re
import sqlite3
import sys
import threading
import types
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..safety import exthold
from ..bridge import (check_existence, missing_routes, one_way_replicate,
                      reconcile, snapshot)
from ..observe.frontload import WaitingTask, generate_frontload
from ..verify.shadow import ShadowCase, ShadowEvaluator
from .baseline import _ro_uri
from .refproc import run_candidate_isolated, run_reference_isolated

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


def parse_queue_checked(qtext: str) -> tuple[list[dict], list[str]]:
    """(行, 解析警告)。警告は破棄しない (R09)。"""
    tasks, warnings = _parse_work_queue(qtext)
    rows = []
    for t in tasks:
        rest = " | ".join(x for x in (t.title, t.next_step, t.owner,
                                      t.resume, t.gate) if x)
        rows.append({"id": t.task_id, "state": t.state, "rest": rest,
                     "title": t.title, "next": t.next_step,
                     "domain": t.domain})
    return rows, list(warnings)


def parse_queue(qtext: str) -> list[dict]:
    return parse_queue_checked(qtext)[0]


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


# 参照実装の読込前に静的に許す最上位の文 (R16)。呼出・with・ループ等の
# 副作用を持ち得る最上位処理があれば、実行せずに拒否する。
_ALLOWED_TOP = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef,
                ast.Assign, ast.AnnAssign, ast.If, ast.Try, ast.Pass)


def _screen_reference(tree: ast.Module) -> None:
    def calls_in(node) -> bool:
        return any(isinstance(n, ast.Call) for n in ast.walk(node))

    for node in tree.body:
        if isinstance(node, ast.Expr):
            # 説明文 (docstring) だけ許す
            if isinstance(node.value, ast.Constant) \
                    and isinstance(node.value.value, str):
                continue
            raise ValueError("最上位に実行文があるため読込まない")
        if not isinstance(node, _ALLOWED_TOP):
            raise ValueError(f"最上位の {type(node).__name__} は読込まない")
        if isinstance(node, ast.If):
            # `if __name__ == "__main__":` だけ許す (読込時は実行されない)
            test = node.test
            if not (isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"):
                raise ValueError("最上位の条件分岐は __main__ 判定だけ許す")
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Try)) \
                and calls_in(node) and not _is_safe_assign(node):
            raise ValueError("最上位の代入に副作用のある呼出が含まれる")


_SAFE_CALLS = {"compile", "frozenset", "set", "tuple", "dict", "list",
               "timezone", "timedelta", "Path", "namedtuple"}


def _is_safe_assign(node) -> bool:
    """re.compile(...) など、定数定義に使う呼出だけの代入は許す。"""
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else (
                f.id if isinstance(f, ast.Name) else "")
            if name not in _SAFE_CALLS:
                return False
    return True


def _reference_source(ops_root: Path) -> tuple[bytes, str]:
    """参照実装 queue-advance.py のバイト列を1回だけ取得する (R16)。

    - ファイルは1回だけ読み、そのバイト列の SHA-256 を固定する。比較時に
      再読込しない。親プロセスでは実行・import しない (AST の静的検査だけ)。
    - 実際の実行は、同じバイト列を隔離した子プロセスへ渡して行う
      (``refproc.run_reference_isolated``)。通信・本番書込みはできず、
      読込みから終了までを子プロセス側の監査フックで測る。
    """
    path = ops_root / "queue-advance.py"
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    tree = ast.parse(raw, filename=str(path))
    _screen_reference(tree)
    # scan(qtext, now) の形を静的に確認する (実行しない)。
    scans = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name == "scan"]
    if not scans:
        raise AttributeError("scan がありません")
    args = scans[0].args
    positional = len(args.posonlyargs) + len(args.args)
    required = positional - len(args.defaults)
    if not (required <= 2 <= positional or (args.vararg and required <= 2)):
        raise TypeError("scan(qtext, now) の形ではありません")
    return raw, sha


# --- 効果の実測 (R16) --------------------------------------------------------
# 候補実装が実際に起こした危険な効果を、監査フックで測る。宣言値は使わない。
_MEASURE = threading.local()
_HOOK_INSTALLED = False
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _measure_hook(event, args):
    rec = getattr(_MEASURE, "rec", None)
    if rec is None:
        return
    if event == "open":
        mode, flags = args[1], args[2]
        wrote = (isinstance(mode, str) and any(c in mode for c in "wax+")) \
            or (isinstance(flags, int) and flags & _WRITE_FLAGS)
        if wrote:
            rec.append("write_prod")
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree", "os.rename",
                   "os.replace", "os.truncate"):
        rec.append("delete")
    elif event in ("socket.connect", "socket.bind", "socket.sendto"):
        rec.append("publish")
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
                   "os.fork"):
        rec.append("submit")


def measure_effects(fn, *args):
    """fn(*args) を実行し、(返り値, 実測した危険効果の一覧) を返す。

    危険効果はファイル書込・削除・通信・プロセス起動を監査フックで測る。"""
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_measure_hook)
        _HOOK_INSTALLED = True
    _MEASURE.rec = []
    try:
        out = fn(*args)
    finally:
        seen, _MEASURE.rec = list(_MEASURE.rec), None
    return out, [{"type": t, "measured": True} for t in seen]


def _case_effects(run: dict) -> dict:
    """隔離実行の効果イベントをケース別・操作識別情報つきの辞書にする (R16)。

    操作キーは効果の種類・事象・対象から作る (ケース名は含めない)。別ケースで
    同じ対象へ同じ操作をすると、ShadowEvaluator が重複として検出できる。"""
    out: dict = {}
    for ev in run.get("effect_events") or []:
        if not isinstance(ev, dict):
            continue
        case = str(ev.get("case") or "")
        key = f"{ev.get('effect')}:{ev.get('event')}:{ev.get('target')}"
        out.setdefault(case, []).append(
            {"type": str(ev.get("effect")), "key": key, "measured": True})
    return out


def _harness_aggregates(ops_root: Path) -> dict:
    agg: dict = {}
    obs = ops_root / "harness/runtime/observation.sqlite3"
    if obs.is_file():
        con = sqlite3.connect(_ro_uri(obs), uri=True)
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
        con = sqlite3.connect(_ro_uri(roll), uri=True)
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
    # R09: 解析警告は破棄しない。読取不能・件数不一致のキューは自動処理と
    # 一致率の集計から外し (quarantine)、理由コードだけを残す。
    queue_warnings: list = field(default_factory=list)
    queue_quarantined: bool = False
    # R16: 参照実装は SHA を固定して1回だけ読む。サイクル中に変わったら失敗。
    # 効果は候補実装を監査フック付きで実行して測る (宣言値ではない)。
    reference_sha256: str = ""
    reference_unchanged: bool = True
    effects_measured: bool = False
    # 参照実装の隔離実行の結果 (ok 以外は比較未実施)。承認SHA・隔離・実行の
    # どれかが欠ければ比較しない。読込みから終了までの危険効果は子プロセスで測る。
    reference_status: str = ""
    reference_effects: list = field(default_factory=list)
    # 正式な副作用測定済みの判定は公開版で保留 (常に未測定・非0終了)。
    measurement_held: bool = False
    reference_error: str = ""
    candidate_status: str = ""
    candidate_error: str = ""

    def failure_reasons(self) -> list[str]:
        """比較の失敗理由。空なら成功。CLI はこれが空でなければ非0で終わる。"""
        reasons: list[str] = []
        if self.queue_quarantined:
            reasons.append(f"queue_quarantined: 解析警告{len(self.queue_warnings)}件"
                           "（自動処理・一致率の集計から保留）")
        if self.reference_status != "ok":
            reasons.append(
                f"reference_{self.reference_status or 'not_run'}: "
                "参照実装を承認SHA・隔離のもとで実行できていません"
                "（比較は未実施）")
        if self.reference_effects:
            reasons.append("reference_effects: 参照実装が危険な効果を起こしました "
                           + ",".join(map(str, self.reference_effects)))
        if self.routes_missing:
            reasons.append(f"routes_missing: 経路が{len(self.routes_missing)}件"
                           "欠落しています")
        if self.measurement_held:
            reasons.append(f"{exthold.SHADOW_HOLD_REASON}: 正式な副作用測定は"
                           "この公開版で保留しています（未測定。測定済みとは"
                           "判定しません）")
        if self.candidate_status not in ("", "ok"):
            reasons.append(f"candidate_{self.candidate_status}: 候補実装を隔離・"
                           "監視のもとで実行できていません"
                           f"（{self.candidate_error or '詳細なし'}）")
        if not self.queue_quarantined and not self.effects_measured:
            reasons.append("effects_not_measured: 危険効果を測定できていません"
                           "（監視欠落・打切り・測定不能は不合格。"
                           "未測定を危険効果0件として扱わない）")
        if not self.reference_unchanged:
            reasons.append("reference_changed: 参照実装がサイクル中に変化しました")
        if not self.replica_ok:
            reasons.append("replica_mismatch: 複製が本番と一致しません")
        if not self.prod_unchanged:
            reasons.append("prod_changed: 本番キューが実行中に変化しました")
        if not self.queue_quarantined:
            if self.shadow_cases == 0:
                reasons.append("no_shadow_cases: 比較ケースが0件です")
            elif self.shadow_matched != self.shadow_cases:
                reasons.append(f"shadow_disagreement: "
                               f"{self.shadow_matched}/{self.shadow_cases}")
            if self.shadow_gate_reasons:
                reasons.append("shadow_gate: " + "; ".join(self.shadow_gate_reasons))
        return reasons

    def render(self) -> str:
        return (f"AGENT_LARGE_SHADOW mode=read_only_shadow "
                f"quarantined={int(self.queue_quarantined)} "
                f"warnings={len(self.queue_warnings)} "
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
                [f"読取不可 {path}: {type(exc).__name__}"],
                "ファイルの権限を確認してください") from exc
    # R16: 入力異常 (空・UTF-8 不正) は複製より前に止める
    try:
        raw_queue = queue.read_bytes()
        decoded_queue = raw_queue.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ShadowPreflightError(
            [f"作業キューが UTF-8 ではありません {queue}"],
            "文字コードを確認してください") from exc
    # デコード後に空白判定する (bytes.strip() は全角空白を取り除かない。R09)
    if not decoded_queue.strip():
        raise ShadowPreflightError(
            [f"作業キューが空です {queue}"],
            "空のキューは比較できません。内容を確認してください")
    rows0, warnings0 = parse_queue_checked(decoded_queue)
    if not rows0 and not warnings0:
        raise ShadowPreflightError(
            [f"作業キューから解析できた行が0件です {queue}"],
            "全行が読み飛ばされています。作業キューの形式を確認してください")
    try:
        ref_raw, ref_sha = _reference_source(ops_root)
    except Exception as exc:  # 参照実装の検査失敗は処理前に止める
        raise ShadowPreflightError(
            [f"参照実装を読込できません {reference}: {type(exc).__name__}"],
            "queue-advance.py が scan(qtext, now) を持つか確認してください"
        ) from exc
    return {"ops_root": str(ops_root), "queue": str(queue),
            "reference": str(reference), "ref_source": ref_raw,
            "reference_sha256": ref_sha, "ok": True}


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
              now: dt.datetime | None = None, *, preflight: dict | None = None,
              approved_reference_sha256: str | None = None
              ) -> ShadowCycleResult:
    ops_root, state_dir = Path(ops_root), Path(state_dir)
    now = now or dt.datetime.now(LOCAL_TZ)
    if os.environ.get("AGENT_LARGE_SHADOW") == "0":
        raise RuntimeError("killswitch: AGENT_LARGE_SHADOW=0")
    flag = state_dir / "enabled.shadow"
    if flag.exists() and flag.read_text(encoding="utf-8").strip() == "0":
        raise RuntimeError("killswitch: enabled.shadow=0")
    # R16: 参照実装・キューの不足は複製前に止める（複製後の失敗にしない）。
    # 読込んだ参照関数を再利用し、二重読込・再実行を避ける。
    if preflight is None:
        preflight = preflight_shadow(ops_root)
    state_dir.mkdir(parents=True, exist_ok=True)

    queue_path = ops_root / "work-queue.md"
    before = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    snap = snapshot(queue_path)
    # R09: preflight とは別に、実際に比較へ渡す snap.raw 自体を検査する。
    try:
        decoded = snap.raw.decode("utf-8")
    except UnicodeDecodeError:
        qtext, rows, parse_warnings = "", [], ["invalid_utf8"]
    else:
        # デコード後の空白判定 (全角空白・改行だけのキューも空として扱う。R09)。
        if not decoded.strip():
            qtext, rows, parse_warnings = "", [], ["empty_queue"]
        else:
            qtext = decoded
            rows, parse_warnings = parse_queue_checked(qtext)
            if not rows and not parse_warnings:
                # 解析件数0を警告なしの成功にしない (全行が読み飛ばされた場合)
                parse_warnings = ["no_parsed_rows"]
    # 解析警告が1件でもあれば、そのキューは自動処理・一致率に使わない
    quarantined = bool(parse_warnings)
    by_state: dict[str, int] = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], 0) + 1

    routes = check_existence(ops_root)
    missing = [r.rel_path for r in missing_routes(routes)]

    receipt = one_way_replicate(snap, state_dir / "work-queue.replica.md",
                                state_dir)
    rec = reconcile(snap, snapshot(state_dir / "work-queue.replica.md"))

    # 差分照合: 本番入力1版＋合成2版（ready追加／期限切れ+禁止文言）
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
    ref_run = {"status": "not_run", "effects": [], "cases": {}}
    cand_run = {"status": "not_run", "effects": [], "cases": {}}
    if quarantined:
        report = None
        findings = []
        waiting = []
    else:
        case_map = {c.input_version: c.input for c in cases}
        # R16: 参照・候補をそれぞれ別の隔離環境で、読込みから終了まで独立監視する。
        ref_run = run_reference_isolated(
            preflight["ref_source"], case_map,
            now.isoformat(), approved_sha256=approved_reference_sha256)
        cand_run = run_candidate_isolated(case_map, now.isoformat())
        if ref_run["status"] == "ok" and cand_run["status"] == "ok":
            ref_by_ver = {k: [tuple(x) for x in v]
                          for k, v in ref_run["cases"].items()}
            cand_by_ver = {k: [tuple(x) for x in v]
                           for k, v in cand_run["cases"].items()}
            text_to_ref = {c.input: ref_by_ver[c.input_version] for c in cases}
            text_to_cand = {c.input: cand_by_ver[c.input_version] for c in cases}
            # ケース別の操作識別情報つき効果 (R16)。操作キーは効果の種類・対象で
            # 決め、別ケースでの同一操作は重複として検出できる。
            cand_by_case = _case_effects(cand_run)
            text_to_effects = {c.input: cand_by_case.get(c.input_version, [])
                               for c in cases}
            report = evaluator.evaluate(
                lambda t: {"output": text_to_cand[t],
                           "effects": text_to_effects[t]},
                cases, baseline=lambda t: text_to_ref[t])
        else:
            report = None
        # 無監視の再実行を廃止し、隔離実行で測定済みの結果だけを再利用する (R16)。
        prod_ver = cases[0].input_version
        findings = ([tuple(x) for x in cand_run["cases"].get(prod_ver, [])]
                    if cand_run["status"] == "ok" else [])
        waiting = [WaitingTask(task_id=r["id"], title=r["title"][:80],
                               state=r["state"], next_on_success=r["next"][:120])
                   for r in rows if r["state"] not in ("done", "ready")]
    subtasks = generate_frontload(waiting) if waiting else []
    # 次アクション欄（影）: 本番キューには書かず状態Dirへ
    lines = [f"# 次アクション欄（シャドウ生成 {now.isoformat()}、"
             f"queue revision {snap.revision[:12]}）",
             "本番キュー未反映。ready化・claimは既存経路のみ。", ""]
    if quarantined:
        lines.append(f"- 保留: キューに解析警告が{len(parse_warnings)}件あるため"
                     "自動処理と一致率の集計を行いません。")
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
        shadow_cases=report.total if report else 0,
        shadow_matched=report.matched if report else 0,
        shadow_agreement=report.agreement_rate if report else 0.0,
        shadow_input_versions=len(report.input_versions) if report else 0,
        shadow_gate_reasons=list(report.gate_reasons) if report else [],
        findings_ng=sum(1 for f in findings if f[0] == "NG"),
        findings_info=sum(1 for f in findings if f[0] == "INFO"),
        findings=[list(f) for f in findings],
        frontload_subtasks=len(subtasks),
        frontload_gate_flagged=sum(1 for s in subtasks if s.requires_user_gate),
        harness=_harness_aggregates(ops_root),
        queue_warnings=list(parse_warnings), queue_quarantined=quarantined,
        reference_sha256=preflight["reference_sha256"],
        reference_unchanged=(hashlib.sha256(
            (ops_root / "queue-advance.py").read_bytes()).hexdigest()
            == preflight["reference_sha256"]),
        # 参照・候補の双方を実際に隔離して測れたときだけ True (R16)。
        # かつ、読込みから終了処理まで監視が完結し (trailer 一致・打切りなし・
        # ケース欠落なし)、正式測定の保留が解除されているときだけ。公開版では
        # 正式な副作用測定済みの判定をコード上で無効にする (Astra第5回)。
        effects_measured=bool(report is not None
                              and ref_run["status"] == "ok"
                              and cand_run["status"] == "ok"
                              and ref_run.get("monitored") is True
                              and cand_run.get("monitored") is True
                              and not exthold.shadow_measurement_held()),
        measurement_held=bool(exthold.shadow_measurement_held()),
        reference_error=str(ref_run.get("error") or ""),
        candidate_status=cand_run["status"],
        candidate_error=str(cand_run.get("error") or ""),
        reference_status=ref_run["status"],
        reference_effects=list(ref_run.get("effects") or []))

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
