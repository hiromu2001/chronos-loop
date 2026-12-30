"""ローカル実験の比較と朝報（レビュー第6節）＋初回導入（R14/R15）。

入力済みの実験結果JSONを1件、観測→計画→実行→検証→記録→報告まで
ローカルで通す。学習ジョブ投入・外部提出・外部AI依頼・通知送信はしない
（external_send=false / production_activation=false を維持）。

終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
2=入力・設定不正（未初期化含む）、3=停止中または照合が必要で進めない。
複数理由併存時の優先順: 3 > 2 > 1 > 0（個別の理由は結果JSONの
``exit_reasons`` にすべて残す）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import signal
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .contracts.input_version import input_version as contract_input_version
from .contracts.input_version import spec_hash as contract_spec_hash
from .domains import DOMAIN_IDS, canonical_domain_id
from .domains.config_loader import (
    DomainConfig, DomainConfigError, default_domain_config_dict,
    load_domain_config,
)
from .kernel import Ledger, LeaseRejected, TwoPhaseRunner
from .kernel.ledger import InvalidTransition, KernelError
from .kernel.runner import NotApplied
from .safety.killswitch import KillSwitch
from .migration import SCHEMA_VERSION, migrate_ledger, schema_version_of
from .ui.dashboard import ApprovalCard, NightResult, TaskItem, build_dashboard
from .ui.render import render_html
from .verify.evidence import EvidenceSpec, EvidenceVerifier

HANDLERS = ("experiment_compare", "user_review")
MAX_ATTEMPTS = 3
EXAMPLE_EXPERIMENT = {
    "experiment_id": "exp-001",
    "dataset_version": "sample-v1",
    "split_id": "fixed-3",
    "metric": "rmse",
    "direction": "minimize",
    "aggregation": "mean_of_fold_scores",
    "folds": [
        {"id": "f1", "baseline": 0.50, "candidate": 0.48},
        {"id": "f2", "baseline": 0.60, "candidate": 0.61},
        {"id": "f3", "baseline": 0.55, "candidate": 0.53},
    ],
}
EXAMPLE_GOALS = {
    "goals": [
        {
            "goal_id": "research-exp-001",
            "domain": "research",
            "title": "実験 exp-001 の比較",
            "steps": [
                {"step_id": "compare", "handler": "experiment_compare",
                 "input_ref": "private/inbox/exp-001.json",
                 "expected_fold_ids": ["f1", "f2", "f3"],
                 "depends_on": []},
                {"step_id": "review", "handler": "user_review",
                 "depends_on": ["compare"],
                 "question": "悪化したfoldのデータ構成を調べるか、"
                             "別の分割で再検証するか"},
            ],
        }
    ]
}


class LocalLoopError(RuntimeError):
    """終了コード付きのローカルループエラー。"""

    def __init__(self, message: str, exit_code: int = 1, code: str = ""):
        super().__init__(message)
        self.exit_code = exit_code
        # 構造化された原因コード（空なら未分類）。例: task_identity_collision
        self.code = code


class InputInvalid(LocalLoopError):
    def __init__(self, message: str):
        super().__init__(message, exit_code=2)


def _paths(root: Path) -> dict[str, Path]:
    return {
        "root": root,
        "config": root / "config" / "domains.local.json",
        "goals": root / "private" / "goals.json",
        "inbox": root / "private" / "inbox",
        "ledger": root / "private" / "ledger.sqlite",
        "artifacts": root / "private" / "artifacts",
        "reports": root / "private" / "reports",
        "disabled": root / "private" / "disabled.json",
        "lock": root / "private" / "run.lock",
        "backups": root / "private" / "backups",
    }


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _write_if_absent(path: Path, data: bytes) -> bool:
    """既存ファイルを上書きせずに作る。作ったら True。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return True


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True,
                       allow_nan=False) + "\n").encode("utf-8")


def _reject_constant(name: str):
    raise ValueError(f"non-finite JSON constant: {name}")


def _no_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def _load_json_file(path: Path, what: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise LocalLoopError(f"{what}がありません: {path}", 2) from None
    except OSError as exc:
        raise LocalLoopError(f"{what}を読めません: {path}: {exc}", 2) from exc
    try:
        return json.loads(text, parse_constant=_reject_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:
        raise LocalLoopError(f"{what}JSONが不正です: {path}: {exc}", 2) from exc


# ------------------------------------------------------------------ 設定・目標

def _load_config(root: Path) -> DomainConfig:
    try:
        return load_domain_config(_paths(root)["config"])
    except DomainConfigError as exc:
        raise LocalLoopError(str(exc), 2) from exc


def _validate_goals(raw: Any) -> list[dict]:
    if not isinstance(raw, Mapping) or set(raw) - {"goals"}:
        raise LocalLoopError("goals.json の最上位は {\"goals\": [...]} であること", 2)
    goals = raw.get("goals")
    if not isinstance(goals, list):
        raise LocalLoopError("goals は配列であること", 2)
    seen_goals: set[str] = set()
    for goal in goals:
        if not isinstance(goal, Mapping):
            raise LocalLoopError("goal は辞書であること", 2)
        unknown = set(goal) - {"goal_id", "domain", "title", "steps"}
        if unknown:
            raise LocalLoopError(f"goal の未知キー: {sorted(unknown)}", 2)
        goal_id = goal.get("goal_id")
        if not isinstance(goal_id, str) or not goal_id or ":" in goal_id:
            raise LocalLoopError("goal_id は ':' を含まない文字列であること", 2)
        if goal_id in seen_goals:
            raise LocalLoopError(f"goal_id が重複しています: {goal_id}", 2)
        seen_goals.add(goal_id)
        domain = canonical_domain_id(str(goal.get("domain", "")))
        if domain not in DOMAIN_IDS:
            raise LocalLoopError(f"goal {goal_id} の分野が未知です: {goal.get('domain')!r}", 2)
        steps = goal.get("steps")
        if not isinstance(steps, list) or not steps:
            raise LocalLoopError(f"goal {goal_id} に steps がありません", 2)
        step_ids: list[str] = []
        comparison_ids: set[str] = set()
        for step in steps:
            if not isinstance(step, Mapping):
                raise LocalLoopError(f"goal {goal_id} の step は辞書であること", 2)
            unknown = set(step) - {"step_id", "handler", "input_ref",
                                   "expected_fold_ids", "depends_on",
                                   "question", "title"}
            if unknown:
                raise LocalLoopError(
                    f"goal {goal_id} の step 未知キー: {sorted(unknown)}", 2)
            step_id = step.get("step_id")
            if not isinstance(step_id, str) or not step_id or ":" in step_id:
                raise LocalLoopError("step_id は ':' を含まない文字列であること", 2)
            if step_id in step_ids:
                raise LocalLoopError(f"step_id が重複しています: {goal_id}:{step_id}", 2)
            handler = step.get("handler")
            if handler not in HANDLERS:
                raise LocalLoopError(
                    f"未登録のハンドラです: {handler!r}"
                    f"（登録済み: {', '.join(HANDLERS)}。"
                    "自由文や任意コマンドは実行しません）", 2)
            deps = step.get("depends_on", [])
            if not isinstance(deps, list) or any(d not in step_ids for d in deps):
                raise LocalLoopError(
                    f"step {goal_id}:{step_id} の depends_on は先行stepだけを"
                    "指すこと", 2)
            if handler == "user_review" and (not deps or any(
                    d not in comparison_ids for d in deps)):
                raise LocalLoopError(
                    f"step {goal_id}:{step_id}: user_review depends_on must name "
                    "one or more preceding experiment_compare steps", 2)
            if handler == "experiment_compare":
                comparison_ids.add(step_id)
                if not isinstance(step.get("input_ref"), str) \
                        or not step["input_ref"]:
                    raise LocalLoopError(
                        f"step {goal_id}:{step_id} には input_ref が必要です", 2)
                folds = step.get("expected_fold_ids")
                if folds is not None and (
                        not isinstance(folds, list) or not folds
                        or len(set(map(str, folds))) != len(folds)):
                    raise LocalLoopError("expected_fold_ids は重複のない配列であること", 2)
            if handler == "user_review" and "question" in step:
                # C4: 省略時だけ既定文言で動く。明示された値は、全工程の
                # 計画・実行より前に「空白だけでない文字列」か検査する。
                question = step["question"]
                if not isinstance(question, str) or not question.strip():
                    raise LocalLoopError(
                        f"step {goal_id}:{step_id} の question は空白だけでない"
                        "文字列であること（既定の質問を使うなら question を"
                        "省略してください）", 2)
            step_ids.append(step_id)
    return goals


def _load_goals(root: Path) -> list[dict]:
    return _validate_goals(_load_json_file(_paths(root)["goals"], "目標ファイル"))


def _load_disabled(root: Path) -> dict:
    """停止情報。壊れていたら自動で再開せず、停止として扱う。"""
    path = _paths(root)["disabled"]
    base = _load_disabled_file(root, path)
    # 共通の停止窓口 (DISABLED / DISABLED.fullauto / DISABLED.domain.*) も
    # 見る。破損・形式不明は全体停止 (P0-08)。
    summary = KillSwitch(path.parent).summary()
    if summary["all"] or summary["domains"]:
        domains = list(DOMAIN_IDS) if summary["all"] else [
            d for d in (canonical_domain_id(x) for x in summary["domains"])
            if d in DOMAIN_IDS]
        merged = sorted(set(base["domains"]) | set(domains))
        reason = "; ".join(r for r in (base["reason"], summary["reason"]) if r)
        return {"all": bool(base["all"] or summary["all"]),
                "domains": merged, "reason": reason or "停止中",
                "corrupt": base["corrupt"] or summary["unreadable"]}
    return base


def _load_disabled_file(root: Path, path: Path) -> dict:
    if not path.exists():
        return {"all": False, "domains": [], "reason": "", "corrupt": False}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping) \
                or not isinstance(raw.get("all", False), bool) \
                or not isinstance(raw.get("domains", []), list):
            raise ValueError("disabled.json の形式が不正です")
        domains = [canonical_domain_id(str(d)) for d in raw.get("domains", [])]
        unknown = [d for d in domains if d not in DOMAIN_IDS]
        if unknown:
            raise ValueError(f"未知の分野: {unknown}")
        return {"all": bool(raw.get("all", False)), "domains": domains,
                "reason": str(raw.get("reason", "")), "corrupt": False}
    except (OSError, ValueError) as exc:
        return {"all": True, "domains": list(DOMAIN_IDS),
                "reason": f"停止情報が壊れているため自動実行を保留します: {exc}",
                "corrupt": True}


# ------------------------------------------------------------------ 実験入力

def _resolve_input(root: Path, input_ref: str) -> Path:
    path = (root / input_ref).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        raise LocalLoopError(
            f"input_ref がルート外を指しています: {input_ref}", 2) from None
    return path


def _read_experiment(root: Path, step: Mapping) -> tuple[dict | None, str, str | None]:
    """(実験dict or None, input_version, エラー or None) を返す。"""
    path = _resolve_input(root, step["input_ref"])
    if not path.is_file():
        return None, hashlib.sha256(
            f"missing:{step['input_ref']}".encode()).hexdigest(), \
            f"入力ファイルがありません: {step['input_ref']}"
    raw_bytes = path.read_bytes()
    try:
        data = json.loads(raw_bytes.decode("utf-8"),
                          parse_constant=_reject_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        return None, hashlib.sha256(raw_bytes).hexdigest(), \
            f"入力JSONが不正です: {exc}"
    try:
        version = contract_input_version(data)
    except ValueError as exc:
        return None, hashlib.sha256(raw_bytes).hexdigest(), \
            f"入力数値が不正です: {exc}"
    try:
        _validate_experiment(data, step.get("expected_fold_ids"))
    except InputInvalid as exc:
        return None, version, str(exc)
    return data, version, None


def _validate_experiment(data: Any, expected_fold_ids=None) -> None:
    if not isinstance(data, Mapping):
        raise InputInvalid("実験入力の最上位は辞書であること")
    required = {"experiment_id", "dataset_version", "split_id", "metric",
                "direction", "aggregation", "folds"}
    missing = required - set(data)
    if missing:
        raise InputInvalid(f"実験入力に不足があります: {sorted(missing)}")
    for key in ("experiment_id", "dataset_version", "split_id", "metric"):
        if not isinstance(data[key], str) or not data[key]:
            raise InputInvalid(f"{key} は空でない文字列であること")
    if data["direction"] not in ("minimize", "maximize"):
        raise InputInvalid("direction は minimize / maximize のどちらかであること")
    if data["aggregation"] != "mean_of_fold_scores":
        raise InputInvalid("aggregation は mean_of_fold_scores のみ対応しています")
    folds = data["folds"]
    if not isinstance(folds, list) or not folds:
        raise InputInvalid("folds は空でない配列であること")
    ids: list[str] = []
    for fold in folds:
        if not isinstance(fold, Mapping) or set(fold) != {"id", "baseline", "candidate"}:
            raise InputInvalid("fold は id / baseline / candidate だけを持つこと")
        if not isinstance(fold["id"], str) or not fold["id"]:
            raise InputInvalid("fold id は空でない文字列であること")
        if fold["id"] in ids:
            raise InputInvalid(f"fold id が重複しています: {fold['id']}")
        ids.append(fold["id"])
        for key in ("baseline", "candidate"):
            v = fold[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not _is_finite_number(v):
                raise InputInvalid(f"fold {fold['id']} の {key} は有限の数値であること")
    if expected_fold_ids is not None and set(map(str, expected_fold_ids)) != set(ids):
        raise InputInvalid(
            f"fold集合が期待と違います: 期待 {sorted(map(str, expected_fold_ids))} / "
            f"実際 {sorted(ids)}（欠落・混在を確定しません）")
    # CL-07: 個々の値が有限でも、平均・差の途中計算が溢れることがある。副作用
    # （成果物・台帳・実行記録）の前に、派生値まで有限かを確かめて拒否する。
    try:
        derived = compare_experiment(data, "0" * 64)
    except (OverflowError, ValueError, ZeroDivisionError, TypeError) as exc:
        raise InputInvalid(
            f"数値が大きすぎて比較を計算できません: {type(exc).__name__}") from exc
    if not _all_finite(derived):
        raise InputInvalid("平均・差の計算結果が有限になりません（値が大きすぎます）")


def compare_experiment(data: Mapping, input_version: str) -> dict:
    """fold平均の比較。丸めは表示時だけ行い、ここでは生値を保持する。"""
    folds = []
    minimize = data["direction"] == "minimize"
    wins = losses = ties = 0
    for fold in data["folds"]:
        base, cand = float(fold["baseline"]), float(fold["candidate"])
        delta = cand - base
        better = delta < 0 if minimize else delta > 0
        worse = delta > 0 if minimize else delta < 0
        wins += better
        losses += worse
        ties += not better and not worse
        folds.append({"id": fold["id"], "baseline": base, "candidate": cand,
                      "delta": delta,
                      "outcome": "win" if better else "loss" if worse else "tie"})
    n = len(folds)
    baseline_mean = sum(f["baseline"] for f in folds) / n
    candidate_mean = sum(f["candidate"] for f in folds) / n
    worst = (max(folds, key=lambda f: f["delta"]) if minimize
             else min(folds, key=lambda f: f["delta"]))
    return {
        "experiment_id": data["experiment_id"],
        "dataset_version": data["dataset_version"],
        "split_id": data["split_id"],
        "metric": data["metric"],
        "direction": data["direction"],
        "aggregation": data["aggregation"],
        "input_version": input_version,
        "fold_count": n,
        "baseline_mean": baseline_mean,
        "candidate_mean": candidate_mean,
        "delta": candidate_mean - baseline_mean,
        "wins": wins, "losses": losses, "ties": ties,
        "worst_fold": {"id": worst["id"], "delta": worst["delta"]},
        "folds": folds,
        "external_submissions": 0,
        "note": "全foldが同じ分割定義を共有する前提の単純平均。"
                "統計的有意差や未知データでの優位は結論づけない。",
    }


def _is_finite_number(value: Any) -> bool:
    """有限の実数か。311桁の整数のように float に変換できない値も偽にする (CL-07)。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _all_finite(node: Any) -> bool:
    """辞書・配列の中の数値がすべて有限か（非数値はそのまま許す）。"""
    if isinstance(node, bool):
        return True
    if isinstance(node, (int, float)):
        return _is_finite_number(node)
    if isinstance(node, Mapping):
        return all(_all_finite(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return all(_all_finite(v) for v in node)
    return True


def _fmt(value: float) -> str:
    if not _is_finite_number(value):
        raise ValueError(f"非有限または非数値です: {value!r}")
    return f"{value:.3f}" if abs(value) < 100 else f"{value:.6g}"


def _summary_line(result: Mapping) -> str:
    for key in ("baseline_mean", "candidate_mean", "delta"):
        if not _is_finite_number(result.get(key)):
            raise ValueError(
                f"{key} が有限数値ではありません: {result.get(key)!r}")
    worst_fold = result.get("worst_fold")
    if not isinstance(worst_fold, Mapping) \
            or not _is_finite_number(worst_fold.get("delta")):
        raise ValueError("worst_fold が不正です")
    for key in ("fold_count", "wins", "losses"):
        if isinstance(result.get(key), bool) \
                or not isinstance(result.get(key), int):
            raise ValueError(f"{key} が整数ではありません")
    return (f"実験 {result['experiment_id']} の比較が完了しました。"
            f"{result['fold_count']}分割の平均{str(result['metric']).upper()}は"
            f"{_fmt(result['baseline_mean'])}から{_fmt(result['candidate_mean'])}"
            f"（差 {_fmt(result['delta'])}、{result['wins']}勝{result['losses']}敗）。"
            f"{worst_fold['id']}では{_fmt(abs(worst_fold['delta']))}"
            f"{'悪化' if result['losses'] else 'の差'}しています。")


# ------------------------------------------------------------------ 台帳の読取

def _ro_ledger(root: Path) -> sqlite3.Connection:
    path = _paths(root)["ledger"]
    if not path.is_file():
        raise LocalLoopError(
            f"台帳がありません: {path}。先に init を実行してください", 2)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                           timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _ledger_snapshot(root: Path) -> dict:
    """単一の読取トランザクションによるスナップショット。閲覧でDB・ディレクトリを作らない。"""
    conn = _ro_ledger(root)
    try:
        conn.execute("BEGIN")
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"tasks", "effects", "events"} <= tables:
                raise LocalLoopError("台帳の形式が違います（必須テーブル不足）", 2)
            tasks = []
            for r in conn.execute("SELECT * FROM tasks ORDER BY task_id"):
                d = dict(r)
                d["depends_on"] = json.loads(d["depends_on"])
                d["payload"] = json.loads(d["payload"])
                tasks.append(d)
            effects = [dict(r) for r in conn.execute(
                "SELECT * FROM effects ORDER BY created_at, effect_key")]
            for e in effects:
                e["result"] = json.loads(e["result"]) if e["result"] else None
            leases = {}
            if "leases" in tables:
                for r in conn.execute(
                        "SELECT resource_id,expires_at,epoch FROM leases"):
                    leases[r["resource_id"]] = (float(r["expires_at"]),
                                                int(r["epoch"]))
            revision = conn.execute(
                "SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            run_pins: dict[str, dict] = {}
            if "run_pins" in tables:
                for r in conn.execute(
                        "SELECT task_id, run_id, attempt_no, input_version, "
                        "spec_hash, required, effect_key, id "
                        "FROM run_pins ORDER BY id"):
                    d = dict(r)
                    d["required"] = json.loads(d["required"]) \
                        if isinstance(d["required"], str) else d["required"]
                    run_pins[d["task_id"]] = d
            evidence_by_task: dict[str, list[dict]] = {}
            if "evidence_records" in tables:
                for r in conn.execute(
                        "SELECT * FROM evidence_records ORDER BY id"):
                    d = dict(r)
                    evidence_by_task.setdefault(d["task_id"], []).append(d)
            evidence_root = None
            if "ledger_settings" in tables:
                row = conn.execute(
                    "SELECT value FROM ledger_settings "
                    "WHERE key='evidence_root'").fetchone()
                evidence_root = row[0] if row else None
            legacy_unverified_ids: set[str] = set()
            if "legacy_task_flags" in tables:
                for r in conn.execute(
                        "SELECT task_id FROM legacy_task_flags "
                        "WHERE flag='legacy_unverified'"):
                    legacy_unverified_ids.add(r[0])
            legacy_unverified = len(legacy_unverified_ids)
            if "schema_meta" in tables and "evidence_records" in tables:
                # 旗が個別に欠落していても、検証済みの証拠を持たない完了は
                # 未再検証に数える (Astra第5回 C-5)。旗付きとの重複は除く。
                if "legacy_task_flags" in tables:
                    rows = conn.execute(
                        "SELECT t.task_id FROM tasks t WHERE t.state='done' AND ("
                        " EXISTS (SELECT 1 FROM legacy_task_flags f WHERE "
                        "  f.task_id=t.task_id AND f.flag='legacy_unverified') "
                        " OR NOT EXISTS (SELECT 1 FROM evidence_records v WHERE "
                        "  v.task_id=t.task_id AND v.verdict='verified'))"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT t.task_id FROM tasks t WHERE t.state='done' "
                        "AND NOT EXISTS (SELECT 1 FROM evidence_records v "
                        "WHERE v.task_id=t.task_id AND v.verdict='verified')"
                    ).fetchall()
                legacy_unverified_ids = {r[0] for r in rows}
                legacy_unverified = len(legacy_unverified_ids)
            return {"tasks": tasks, "effects": effects, "leases": leases,
                    "run_pins": run_pins,
                    "evidence_by_task": evidence_by_task,
                    "evidence_root": evidence_root,
                    "taken_at": float(time.time()),
                    "revision": int(revision),
                    "legacy_unverified": int(legacy_unverified),
                    "legacy_unverified_ids": legacy_unverified_ids}
        finally:
            conn.execute("ROLLBACK")
    finally:
        conn.close()


def _initialized(root: Path) -> dict:
    p = _paths(root)
    return {"config": p["config"].is_file(), "goals": p["goals"].is_file(),
            "inbox": p["inbox"].is_dir(), "ledger": p["ledger"].is_file()}


def _require_initialized(root: Path) -> None:
    state = _initialized(root)
    if not all(state.values()):
        missing = [k for k, v in state.items() if not v]
        raise LocalLoopError(
            f"未初期化です（不足: {', '.join(missing)}）。"
            f"先に python3 -m agent_large init --root {root} を実行してください", 2)


# ------------------------------------------------------------------ doctor

def doctor(root: str | Path, probe: bool = True) -> tuple[dict, int]:
    """読取専用の事前確認。依存・設定・利用可能な機能と理由を返す。

    外部AIのCLI検出はしない (which も stat もしない)。既存CLIの確認は
    本人が系統を選び、local_probe 許可を出した後の detect だけが行う。
    """
    root = Path(root)
    p = _paths(root)
    try:
        import fcntl  # noqa: F401
        has_fcntl = True
    except ImportError:
        has_fcntl = False
    try:
        import yaml
        yaml_version = getattr(yaml, "__version__", "unknown")
    except ImportError:
        yaml_version = None
    if probe:
        from .skill import probe_isolation
        isolation = probe_isolation()
    else:
        from .skill import bwrap_available
        isolation = {"available": False, "bwrap_present": bwrap_available(),
                     "isolation": "not_probed",
                     "reason": "隔離プローブを省略しました（未検証）"}
    init_state = _initialized(root)
    config_state: dict[str, Any] = {"present": init_state["config"],
                                    "valid": None, "error": None,
                                    "labels": None}
    exit_code = 0
    if init_state["config"]:
        try:
            cfg = load_domain_config(p["config"])
            config_state["valid"] = True
            config_state["labels"] = dict(cfg.labels)
        except DomainConfigError as exc:
            config_state["valid"] = False
            config_state["error"] = str(exc)
            exit_code = 2
    core_ok = sys.version_info >= (3, 10) and has_fcntl
    if not core_ok and exit_code == 0:
        exit_code = 1
    disabled = _load_disabled(root) if root.exists() else {
        "all": False, "domains": [], "reason": "", "corrupt": False}
    result = {
        "root": str(root),
        "initialized": all(init_state.values()),
        "init_state": init_state,
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "fcntl": has_fcntl,
        "sigkill": hasattr(signal, "SIGKILL"),
        "pyyaml": yaml_version,
        "config": config_state,
        "disabled": disabled,
        "features": {
            "local_loop": {
                "available": core_ok,
                "reason": "" if core_ok else
                "Python 3.10+ と fcntl（Linux）が必要です。"
                "未対応OSの全機能対応はうたいません"},
            "yaml_routing_config": {
                "available": yaml_version is not None,
                "reason": "" if yaml_version else
                "PyYAML がありません。JSON設定は使えます。"
                "YAMLには pip install 'chronos-loop[yaml]' が必要です"},
            "external_skills": {
                "available": bool(isolation["available"]),
                "isolation": isolation["isolation"],
                "reason": isolation["reason"]},
        },
        "external_send": False,
        "production_activation": False,
        "cli_discovery": {
            "state": "not_run_by_doctor",
            "reason": "既存CLIの検出は本人の系統選択と local_probe "
                      "許可の後に detect で行います"},
    }
    return result, exit_code


# ------------------------------------------------------------------ init

def init_root(root: str | Path, example: str | None = None) -> tuple[dict, int]:
    """指定ルートを準備する。既存の設定・データは保持する（冪等）。"""
    root = Path(root)
    p = _paths(root)
    # 既存設定が不正なら、汎用設定で上書きせず何も作らずに止める。
    if p["config"].exists():
        _load_config(root)
    if p["goals"].exists():
        _load_goals(root)
    created: list[str] = []
    preserved: list[str] = []

    def put(path: Path, data: bytes, label: str) -> None:
        (created if _write_if_absent(path, data) else preserved).append(label)

    put(p["config"], _json_bytes(default_domain_config_dict()),
        "config/domains.local.json")
    _load_config(root)  # 作った/既存の設定が実際に読めることを確認
    p["inbox"].mkdir(parents=True, exist_ok=True)
    p["artifacts"].mkdir(parents=True, exist_ok=True)
    p["reports"].mkdir(parents=True, exist_ok=True)
    if example == "research":
        put(p["goals"], _json_bytes(EXAMPLE_GOALS), "private/goals.json")
        put(p["inbox"] / "exp-001.json", _json_bytes(EXAMPLE_EXPERIMENT),
            "private/inbox/exp-001.json")
    else:
        put(p["goals"], _json_bytes({"goals": []}), "private/goals.json")
    put(p["disabled"], _json_bytes({"all": False, "domains": [], "reason": ""}),
        "private/disabled.json")
    migrated = None
    if p["ledger"].exists():
        preserved.append("private/ledger.sqlite")
        # 明示的なセットアップなので旧台帳はバックアップ付きで移行する。
        migrated = migrate_ledger(p["ledger"], backup_dir=p["backups"])
    else:
        Ledger(str(p["ledger"]))
        migrated = migrate_ledger(p["ledger"], backup_dir=p["backups"])
        created.append("private/ledger.sqlite")
    result = {
        "root": str(root),
        "example": example,
        "created": created,
        "preserved": preserved,
        "migrated": bool(migrated and migrated["changed"]),
        "next": "config/domains.local.json と private/goals.json を編集し、"
                "private/inbox/ に実験結果JSONを置いて run --once を実行",
        "external_send": False,
        "production_activation": False,
        "cli_discovery": {
            "state": "not_run_by_doctor",
            "reason": "既存CLIの検出は本人の系統選択と local_probe "
                      "許可の後に detect で行います"},
    }
    return result, 0


# ------------------------------------------------------------------ status

def status(root: str | Path) -> tuple[dict, int]:
    """読取専用の状態。対象不在を0件成功にしない。"""
    root = Path(root)
    _require_initialized(root)
    cfg = _load_config(root)
    goals = _load_goals(root)
    snap = _ledger_snapshot(root)
    disabled = _load_disabled(root)
    plans = _plans(root, goals, tasks=snap["tasks"])
    inspected = _inspect_runtime_state(root, plans, snap)
    tasks = snap["tasks"]
    by_state: dict[str, int] = {}
    for t in tasks:
        by_state[t["state"]] = by_state.get(t["state"], 0) + 1
    needs_reconcile_tasks = inspected["needs_reconcile_tasks"]
    needs_reconcile_details = [
        {"task_id": tid, "reasons": inspected["reconcile_reasons"][tid]}
        for tid in needs_reconcile_tasks
    ]
    # 現在要求中の要判断だけを数える。廃止・保留・置換済みの確認依頼は
    # 台帳に残したまま、別枠（review_requests / non_current_requests）で示す。
    effective = _resolve_effective(
        plans, inspected["by_id"], inspected["reconcile_reasons"],
        inspected["legacy_unverified_ids"])
    classified = _classify_requests(tasks, plans, effective)
    waiting = [t for t, _ in classified["current"]]
    request_counts, non_current_requests = _request_summary(classified)
    # CL-03: 完了数・最終成功日時は「現在有効な完了」だけで数える。照合待ち・
    # 旧版未再検証の完了は履歴として分けて数え、成功実績に含めない。
    reconcile_set = set(needs_reconcile_tasks) | set(inspected["legacy_unverified_ids"])
    current_done = [t for t in tasks if t["state"] == "done"
                    and t["task_id"] not in reconcile_set]
    done_times = [t["updated_at"] for t in current_done]
    current_done_ids = {t["task_id"] for t in current_done}
    confirmed_times = [e["updated_at"] for e in snap["effects"]
                       if e["status"] == "confirmed"
                       and e["task_id"] in current_done_ids]
    last = max(done_times + confirmed_times, default=None)
    reports = []
    reports_version = None
    reports_dir = _paths(root)["reports"]
    if reports_dir.is_dir():
        from agent_large.ui.atomic import PublishError, read_published_set
        try:
            # 表示一式は同じ版を1回だけ固定して読む (複数ファイルを読む間に
            # 版が切り替わっても新旧が混ざらない。R10)。
            reports_version, pinned = read_published_set(reports_dir)
            for name, body in sorted(pinned.items()):
                if name.startswith("."):
                    continue
                reports.append({
                    "path": str((reports_dir / name).relative_to(root)),
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                })
        except PublishError:
            # 版別形式になる前 (旧形式・未生成) は、通常ファイルを列挙する
            for path in sorted(reports_dir.iterdir()):
                if path.is_file() and not path.name.startswith("."):
                    reports.append({
                        "path": str(path.relative_to(root)),
                        "bytes": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    })
    try:
        schema = schema_version_of(_paths(root)["ledger"])
    except Exception:
        schema = None
    result = {
        "root": str(root),
        "initialized": True,
        "revision": snap["revision"],
        "schema_version": schema,
        "migration_required": schema is not None and schema < SCHEMA_VERSION,
        "running": by_state.get("running", 0),
        "done": len(current_done),
        "done_current": len(current_done),
        "done_history": by_state.get("done", 0),
        "waiting_for_user": len(waiting),
        "waiting_breakdown": {
            "blocked-gate": sum(1 for t in waiting
                                if t["state"] == "blocked-gate"),
            "blocked-user-fact": sum(1 for t in waiting
                                     if t["state"] == "blocked-user-fact")},
        "review_requests": request_counts,
        "non_current_requests": non_current_requests,
        "needs_reconcile": len(needs_reconcile_tasks),
        "needs_reconcile_tasks": needs_reconcile_tasks,
        "needs_reconcile_details": needs_reconcile_details,
        "disabled": disabled,
        "last_success_at": (datetime.fromtimestamp(last, timezone.utc)
                            .isoformat() if last else None),
        "reports": reports,
        "reports_version": reports_version,
        "tasks_by_state": by_state,
        "task_total": len(tasks),
        "goals": [g["goal_id"] for g in goals],
        "domain_labels": dict(cfg.labels),
        "legacy_unverified_done": snap["legacy_unverified"],
        "external_submissions": 0,
    }
    exit_code = 3 if (disabled["all"] or needs_reconcile_tasks) else 0
    return result, exit_code


# ------------------------------------------------------------------ run

@contextmanager
def _run_lock(root: Path):
    """並行起動でも比較呼出を合計1回にするためのプロセス間ロック。"""
    path = _paths(root)["lock"]
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:
            pass  # doctor が未対応環境として表示する
        yield
    finally:
        fh.close()


def _safe_segment(text: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in text) or "_"


DEFAULT_REVIEW_QUESTION = "比較結果を確認して次の進め方を決めてください"
_WAITING_STATES = ("blocked-gate", "blocked-user-fact")


def _normalize_fold_ids(ids: Any) -> Any:
    """期待fold集合を順序に依存しない形へ正規化する（C3）。

    expected_fold_ids は検査上「集合」として扱われる。識別（spec_hash）も
    同じ扱いにするため、文字列化して整列した配列にする。None はそのまま。
    """
    if isinstance(ids, list):
        return sorted(map(str, ids))
    return ids


def _plan_spec(step: Mapping, *, fold_ids: Any = "__normalized__") -> dict:
    if fold_ids == "__normalized__":
        fold_ids = _normalize_fold_ids(step.get("expected_fold_ids"))
    return {"handler": step["handler"], "expected_fold_ids": fold_ids,
            "aggregation": "mean_of_fold_scores"}


_MAX_PERMUTATION_PROOF = 7


def _legacy_spec_equivalent(plan: dict, legacy_hash: Any,
                            artifact_fold_ids: list | None) -> bool:
    """旧版（配列順を保持していた）の spec_hash が、同じ期待集合の並べ替えだけで
    作られたことを、保存された証拠との集合一致で証明できるか（C3）。

    ハッシュ不一致を無条件に受け入れない。次の全てを満たすときだけ真:
      1. 現在の期待集合が、成果物（検証済みの比較結果）の fold 集合と一致する。
      2. 現在の期待集合の何らかの並べ順から、旧 spec_hash を再計算で再現できる。
         （handler・aggregation など他の仕様が変わっていれば再現できない）
    要素の追加・削除・置換は、並べ替えでは旧ハッシュを再現できず偽になる。
    """
    expected = plan["step"].get("expected_fold_ids")
    if not isinstance(expected, list) or not expected \
            or not isinstance(legacy_hash, str) or not legacy_hash \
            or not artifact_fold_ids:
        return False
    if set(map(str, expected)) != set(map(str, artifact_fold_ids)):
        return False
    from itertools import permutations
    orders: list[list] = []
    if len(expected) <= _MAX_PERMUTATION_PROOF:
        orders = [list(o) for o in permutations(expected)]
    else:  # 要素が多い場合は、保存証拠に現れる自然な並びだけを試す
        by_artifact = list(artifact_fold_ids)
        orders = [list(expected), list(reversed(expected)), by_artifact,
                  list(reversed(by_artifact)), sorted(expected, key=str)]
    return any(
        contract_spec_hash(_plan_spec(plan["step"], fold_ids=o)) == legacy_hash
        for o in orders)


def _review_question(step: Mapping) -> str:
    return step["question"] if "question" in step else DEFAULT_REVIEW_QUESTION


def _digest12(parts: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:12]


def _plans(root: Path, goals: list[dict], *,
           tasks: list[dict] | None = None) -> list[dict]:
    """2段階計画作成: まず各工程のタスクIDを確定し、次に依存と確認依頼を解決する。

    確認依頼（user_review）は親ごとではなく「工程ごとに1件」（C2）。
    各 plan の ``reviews`` に、その plan を親に持つ確認工程の spec を入れる。
    spec は全親（fan-in）の plan を持ち、同じ辞書を全親が共有する。
    """
    if tasks is None:
        tasks = _ledger_snapshot(root)["tasks"]
    by_id = {t["task_id"]: t for t in tasks}
    plans: list[dict] = []
    for goal in goals:
        domain = canonical_domain_id(str(goal["domain"]))
        steps = {s["step_id"]: s for s in goal["steps"]}
        goal_plans_by_step: dict[str, dict] = {}
        goal_plans: list[dict] = []
        # Pass 1: 各 experiment_compare 工程の入力版とタスクIDを確定
        for step in goal["steps"]:
            if step["handler"] != "experiment_compare":
                continue
            data, version, error = _read_experiment(root, step)
            plan = {
                "goal": goal, "step": step, "domain": domain,
                "data": data, "input_version": version, "error": error,
                "spec_hash": contract_spec_hash(_plan_spec(step)),
                "task_id": f"{goal['goal_id']}:{step['step_id']}:{version[:12]}",
                "dep_steps": list(step.get("depends_on", [])),
                "dep_task_ids": [],
                "reviews": [],
                "review_steps": [],
                "review_step": None,
                "review_task_id": None,
                "steps": steps,
            }
            # CL-06: 工程の種別を変えても同じ工程ID・同じ入力版だとタスクIDが重なる。
            # 別種別（確認依頼など）の既存タスクと衝突する場合は、実行前に構造化
            # エラーで拒否する（旧依頼を黙って流用せず、進行不能にもしない）。
            clash = by_id.get(plan["task_id"])
            if clash is not None and (
                    (clash.get("payload") or {}).get("handler")
                    != "experiment_compare"):
                raise LocalLoopError(
                    f"工程 {goal['goal_id']}:{step['step_id']} のタスクID "
                    f"{plan['task_id']} は、別種別（"
                    f"{(clash.get('payload') or {}).get('handler') or '不明'}）の"
                    "既存タスクと衝突します。工程の種別を変える時は step_id も"
                    "新しくしてください（実行・台帳変更はしていません）", 2,
                    code="task_identity_collision")
            goal_plans_by_step[step["step_id"]] = plan
            goal_plans.append(plan)
        # Pass 2: 確認工程ごとに全親の集合を解決する
        review_by_step: dict[str, tuple[dict, str]] = {}
        for step in goal["steps"]:
            if step["handler"] != "user_review":
                continue
            parents: list[dict] = []
            # _validate_goals guarantees every review names comparison parents.
            for dep in dict.fromkeys(step["depends_on"]):
                parents.append(goal_plans_by_step[dep])
            parent_ids = [p["task_id"] for p in parents]
            review_id = (
                f"{goal['goal_id']}:{step['step_id']}:"
                f"{parents[0]['input_version'][:12]}" if len(parents) == 1
                else f"{goal['goal_id']}:{step['step_id']}:{_digest12(parent_ids)}")
            spec = {"goal": goal, "step": step, "domain": domain,
                    "goal_id": goal["goal_id"], "step_id": step["step_id"],
                    "question": _review_question(step),
                    "parents": parents, "parent_task_ids": parent_ids,
                    "review_id": _resolve_review_id(review_id, by_id, goal["goal_id"],
                                                   step["step_id"], _review_question(step),
                                                   parent_ids)}
            review_by_step[step["step_id"]] = (step, spec["review_id"])
            for parent in parents:
                parent["reviews"].append(spec)
                parent["review_steps"].append(step)
        for plan in goal_plans:
            resolved_deps: list[str] = []
            for dep in plan["dep_steps"]:
                if dep in goal_plans_by_step:
                    resolved_deps.append(goal_plans_by_step[dep]["task_id"])
                elif dep in review_by_step:
                    resolved_deps.append(review_by_step[dep][1])
                else:
                    raise LocalLoopError(f"Cannot resolve dependency: {dep}", 2)
            plan["dep_task_ids"] = resolved_deps
            if plan["reviews"]:
                first = plan["reviews"][0]
                plan["review_step"] = first["step"]
                plan["review_task_id"] = first["review_id"]
            plans.append(plan)
    return plans


def _review_specs(plans: list[dict]) -> dict[tuple[str, str], dict]:
    """現在の目標設定にある確認工程 spec を (goal_id, step_id) で引く。"""
    specs: dict[tuple[str, str], dict] = {}
    for plan in plans:
        for spec in plan.get("reviews", []):
            specs[(spec["goal_id"], spec["step_id"])] = spec
    return specs


def _pin_spec(root: Path, plan: dict) -> dict:
    """実行開始と同時に固定する完了条件 (P0-06)。決定的に作る。"""
    comparison_path, _ = _artifact_paths(root, plan)
    return {"run_id": f"{plan['task_id']}@{plan['input_version'][:16]}",
            "input_version": plan["input_version"],
            "spec_hash": plan["spec_hash"],
            "required": [{"path": str(comparison_path), "kind": "json",
                          "min_size": 1}]}


def _effect_input(plan: dict) -> str:
    """効果の入力版 (pin / 証拠と同一の正本 input_version を使う。P0-06)。"""
    return str(plan["input_version"])


def _artifact_dir(root: Path, plan: dict) -> Path:
    exp = _safe_segment(str((plan["data"] or {}).get("experiment_id", "unknown")))
    return _paths(root)["artifacts"] / exp / plan["input_version"][:16]


def _verification_path(root: Path, plan: dict, attempt_no: int = 1) -> Path:
    """検証記録はタスクと試行で分離する (共有 comparison.json でも上書きしない)。"""
    directory = _artifact_dir(root, plan)
    task_seg = _safe_segment(plan["task_id"])
    task_hash = hashlib.sha256(plan["task_id"].encode("utf-8")).hexdigest()[:8]
    attempt = int(attempt_no) if attempt_no and int(attempt_no) >= 1 else 1
    return (directory / "verifications" / f"{task_seg}-{task_hash}"
            / f"attempt-{attempt}" / "verification.json")


def _artifact_paths(root: Path, plan: dict,
                    attempt_no: int = 1) -> tuple[Path, Path]:
    directory = _artifact_dir(root, plan)
    return directory / "comparison.json", _verification_path(
        root, plan, attempt_no=attempt_no)


def _expected_comparison(plan: dict) -> dict:
    return compare_experiment(plan["data"], plan["input_version"])


def _json_strict_equal(a: Any, b: Any) -> bool:
    """bool と int/float を混同せず、非有限数も拒否する厳密比較。"""
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if not (math.isfinite(a) and math.isfinite(b)):
            return False
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return set(a.keys()) == set(b.keys()) and all(
            _json_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(
            _json_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def _default_run_id(plan: dict) -> str:
    return f"{plan['task_id']}@{plan['input_version'][:16]}"


def _resolve_verification_path(root: Path, plan: dict,
                               *, verification_ref: str | None = None,
                               attempt_no: int = 1) -> Path:
    if verification_ref:
        candidate = (root / verification_ref).resolve()
        try:
            candidate.relative_to(_paths(root)["artifacts"].resolve())
        except ValueError:
            return _verification_path(root, plan, attempt_no=attempt_no)
        return candidate
    return _verification_path(root, plan, attempt_no=attempt_no)


def _check_verification_record(
    root: Path, plan: dict, comparison_path: Path, verification_path: Path,
    ev, *, expected_run_id: str | None = None,
    expected_attempt_no: int | None = None,
    artifact_fold_ids: list | None = None,
) -> str:
    """('valid'|'verification_missing'|'verification_invalid') を返す。"""
    artifacts_root = _paths(root)["artifacts"].resolve()
    try:
        resolved = verification_path.resolve()
        resolved.relative_to(artifacts_root)
    except ValueError:
        return "verification_invalid"
    if not verification_path.exists():
        return "verification_missing"
    if not verification_path.is_file():
        return "verification_invalid"
    try:
        rec = json.loads(verification_path.read_text(encoding="utf-8"),
                         parse_constant=_reject_constant)
    except (OSError, ValueError):
        return "verification_invalid"
    if not isinstance(rec, dict):
        return "verification_invalid"
    if rec.get("verdict") != "verified":
        return "verification_invalid"
    if rec.get("task_id") != plan["task_id"]:
        return "verification_invalid"
    if rec.get("input_version") != plan["input_version"]:
        return "verification_invalid"
    if rec.get("spec_hash") != plan["spec_hash"] and not _legacy_spec_equivalent(
            plan, rec.get("spec_hash"), artifact_fold_ids):
        # 旧版は expected_fold_ids を並び順のまま識別していた。並べ替えだけの
        # 差は、保存証拠（成果物のfold集合）との集合一致と旧ハッシュの再現で
        # 証明できる場合に限り同値とみなす (C3)。
        return "verification_invalid"
    expected_artifact_ref = str(comparison_path.relative_to(root))
    if rec.get("artifact_ref") != expected_artifact_ref:
        return "verification_invalid"
    if rec.get("sha256") != ev.sha256:
        return "verification_invalid"
    rec_bytes = rec.get("bytes")
    if isinstance(rec_bytes, bool) or rec_bytes != ev.size:
        return "verification_invalid"
    # 実行IDと試行番号が欠落している旧形式記録は、このタスクへの帰属を
    # 証明できないため自動で付け替えない。
    rec_run_id = rec.get("run_id")
    if not isinstance(rec_run_id, str) or not rec_run_id:
        return "verification_invalid"
    if expected_run_id is not None and rec_run_id != expected_run_id:
        return "verification_invalid"
    rec_attempt = rec.get("attempt_no")
    if isinstance(rec_attempt, bool) or not isinstance(rec_attempt, int) \
            or rec_attempt < 1:
        return "verification_invalid"
    if expected_attempt_no is not None and rec_attempt != int(expected_attempt_no):
        return "verification_invalid"
    return "valid"


def _artifact_state(root: Path, plan: dict, *,
                    verification_ref: str | None = None,
                    run_id: str | None = None,
                    attempt_no: int | None = None,
                    require_verification: bool = True) -> tuple[str, dict | None]:
    """('valid'|'absent'|'invalid'|'verification_missing'|'verification_invalid', summary)。"""
    comparison_path, default_verification_path = _artifact_paths(
        root, plan, attempt_no=attempt_no or 1)
    verification_path = _resolve_verification_path(
        root, plan, verification_ref=verification_ref,
        attempt_no=attempt_no or 1) if verification_ref else default_verification_path
    if not comparison_path.exists():
        return "absent", None
    try:
        # CL-01: 検証した内容と表示する内容を同一にする。成果物は1回だけ読み、
        # その同じバイト列を、期待値との照合・検証器のハッシュ・表示文の生成の
        # すべてに使う（検証後に読み直さない）。
        raw = comparison_path.read_bytes()
        actual = json.loads(raw.decode("utf-8"),
                            parse_constant=_reject_constant)
        expected = _expected_comparison(plan)
        if not _json_strict_equal(actual, expected):
            return "invalid", None
        verifier = EvidenceVerifier(
            allowed_root=str(_paths(root)["artifacts"]))
        result = verifier.verify([EvidenceSpec(
            path=str(comparison_path), kind="json",
            required_keys=("experiment_id", "input_version", "baseline_mean",
                           "candidate_mean", "delta", "folds"))])
        if not result.passed or not result.evidences:
            return "invalid", None
        ev = result.evidences[0]
        if hashlib.sha256(raw).hexdigest() != ev.sha256 or len(raw) != ev.size:
            return "invalid", None  # 検証の途中で内容が変わった
        line = _summary_line(actual)
        if require_verification:
            vstate = _check_verification_record(
                root, plan, comparison_path, verification_path, ev,
                expected_run_id=run_id, expected_attempt_no=attempt_no,
                artifact_fold_ids=[f.get("id") for f in actual.get("folds", [])
                                   if isinstance(f, dict)])
            if vstate != "valid":
                return vstate, None
        summary = {
            "experiment_id": expected["experiment_id"],
            "artifact_ref": str(comparison_path.relative_to(root)),
            "verification_ref": str(verification_path.relative_to(root)),
            "baseline_mean": expected["baseline_mean"],
            "candidate_mean": expected["candidate_mean"],
            "delta": expected["delta"],
            "wins": expected["wins"], "losses": expected["losses"],
            "sha256": ev.sha256, "bytes": ev.size,
            "line": line,
        }
        return "valid", summary
    except (OSError, ValueError, TypeError, KeyError):
        return "invalid", None


def _write_verification_receipt(root: Path, plan: dict,
                                comparison_path: Path,
                                verification_path: Path,
                                result, *, run_id: str,
                                attempt_no: int) -> None:
    ev = result.evidences[0]
    _atomic_write(verification_path, _json_bytes({
        "verdict": result.verdict,
        "record_hash": result.record_hash,
        "task_id": plan["task_id"],
        "run_id": run_id,
        "attempt_no": int(attempt_no),
        "input_version": plan["input_version"],
        "spec_hash": plan["spec_hash"],
        "artifact_ref": str(comparison_path.relative_to(root)),
        "sha256": ev.sha256, "bytes": ev.size,
        "verifier_version": "evidence-verifier-1",
    }))


def _write_artifact(root: Path, plan: dict, *,
                    run_id: str | None = None,
                    attempt_no: int = 1) -> dict:
    run_id = run_id or _default_run_id(plan)
    comparison_path, verification_path = _artifact_paths(
        root, plan, attempt_no=attempt_no)
    expected = _expected_comparison(plan)
    _atomic_write(comparison_path, _json_bytes(expected))
    verifier = EvidenceVerifier(allowed_root=str(_paths(root)["artifacts"]))
    result = verifier.verify([EvidenceSpec(
        path=str(comparison_path), kind="json",
        required_keys=("experiment_id", "input_version", "baseline_mean",
                       "candidate_mean", "delta", "folds"))])
    if not result.passed or not result.evidences:
        raise RuntimeError(
            "成果物の検証に失敗しました: "
            + ", ".join(v.code for v in result.violations))
    _write_verification_receipt(
        root, plan, comparison_path, verification_path, result,
        run_id=run_id, attempt_no=attempt_no)
    state, summary = _artifact_state(
        root, plan, run_id=run_id, attempt_no=attempt_no)
    if state != "valid" or summary is None:
        raise RuntimeError("保存した成果物を再検証できませんでした")
    return summary


def _reconstruct_verification(root: Path, plan: dict, *,
                              run_id: str, attempt_no: int) -> tuple[str, dict | None]:
    """比較ファイルが検証済みで検証記録だけ欠落している場合に再構成する。"""
    comparison_path, verification_path = _artifact_paths(
        root, plan, attempt_no=attempt_no)
    if not comparison_path.is_file() or verification_path.exists():
        return "verification_invalid", None
    try:
        actual = json.loads(comparison_path.read_text(encoding="utf-8"),
                            parse_constant=_reject_constant)
        expected = _expected_comparison(plan)
        if not _json_strict_equal(actual, expected):
            return "invalid", None
        verifier = EvidenceVerifier(
            allowed_root=str(_paths(root)["artifacts"]))
        result = verifier.verify([EvidenceSpec(
            path=str(comparison_path), kind="json",
            required_keys=("experiment_id", "input_version", "baseline_mean",
                           "candidate_mean", "delta", "folds"))])
        if not result.passed or not result.evidences:
            return "invalid", None
        _write_verification_receipt(
            root, plan, comparison_path, verification_path, result,
            run_id=run_id, attempt_no=attempt_no)
        return _artifact_state(
            root, plan, run_id=run_id, attempt_no=attempt_no)
    except (OSError, ValueError, TypeError):
        return "verification_missing", None


def _reconcile_reason_for_state(state: str) -> str:
    return {
        "absent": "完了済みですが比較成果物がありません",
        "invalid": "比較成果物が期待値または検証条件と一致しません",
        "verification_missing": "検証記録がありません",
        "verification_invalid": "検証記録がタスク・試行・成果物と一致しません",
    }.get(state, "成果物を再検証できません")


def _select_task_effect(effects: list[dict], task_id: str) -> dict | None:
    rows = [e for e in effects if e["task_id"] == task_id]
    if not rows:
        return None
    confirmed = [e for e in rows if e["status"] == "confirmed"]
    return (confirmed[-1] if confirmed else rows[-1])


def _verify_done_task(root: Path, plan: dict, snap: dict
                      ) -> tuple[dict | None, str | None]:
    """完了済みの比較工程の成果物・検証記録を再検証する。

    (検証済みの要約, None) か (None, 照合待ちの理由) を返す。run・status・
    dry-run・報告・表示直前の再確認が同じ判定を使う。"""
    task_id = plan["task_id"]
    if plan["error"]:
        return None, f"入力不正: {plan['error']}"
    effects = snap["effects"]
    run_pins = snap.get("run_pins") or {}
    legacy_unverified_ids = snap.get("legacy_unverified_ids") or set()
    eff = _select_task_effect(effects, task_id)
    eff_res = eff.get("result") if eff and isinstance(eff.get("result"), dict) else {}
    ver_ref = eff_res.get("verification_ref") if isinstance(eff_res, dict) else None
    pin = run_pins.get(task_id)
    exp_run_id = pin["run_id"] if pin else None
    exp_attempt_no = int(pin["attempt_no"]) if pin else (
        int(eff["attempts"]) if eff and eff.get("attempts") else None)
    if task_id in legacy_unverified_ids and pin is None:
        return None, ("旧版で完了した成果物の対象実行が固定されていないため"
                      "再検証できません")
    state, summary = _artifact_state(
        root, plan, verification_ref=ver_ref,
        run_id=exp_run_id, attempt_no=exp_attempt_no)
    if state != "valid" or summary is None:
        return None, _reconcile_reason_for_state(state)
    return summary, None


def _answer_evidence_problem(root: Path, task: dict, snap: dict) -> str | None:
    """回答済み確認工程の証拠が、今も完了時に固定した内容と一致するか。

    対象実行・試行番号・入力版・証拠仕様（必須成果物）・証拠ハッシュ・サイズを
    台帳の記録と実体で照合する。一致なら None、不一致なら理由を返す (CL-02)。"""
    task_id = task["task_id"]
    pin = (snap.get("run_pins") or {}).get(task_id)
    if pin is None:
        return "回答の対象実行が固定されていません"
    records = [r for r in (snap.get("evidence_by_task") or {}).get(task_id, [])
               if r.get("verdict") == "verified"]
    if not records:
        return "検証済みの回答証拠の記録がありません"
    matching = [r for r in records if (
        r.get("run_id"), int(r.get("attempt_no") or 0),
        r.get("input_version"), r.get("spec_hash")) == (
        pin["run_id"], int(pin["attempt_no"]), pin["input_version"],
        pin["spec_hash"])]
    if not matching:
        return "回答証拠が固定された実行・試行・入力版・仕様と一致しません"
    evidence_root = Path(snap.get("evidence_root") or root / "private").resolve()
    covered: list[tuple[dict, dict]] = []
    for rec in matching:
        path = Path(str(rec.get("path") or ""))
        resolved = (path if path.is_absolute() else evidence_root / path)
        try:
            resolved = resolved.resolve()
            rel = resolved.relative_to(evidence_root).as_posix()
        except (OSError, ValueError):
            return "回答証拠の場所が許可範囲外です"
        if not resolved.is_file():
            return "回答証拠のファイルがありません"
        try:
            body = resolved.read_bytes()
        except OSError:
            return "回答証拠のファイルを読めません"
        if hashlib.sha256(body).hexdigest() != str(rec.get("sha256")).lower() \
                or len(body) != int(rec.get("bytes") or -1):
            return "回答証拠の内容が完了時の記録（ハッシュ・サイズ）と違います"
        covered.append((rec, {"rel": rel, "bytes": len(body)}))
    for req in pin.get("required") or []:
        if not isinstance(req, dict):
            continue
        want = req.get("path")
        hit = [r for r, info in covered
               if (not want or info["rel"] == str(want))
               and (not req.get("kind") or r.get("kind") == req["kind"])
               and (req.get("min_size") is None
                    or info["bytes"] >= int(req["min_size"]))]
        if not hit:
            return "固定した証拠仕様の必須成果物を満たす回答証拠がありません"
    return None


def _inspect_runtime_state(root: Path, plans: list[dict], snap: dict) -> dict:
    """run / status / dry-run / reports で共有する読取専用の照合判定。"""
    from agent_large.ui.live import dispatching_is_alive

    tasks = snap["tasks"]
    effects = snap["effects"]
    by_id = {t["task_id"]: t for t in tasks}
    leases = snap.get("leases") or {}
    taken_at = float(snap.get("taken_at", 0.0))
    run_pins = snap.get("run_pins") or {}
    legacy_unverified_ids = snap.get("legacy_unverified_ids") or set()

    reconcile_reasons: dict[str, list[str]] = {}

    def add_reason(task_id: str, reason: str) -> None:
        reasons = reconcile_reasons.setdefault(task_id, [])
        if reason not in reasons:
            reasons.append(reason)

    for e in effects:
        if e["status"] in ("intent", "unknown") or (
                e["status"] == "dispatching"
                and not dispatching_is_alive(e, leases, taken_at)):
            add_reason(e["task_id"], f"効果状態 {e['status']} の照合が必要です")

    verified_summaries: dict[str, dict] = {}
    for plan in plans:
        task_id = plan["task_id"]
        task = by_id.get(task_id)
        if task is None or task["state"] != "done":
            continue
        summary, reason = _verify_done_task(root, plan, snap)
        if reason:
            add_reason(task_id, reason)
            continue
        verified_summaries[task_id] = summary

    # CL-02: 回答済みの確認工程も、回答の証拠を「今」再照合する。台帳上の done と
    # 旧版フラグだけで後続を解放しない。失効したら照合待ちにし、子工程と現行成果への
    # 掲載を止める（有効な証拠が戻れば、新しい質問を作らずそのまま解放される）。
    specs = _review_specs(plans)
    for task in tasks:
        if task["state"] != "done" or not _is_step_review(task):
            continue
        payload = task["payload"]
        spec = specs.get((payload.get("goal_id"), payload.get("step_id")))
        if spec is None or not _request_matches(task, spec):
            continue  # 現在の確認工程ではない（廃止・置換済みの履歴）
        problem = _answer_evidence_problem(root, task, snap)
        if problem:
            add_reason(task["task_id"], f"回答の証拠を再検証できません: {problem}")

    needs_reconcile_tasks = sorted(reconcile_reasons.keys())
    return {
        "by_id": by_id,
        "reconcile_reasons": reconcile_reasons,
        "needs_reconcile_tasks": needs_reconcile_tasks,
        "needs_reconcile": len(needs_reconcile_tasks),
        "verified_summaries": verified_summaries,
        "legacy_unverified_ids": legacy_unverified_ids,
        "stale_dispatching_tasks": {
            e["task_id"] for e in effects
            if e["status"] == "dispatching"
            and not dispatching_is_alive(e, leases, taken_at)
        },
    }


def _dependency_problem(dep_id: str, by_id: dict[str, dict],
                        reconcile_reasons: dict[str, list[str]],
                        legacy_unverified_ids: set[str],
                        plans_by_task_id: dict[str, dict] | None,
                        _seen: frozenset = frozenset()) -> str | None:
    """依存先1件（比較工程または確認依頼）が「現在有効」でない理由。

    実行側・dry-run・status・朝報・ダッシュボードが共通で使う、唯一の
    有効性判定（C1）。自身の完了・検証に加え、祖先すべてを再帰的に確認する。
    戻り値は「依存工程 X {戻り値}」の形で使う文末（有効なら None）。
    """
    if dep_id in _seen:
        return "が循環依存です"
    seen = _seen | {dep_id}
    dep_plan = (plans_by_task_id or {}).get(dep_id)
    if dep_plan is not None and dep_plan["error"]:
        return "の入力が不正です"
    dep_task = by_id.get(dep_id)
    if dep_task is None or dep_task["state"] != "done":
        return "が未完了です"
    if dep_id in legacy_unverified_ids or dep_task.get("legacy_unverified"):
        return "が旧版未再検証です"
    if dep_id in reconcile_reasons:
        return "が照合待ちです"
    if dep_plan is not None:
        parents = list(zip(dep_plan.get("dep_steps", []),
                           dep_plan.get("dep_task_ids", [])))
    else:  # 確認依頼: 台帳に記録された全親
        parents = [((plans_by_task_id or {}).get(pid, {}).get("step", {})
                    .get("step_id", pid), pid)
                   for pid in dep_task.get("depends_on", [])]
    for parent_step, parent_id in parents:
        inner = _dependency_problem(
            parent_id, by_id, reconcile_reasons, legacy_unverified_ids,
            plans_by_task_id, seen)
        if inner:
            return f"の現在の親が無効です（依存工程 {parent_step} {inner}）"
    return None


def _dependency_blocker(plan: dict, by_id: dict[str, dict],
                        reconcile_reasons: dict[str, list[str]],
                        legacy_unverified_ids: set[str],
                        plans_by_task_id: dict[str, dict] | None = None
                        ) -> str | None:
    """依存工程（祖先すべてを含む）が現在有効でなければ理由を返す。"""
    for dep_step, dep_id in zip(plan.get("dep_steps", []),
                                plan.get("dep_task_ids", [])):
        problem = _dependency_problem(
            dep_id, by_id, reconcile_reasons, legacy_unverified_ids,
            plans_by_task_id)
        if problem:
            return f"依存工程 {dep_step} {problem}"
    return None


def _plan_current_reason(plan: dict, by_id: dict[str, dict],
                         reconcile_reasons: dict[str, list[str]],
                         legacy_unverified_ids: set[str],
                         plans_by_task_id: dict[str, dict]) -> str | None:
    """この工程の完了結果が「現在の成果」でない理由（現在の成果なら None）。"""
    task_id = plan["task_id"]
    task = by_id.get(task_id)
    if plan["error"]:
        return f"入力が不正です: {plan['error']}"
    if task is None or task["state"] != "done":
        return "未完了です"
    if task_id in legacy_unverified_ids or task.get("legacy_unverified"):
        return "旧版未再検証です"
    if task_id in reconcile_reasons:
        return "照合待ちです: " + " / ".join(reconcile_reasons[task_id])
    return _dependency_blocker(plan, by_id, reconcile_reasons,
                               legacy_unverified_ids, plans_by_task_id)


def _resolve_effective(plans: list[dict], by_id: dict[str, dict],
                       reconcile_reasons: dict[str, list[str]],
                       legacy_unverified_ids: set[str]) -> dict[str, dict]:
    """全工程の「現在有効か」を1か所で解決する（C1/C2/C5の共通土台）。"""
    pbt = {p["task_id"]: p for p in plans}
    out: dict[str, dict] = {}
    for plan in plans:
        reason = _plan_current_reason(
            plan, by_id, reconcile_reasons, legacy_unverified_ids, pbt)
        out[plan["task_id"]] = {"current": reason is None, "reason": reason}
    return out


def _was_auto_superseded(ledger: Ledger, task_id: str) -> bool:
    """直近の task_transition (-> held) が superseded_by による自動保留か。"""
    events = ledger.list_events(task_id=task_id, limit=10000)
    for ev in reversed(events):
        if ev.get("type") == "task_transition":
            payload = ev.get("payload") or {}
            if payload.get("to") == "held":
                detail = payload.get("detail") or {}
                return bool(isinstance(detail, dict) and detail.get("superseded_by"))
            return False
    return False


def _is_step_review(task: Mapping) -> bool:
    """目標設定の user_review 工程から作られた依頼か（手動作成と区別する）。"""
    payload = task.get("payload") or {}
    if payload.get("origin") == "goals_step":
        return True
    if "origin" in payload:
        return False
    return payload.get("handler") == "user_review" \
        and bool(payload.get("goal_id")) and bool(payload.get("step_id"))


def _resolve_review_id(base: str, by_id: Mapping, goal_id: str,
                       step_id: str, question: str, parents: list[str]) -> str:
    """Resolve once per plan, preserving legacy base IDs for unchanged requests."""
    qhash = hashlib.sha256(question.encode("utf-8")).hexdigest()[:8]
    parent_variant = f"{base}:{qhash}:{_digest12(parents)[:8]}"
    for candidate in (base, f"{base}:{qhash}", parent_variant):
        row = by_id.get(candidate)
        if row is None:
            return candidate
        payload = row["payload"]
        if (_is_step_review(row) and payload.get("goal_id") == goal_id
                and payload.get("step_id") == step_id
                and payload.get("question") == question
                and sorted(row.get("depends_on") or []) == sorted(parents)):
            return candidate
    raise LocalLoopError(f"確認依頼IDの対応を確認できません: {base}", 3,
                         code="task_identity_collision")


def _request_matches(task: Mapping, spec: Mapping) -> bool:
    """依頼が、現在の確認工程（質問と親集合）と同一内容か。"""
    return (task["payload"].get("question") == spec["question"]
            and sorted(task.get("depends_on") or [])
            == sorted(spec["parent_task_ids"]))


def _parents_not_current(spec: Mapping, effective: Mapping[str, dict]
                         ) -> str | None:
    for parent in spec["parents"]:
        eff = effective.get(parent["task_id"])
        if eff is None or not eff["current"]:
            return (f"親工程 {parent['step']['step_id']} が現在有効では"
                    f"ありません（{(eff or {}).get('reason') or '不明'}）")
    return None


def _classify_requests(tasks: list[dict], plans: list[dict],
                       effective: Mapping[str, dict]) -> dict:
    """要判断の依頼を「現在要求中」と、そうでないものに分ける（C2/C5）。

    台帳は変更しない（履歴・回答は消さない）。分類は目標設定と現在の親の
    有効性から毎回導く。read-only の status と run で同じ結果になる。
      current    : 現在聞くべき依頼（手動作成の独立依頼を含む）
      suspended  : 工程は現行だが、いずれかの親が今は有効でない
      superseded : 質問・親集合・入力版が変わり、別の依頼に置き換わった
      retired    : 目標設定から確認工程が外れた（履歴として残る。再追加で復帰）
    """
    specs = _review_specs(plans)
    out: dict[str, list] = {"current": [], "suspended": [],
                            "superseded": [], "retired": []}
    for t in tasks:
        waiting = t["state"] in _WAITING_STATES
        if not _is_step_review(t):
            if waiting:
                out["current"].append((t, ""))
            continue
        payload = t["payload"]
        spec = specs.get((payload.get("goal_id"), payload.get("step_id")))
        if spec is None:
            out["retired"].append((t, "目標設定から確認工程が外れています"))
            continue
        if not waiting:
            continue
        if not _request_matches(t, spec):
            out["superseded"].append(
                (t, "質問・親・入力版が変わり、別の依頼に置き換わっています"))
            continue
        reason = _parents_not_current(spec, effective)
        if reason:
            out["suspended"].append((t, reason))
        else:
            out["current"].append((t, ""))
    return out


def _request_summary(classified: dict) -> tuple[dict, list[dict]]:
    """status / ダッシュボード用の件数と一覧。"""
    non_current = []
    for kind in ("suspended", "superseded", "retired"):
        for t, reason in classified[kind]:
            non_current.append({
                "task_id": t["task_id"], "status": kind,
                "state": t["state"], "answered": t["state"] == "done",
                "title": t["title"],
                "question": t["payload"].get("question", ""),
                "reason": reason})
    counts = {
        "current": len(classified["current"]),
        "suspended": len(classified["suspended"]),
        "superseded": len(classified["superseded"]),
        "retired": len(classified["retired"]),
        "retired_unanswered": sum(
            1 for t, _ in classified["retired"]
            if t["state"] in _WAITING_STATES),
    }
    return counts, non_current


def _ensure_single_review(ledger: Ledger, spec: dict,
                          experiment_ids: list[str]) -> str:
    goal = spec["goal"]
    step_id = spec["step_id"]
    question = spec["question"]
    parents = spec["parents"]
    parent_ids = list(spec["parent_task_ids"])
    qhash = hashlib.sha256(question.encode("utf-8")).hexdigest()[:8]
    review_id = spec["review_id"]  # Same ID as every dependent in this plan.
    existing = ledger.find_task(review_id)
    if existing is not None and not (
            _is_step_review(existing)
            and existing["payload"].get("goal_id") == goal["goal_id"]
            and existing["payload"].get("step_id") == step_id
            and _request_matches(existing, spec)):
        raise LocalLoopError(f"確認依頼IDの対応が変わりました: {review_id}", 3)

    if existing is None:
        parent_rows = [{"step_id": p["step"]["step_id"],
                        "task_id": p["task_id"],
                        "input_version": p["input_version"]} for p in parents]
        ledger.create_task(
            review_id,
            f"{goal.get('title', goal['goal_id'])} の確認",
            spec["domain"], state="blocked-user-fact",
            depends_on=parent_ids,
            payload={"goal_id": goal["goal_id"],
                     "step_id": step_id,
                     "handler": "user_review",
                     "origin": "goals_step",
                     "input_version": (
                         parents[0]["input_version"] if len(parents) == 1
                         else hashlib.sha256("\n".join(sorted(
                             p["input_version"] for p in parents)).encode()
                         ).hexdigest()),
                     "parents": parent_rows,
                     "parent_task_ids": parent_ids,
                     "question": question,
                     "question_hash": qhash,
                     "experiment_id": experiment_ids[0] if experiment_ids
                     else None,
                     "experiment_ids": experiment_ids})
    elif existing["state"] == "held" \
            and _was_auto_superseded(ledger, review_id):
        # 入力が元の版へ戻り、同じ未回答の質問が自動保留されていた場合は復帰する。
        # (held -> ready -> blocked-user-fact の許可遷移を使用。回答済み done は開かない)
        ledger.transition(review_id, "ready",
                          payload={"restored_from_superseded": True})
        ledger.transition(review_id, "blocked-user-fact",
                          payload={"superseded_by": ""})

    # 古い入力版・別質問・別の親集合への未回答依頼だけを保留へ移す
    # （回答済み done は触らない）。
    for task in ledger.list_tasks():
        payload = task["payload"]
        if task["task_id"] != review_id \
                and _is_step_review(task) \
                and payload.get("goal_id") == goal["goal_id"] \
                and payload.get("step_id") == step_id \
                and task["state"] == "blocked-user-fact":
            ledger.transition(task["task_id"], "held",
                              payload={"superseded_by": review_id})
    return review_id


def _ensure_reviews(ledger: Ledger, plan: dict, *,
                    plans_by_task_id: dict[str, dict] | None = None,
                    reconcile_reasons: dict[str, list[str]] | None = None
                    ) -> list[str]:
    """この工程を親に持つ確認工程のうち、全親が現在有効なものだけ依頼を作る。

    呼び出し元は、この plan が現在有効（完了・検証済み・祖先も有効）であることを
    確認済み。他の親は、実行側と同じ有効性判定で確認する（C2）。
    """
    pbt = plans_by_task_id or {plan["task_id"]: plan}
    rr = reconcile_reasons or {}
    all_tasks = {t["task_id"]: t for t in ledger.list_tasks()}
    legacy_ids = {tid for tid, t in all_tasks.items()
                  if t.get("legacy_unverified")}
    ids: list[str] = []
    for spec in plan.get("reviews", []):
        if any(p["task_id"] != plan["task_id"] and _plan_current_reason(
                p, all_tasks, rr, legacy_ids, pbt) is not None
                for p in spec["parents"]):
            continue
        experiment_ids = [str((p["data"] or {}).get("experiment_id"))
                          for p in spec["parents"] if p["data"]]
        ids.append(_ensure_single_review(ledger, spec, experiment_ids))
    return ids


def _migrate_legacy_verification(root: Path, plan: dict, summary: dict) -> bool:
    """旧spec_hashの検証票を、証明済みの場合だけ新しい識別へ書き換える（C3）。

    呼び出し側は _artifact_state が valid（＝並べ替えだけの同値性を証明済み）
    を返した後にだけ使う。移行前の値は migrated_from_spec_hash に残す。
    """
    path = root / summary.get("verification_ref", "")
    try:
        rec = json.loads(path.read_text(encoding="utf-8"),
                         parse_constant=_reject_constant)
    except (OSError, ValueError):
        return False
    if not isinstance(rec, dict) or rec.get("spec_hash") == plan["spec_hash"]:
        return False
    rec["migrated_from_spec_hash"] = rec.get("spec_hash")
    rec["spec_hash"] = plan["spec_hash"]
    _atomic_write(path, _json_bytes(rec))
    return True


def _process_plan(root: Path, ledger: Ledger, runner: TwoPhaseRunner,
                  plan: dict, disabled: dict,
                  *, plans_by_task_id: dict[str, dict] | None = None,
                  reconcile_reasons: dict[str, list[str]] | None = None) -> dict:
    goal = plan["goal"]
    base = {"goal_id": goal["goal_id"], "task_id": plan["task_id"],
            "input_version": plan["input_version"]}
    if reconcile_reasons is None:
        reconcile_reasons = {}
    if disabled["all"] or plan["domain"] in disabled["domains"]:
        return base | {"outcome": "disabled", "executed": False,
                       "reason": disabled["reason"] or "停止中"}
    task = ledger.find_task(plan["task_id"])
    if plan["error"]:
        if task is None:
            task = ledger.create_task(
                plan["task_id"], f"{goal.get('title', goal['goal_id'])} 比較",
                plan["domain"], state="ready",
                depends_on=list(plan.get("dep_task_ids", [])),
                payload={"goal_id": goal["goal_id"],
                         "step_id": plan["step"]["step_id"],
                         "handler": "experiment_compare",
                         "input_ref": plan["step"]["input_ref"],
                         "input_version": plan["input_version"],
                         "error": plan["error"]})
        if task["state"] in ("ready", "running", "scheduled"):
            if task["state"] == "scheduled":
                ledger.transition(plan["task_id"], "ready")
                task = ledger.get_task(plan["task_id"])
            if task["state"] == "ready":
                ledger.transition(plan["task_id"], "running")
            ledger.transition(plan["task_id"], "failed",
                              payload={"error": plan["error"],
                                       "resume": "入力を直すと新しい入力版として"
                                                 "処理します"})
        return base | {"outcome": "invalid_input", "executed": False,
                       "reason": plan["error"]}
    # 依存工程の解決は今回の親タスクIDに対して行う (R02)。
    # 過去の子タスクを再利用する経路でも、今回の親との対応と完了検証を確認する。
    all_tasks_by_id = {t["task_id"]: t for t in ledger.list_tasks()}
    legacy_ids = {tid for tid, t in all_tasks_by_id.items()
                  if t.get("legacy_unverified")}
    blocker = _dependency_blocker(
        plan, all_tasks_by_id, reconcile_reasons, legacy_ids,
        plans_by_task_id=plans_by_task_id)
    if blocker:
        return base | {"outcome": "waiting_dependency", "executed": False,
                       "reason": blocker}
    if task is None:
        task = ledger.create_task(
            plan["task_id"], f"{goal.get('title', goal['goal_id'])} 比較",
            plan["domain"], state="ready",
            depends_on=list(plan.get("dep_task_ids", [])),
            payload={"goal_id": goal["goal_id"],
                     "step_id": plan["step"]["step_id"],
                     "handler": "experiment_compare",
                     "input_ref": plan["step"]["input_ref"],
                     "input_version": plan["input_version"],
                     "spec_hash": plan["spec_hash"],
                     "experiment_id": plan["data"]["experiment_id"]})
    if task["state"] == "done":
        eff = runner.get_effect(plan["task_id"], _effect_input(plan))
        eff_res = eff.get("result") if eff and isinstance(eff.get("result"), dict) else {}
        ver_ref = eff_res.get("verification_ref") if isinstance(eff_res, dict) else None
        pinned = ledger.latest_run_pin(plan["task_id"])
        exp_run_id = pinned["run_id"] if pinned else None
        exp_attempt_no = int(pinned["attempt_no"]) if pinned else (
            int(eff["attempts"]) if eff and eff.get("attempts") else None)
        if task.get("legacy_unverified") and pinned is None:
            # 対象の実行・試行が固定されていない旧版完了は、対応を確認できない
            # ので旗を外さない (専用の再検証手続きは pin の完全一致が必須)。
            return base | {"outcome": "needs_reconcile", "executed": False,
                           "reason": "旧版で完了した成果物の対象実行が"
                                     "固定されていないため再検証できません"}
        state, summary = _artifact_state(
            root, plan, verification_ref=ver_ref,
            run_id=exp_run_id, attempt_no=exp_attempt_no)
        if state != "valid" or summary is None:
            return base | {"outcome": "needs_reconcile", "executed": False,
                           "reason": _reconcile_reason_for_state(state)}
        if task.get("legacy_unverified"):
            # 旧版で完了した操作は、成果物の実体を再検証できたときだけ旗を外す
            # (再実行しない。検証できなければ旗を残し、依存を解放しない。P0-07)。
            comparison_path, _ = _artifact_paths(root, plan)
            item = {"path": str(comparison_path), "kind": "json",
                    "verified": True, "sha256": summary["sha256"],
                    "size": summary["bytes"], "task_id": plan["task_id"],
                    "input_version": pinned["input_version"],
                    "spec_hash": pinned["spec_hash"],
                    "run_id": pinned["run_id"],
                    "attempt_no": pinned["attempt_no"]}
            try:
                ledger.reverify_legacy_done(
                    plan["task_id"], [item], run_id=pinned["run_id"],
                    attempt_no=int(pinned["attempt_no"]),
                    input_version=pinned["input_version"],
                    spec_hash=pinned["spec_hash"])
            except KernelError:
                return base | {"outcome": "needs_reconcile", "executed": False,
                               "reason": "旧版で完了した成果物を再検証できません"}
        migrated = _migrate_legacy_verification(root, plan, summary)
        review_ids = _ensure_reviews(
            ledger, plan, plans_by_task_id=plans_by_task_id,
            reconcile_reasons=reconcile_reasons)
        return base | {"outcome": "already_done", "executed": False,
                       "migrated_spec_hash": migrated,
                       "review_task_id": review_ids[0] if review_ids else None,
                       "review_task_ids": review_ids,
                       "summary": summary}
    effect = runner.get_effect(plan["task_id"], _effect_input(plan))
    if task["state"] in ("failed", "held"):
        if effect and int(effect.get("attempts", 0)) >= MAX_ATTEMPTS:
            return base | {"outcome": "failed", "executed": False,
                           "reason": f"試行上限 {MAX_ATTEMPTS} 回に達しました"}
        ledger.transition(plan["task_id"], "ready")
        task = ledger.get_task(plan["task_id"])
    if task["state"] == "scheduled":
        ledger.transition(plan["task_id"], "ready")
        task = ledger.get_task(plan["task_id"])
    if task["state"] == "ready":
        ledger.transition(plan["task_id"], "running")
    elif task["state"] != "running":
        return base | {"outcome": "waiting", "executed": False,
                       "reason": f"状態 {task['state']} のため実行しません"}

    # 完了条件は実行開始 (intent 確定) と同じトランザクションで固定する
    # (P0-06)。試行番号は共通ランナーの試行数から確定する。
    prior = runner.get_effect(plan["task_id"], _effect_input(plan))
    attempt_no = 1 if prior is None else (
        int(prior["attempts"]) + 1 if prior["status"] == "failed"
        else int(prior["attempts"]))
    pin_spec = _pin_spec(root, plan)
    run_id = pin_spec["run_id"]
    try:
        lease = ledger.acquire_lease(
            plan["task_id"], f"local-loop-{uuid.uuid4().hex[:8]}", 600)
    except LeaseRejected as exc:
        return base | {"outcome": "needs_reconcile", "executed": False,
                       "reason": str(exc)}
    executed = False
    try:
        def effect_fn():
            nonlocal executed
            executed = True
            cur_eff = runner.get_effect(plan["task_id"], _effect_input(plan))
            cur_attempt = int((cur_eff or {}).get("attempts") or attempt_no)
            return _write_artifact(
                root, plan, run_id=run_id, attempt_no=cur_attempt)

        # PRE-C01: 実際に実行する関数そのものを組み込み処理として登録する。
        # 工程名だけの登録では local_only 実行・未適用照合を許可しない。
        runner.register_local_builtin("run", effect_fn)

        result = runner.run(plan["task_id"], _effect_input(plan), effect_fn,
                            lease=lease, stop_domain=plan["domain"],
                            skill=str((plan.get("step") or {}).get("skill") or ""),
                            spec_hash=plan["spec_hash"],
                            local_only=True, pin=pin_spec)
        if result["status"] in ("confirmed", "duplicate_confirmed", "unknown",
                                "needs_reconcile", "attempts_exhausted") \
                and result.get("attempts"):
            attempt_no = int(result["attempts"])
        if result["status"] == "needs_reconcile":
            eff_res = result.get("result") if isinstance(result.get("result"), dict) else {}
            ver_ref = eff_res.get("verification_ref") if isinstance(eff_res, dict) else None
            state, summary = _artifact_state(
                root, plan, verification_ref=ver_ref,
                run_id=run_id, attempt_no=attempt_no)
            if state == "verification_missing":
                # 比較成果物は検証済みで検証記録だけ欠落している場合、
                # 固定済み実行情報と一致するときだけ比較を再実行せず再構成する。
                pinned = ledger.latest_run_pin(plan["task_id"])
                if pinned is not None and (
                        pinned["run_id"], pinned["attempt_no"],
                        pinned["input_version"], pinned["spec_hash"],
                        pinned["required"]) == (
                        pin_spec["run_id"], attempt_no,
                        pin_spec["input_version"], pin_spec["spec_hash"],
                        ledger._normalize_pin(
                            pin_spec["run_id"], attempt_no,
                            pin_spec["input_version"], pin_spec["spec_hash"],
                            pin_spec["required"])[0]):
                    state, summary = _reconstruct_verification(
                        root, plan, run_id=run_id, attempt_no=attempt_no)
            if state == "valid" and summary is not None:
                result = runner.reconcile(
                    plan["task_id"], _effect_input(plan),
                    lambda: (True, summary), lease=lease)
            elif state == "absent":
                # ローカル成果物が無い＝未適用が確定。
                # ローカル実験専用: scope=local の操作だけ、成果物不在を
                # 未適用の証明として扱う。外部操作へ流用しない (P0-01)。
                prior_eff = runner.get_effect(plan["task_id"], _effect_input(plan))
                proof = NotApplied.for_effect(
                    "local_artifact_absent", "experiment_compare",
                    prior_eff or {})
                rec = runner.reconcile(
                    plan["task_id"], _effect_input(plan),
                    lambda: proof, lease=lease)
                if not rec.get("reconciled") or rec.get("status") != "failed":
                    return base | {"outcome": "needs_reconcile",
                                   "executed": executed,
                                   "reason": rec.get("reason")
                                             or "照合で未適用が確定しませんでした"}
                # 照合成功を確認してから、上限内なら新しい固定条件で再試行する。
                if int(rec.get("attempts") or 0) >= MAX_ATTEMPTS:
                    result = rec | {"status": "attempts_exhausted",
                                    "executed": False}
                else:
                    result = runner.run(plan["task_id"], _effect_input(plan),
                                        effect_fn, lease=lease,
                                        stop_domain=plan["domain"],
                                        skill=str((plan.get("step") or {}).get("skill") or ""),
                                        spec_hash=plan["spec_hash"],
                                        local_only=True, pin=pin_spec)
                    if result.get("attempts"):
                        attempt_no = int(result["attempts"])
            else:
                return base | {"outcome": "needs_reconcile",
                               "executed": executed,
                               "reason": _reconcile_reason_for_state(state)}
        if result["status"] in ("confirmed", "duplicate_confirmed"):
            eff_res = result.get("result") if isinstance(result.get("result"), dict) else {}
            ver_ref = eff_res.get("verification_ref") if isinstance(eff_res, dict) else None
            state, summary = _artifact_state(
                root, plan, verification_ref=ver_ref,
                run_id=run_id, attempt_no=attempt_no)
            if state != "valid" or summary is None:
                return base | {"outcome": "needs_reconcile",
                               "executed": executed,
                               "reason": _reconcile_reason_for_state(state)}
            comparison_path, _ = _artifact_paths(root, plan, attempt_no=attempt_no)
            # 完了条件は実行開始 (intent 確定) と同じトランザクションで固定済み
            # でなければならない。実行結果の取得後に初めて固定する経路は
            # 持たない (P0-06)。固定が無い・実行時と違うなら照合手続きへ回す。
            pinned = ledger.latest_run_pin(plan["task_id"])
            if pinned is None or (
                    pinned["run_id"], pinned["attempt_no"],
                    pinned["input_version"], pinned["spec_hash"],
                    pinned["required"]) != (
                    pin_spec["run_id"], attempt_no, pin_spec["input_version"],
                    pin_spec["spec_hash"],
                    ledger._normalize_pin(
                        pin_spec["run_id"], attempt_no,
                        pin_spec["input_version"], pin_spec["spec_hash"],
                        pin_spec["required"])[0]):
                return base | {"outcome": "needs_reconcile",
                               "executed": executed,
                               "reason": "実行開始時に固定された完了条件が"
                                         "ありません。通常の自動完了にせず"
                                         "照合してください"}
            ledger.transition(
                plan["task_id"], "done", lease=lease,
                evidence=[{"path": str(comparison_path), "kind": "json",
                           "verified": True, "sha256": summary["sha256"],
                           "size": summary["bytes"],
                           "task_id": plan["task_id"],
                           "run_id": run_id, "attempt_no": attempt_no,
                           "input_version": plan["input_version"],
                           "spec_hash": plan["spec_hash"]}])
            review_ids = _ensure_reviews(
                ledger, plan, plans_by_task_id=plans_by_task_id,
                reconcile_reasons=reconcile_reasons)
            return base | {"outcome": "done", "executed": executed,
                           "review_task_id": review_ids[0] if review_ids else None,
                           "review_task_ids": review_ids,
                           "summary": summary}
        if result["status"] == "attempts_exhausted":
            # 未適用が確定し試行上限に達したので running のまま残さず failed へ。
            cur_task = ledger.get_task(plan["task_id"])
            if cur_task["state"] == "running":
                ledger.transition(
                    plan["task_id"], "failed", lease=lease,
                    payload={"error": f"試行上限 {MAX_ATTEMPTS} 回に達しました",
                             "reason_code": "attempts_exhausted"})
            return base | {"outcome": "attempts_exhausted", "executed": executed,
                           "reason": f"試行上限 {MAX_ATTEMPTS} 回に達しました"}
        if result["status"] == "unknown":
            return base | {"outcome": "needs_reconcile", "executed": executed,
                           "reason": "実行結果が成否不明です。再実行せず"
                                     "成果物と照合してください"}
        return base | {"outcome": result["status"], "executed": executed,
                       "reason": result.get("reason", "")}
    finally:
        try:
            ledger.release_lease(lease)
        except LeaseRejected:
            pass


def _write_if_changed(path: Path, data: bytes) -> bool:
    if path.exists() and path.read_bytes() == data:
        return False
    _atomic_write(path, data)
    return True


# 表示の直前に成果物・検証記録が変わっていないかを確かめる回数 (CL-01)
_DISPLAY_CONFIRM_ATTEMPTS = 3
# 夜間成果として数える対象時間帯。これより前に検証された有効な成果は
# 「過去の有効成果」とし、毎回その夜の新成果として数えない (CL-04)
NIGHT_WINDOW_SECONDS = 24 * 3600


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _generate_reports(root: Path, cfg: DomainConfig, disabled: dict,
                      *, plans: list[dict] | None = None,
                      now: float | None = None) -> list[str]:
    """朝報・夜報・JSON・HTML を、検証した同一内容から作って置換する。

    1. 台帳の1回の読取と成果物の再検証から、表示するすべてを作る。
    2. 置換の直前に、表示に使った成果物・検証記録を再確認する。変わっていたら
       最初からやり直し、安定しなければ照合待ちにして成果として出さない (CL-01)。
    """
    forced: dict[str, str] = {}
    use_plans = plans
    for attempt in range(_DISPLAY_CONFIRM_ATTEMPTS + 1):
        final = attempt == _DISPLAY_CONFIRM_ATTEMPTS
        snap = _ledger_snapshot(root)
        if use_plans is None:
            use_plans = _plans(root, _load_goals(root), tasks=snap["tasks"])
        inspected = _inspect_runtime_state(root, use_plans, snap)
        for tid, reason in forced.items():
            inspected["verified_summaries"].pop(tid, None)
            reasons = inspected["reconcile_reasons"].setdefault(tid, [])
            if reason not in reasons:
                reasons.append(reason)
        files, shown = _build_report_files(
            root, cfg, disabled, use_plans, snap, inspected, now)
        if final:
            break
        changed = _display_inputs_changed(root, use_plans, snap, shown)
        if not changed:
            break
        # 表示の直前に変わった。次回は最新の入力から作り直す
        use_plans = None
        if attempt == _DISPLAY_CONFIRM_ATTEMPTS - 1:
            forced = {tid: "表示の直前に成果物・検証記録が変わり、安定しませんでした"
                      for tid in changed}
    from agent_large.ui.atomic import publish_set
    # 表示ファイル一式は、作業用に生成・検証してから置換する。途中失敗で
    # 新旧の版が混在しない (R10)。変更のないファイルは触らない。
    changed_files = publish_set(_paths(root)["reports"], files,
                                only_if_changed=True)
    return [f"private/reports/{name}" for name in changed_files]


def _display_inputs_changed(root: Path, plans: list[dict], snap: dict,
                            shown: dict[str, dict]) -> list[str]:
    """表示に使った検証済みの成果が、今も同じ内容で検証を通るか。変わった工程のID。"""
    by_id = {p["task_id"]: p for p in plans}
    changed = []
    for task_id, summary in shown.items():
        plan = by_id.get(task_id)
        if plan is None:
            continue
        again, reason = _verify_done_task(root, plan, snap)
        if reason or again != summary:
            changed.append(task_id)
    return changed


def _build_report_files(root: Path, cfg: DomainConfig, disabled: dict,
                        plans: list[dict], snap: dict, inspected: dict,
                        now: float | None) -> tuple[dict, dict]:
    """(ファイル名→内容, 表示に使った検証済み要約) を作る。ファイルには書かない。"""
    now = float(time.time() if now is None else now)
    tasks = snap["tasks"]
    by_id = inspected["by_id"]
    # 照合待ち・有効性・要判断の分類は、ここで確定した1つの状態から導く。
    # 以降、表示のために照合状態を書き換えない (CL-01/CL-03)。
    reconcile_reasons = inspected["reconcile_reasons"]
    needs_reconcile_tasks = sorted(reconcile_reasons.keys())
    verified_summaries = inspected["verified_summaries"]
    stale_dispatching_tasks = inspected["stale_dispatching_tasks"]
    legacy_ids = inspected["legacy_unverified_ids"]
    effective = _resolve_effective(plans, by_id, reconcile_reasons, legacy_ids)
    classified = _classify_requests(tasks, plans, effective)
    request_counts, non_current_requests = _request_summary(classified)
    live_review_ids = {r["review_id"] for r in _review_specs(plans).values()
                       if not _parents_not_current(r, effective)}
    comparison_ids = {p["task_id"] for p in plans}

    def is_live(t: dict) -> bool:
        # Unresolved effects and in-flight work must never be hidden as history.
        tid = t["task_id"]
        if tid in reconcile_reasons or t["state"] == "running":
            return True
        if _is_step_review(t):
            return tid in live_review_ids
        payload = t["payload"]
        version = payload.get("input_version")
        if (payload.get("handler") == "experiment_compare"
                and payload.get("origin") in (None, "goals_step")
                and isinstance(version, str) and version
                and tid == f"{payload.get('goal_id')}:{payload.get('step_id')}:{version[:12]}"):
            return tid in comparison_ids
        return True  # Independent/manual tasks do not belong to the goals graph.

    live_tasks = [t for t in tasks if is_live(t)]
    # 台帳上は完了でも、再検証を通っていない（照合待ち・旧版未再検証）完了は
    # 現在有効な完了に数えない (CL-03)。
    items = [TaskItem(
        t["task_id"], t["domain"] or "dev", t["title"], t["state"],
        current=not (t["state"] == "done" and (
            t["task_id"] in reconcile_reasons
            or t["task_id"] in legacy_ids)))
        for t in live_tasks]
    plan_by_id = {p["task_id"]: p for p in plans}
    approvals = []
    for t, _ in classified["current"]:
        payload = t["payload"]
        kind = "user_fact" if t["state"] == "blocked-user-fact" else "gate"
        targets = list(t.get("depends_on") or []) or [t["task_id"]]
        approvals.append(ApprovalCard(
            approval_id=f"task:{t['task_id']}:{kind}",
            domain=t["domain"] or "dev", title=t["title"],
            # 表示（質問・対象・種別）と承認が束縛する内容は同じ payload から出す (CL-08)
            payload={"task_id": t["task_id"], "state": t["state"],
                     "decision_kind": kind,
                     "goal_id": payload.get("goal_id", ""),
                     "step_id": payload.get("step_id", ""),
                     "question": payload.get("question", ""),
                     "target_ids": targets},
            risk=("要回答" if kind == "user_fact" else "要承認"),
            kind=kind, task_id=t["task_id"]))
    reconcile_items = []
    for tid in needs_reconcile_tasks:
        row = by_id.get(tid)
        reconcile_items.append({
            "task_id": tid,
            "domain": (row or {}).get("domain") or "dev",
            "title": (row or {}).get("title") or tid,
            "reasons": list(reconcile_reasons.get(tid) or ["要照合"])})

    # 夜間成果・報告: 今回の入力版に対応する検証済み成果だけを選ぶ (R01/R03/R04)。
    # 表示に使う文面は、検証した同じ内容から作った行 (summary["line"]) だけ (CL-01)。
    # 実行側と同じ有効性判定（祖先すべて）で現在の親が無効な工程は現行成果にせず、
    # 「以前の結果」として理由つきで別欄に示す (C1)。
    window_start, window_end = now - NIGHT_WINDOW_SECONDS, now
    night_results = []
    summaries = []
    previous_results: list[dict] = []
    earlier_results: list[dict] = []
    shown: dict[str, dict] = {}
    for plan in plans:
        task_id = plan["task_id"]
        task = by_id.get(task_id)
        if task is None or task["state"] != "done":
            continue
        if task_id in reconcile_reasons or task_id not in verified_summaries:
            continue
        summary = verified_summaries[task_id]
        shown[task_id] = summary
        eff = effective[task_id]
        if not eff["current"]:
            previous_results.append({
                "task_id": task_id,
                "domain": task["domain"] or "dev",
                "title": f"実験 {summary.get('experiment_id')} の以前の結果",
                "status": "not_current",
                "reason": eff["reason"],
                "artifact_ref": summary.get("artifact_ref"),
                "note": "以前の版・当時の親で得た結果です。現在の親が無効なため"
                        "現行成果ではありません。"})
            continue
        done_at = float(task["updated_at"])
        if not (window_start <= done_at <= window_end):
            # 有効な成果だが、今回の対象時間帯より前に検証されたもの。毎回その夜の
            # 新しい成果として数えない (CL-04)。
            earlier_results.append({
                "task_id": task_id,
                "title": f"実験 {summary.get('experiment_id')} の比較",
                "verified_at": _iso_utc(done_at),
                "artifact_ref": summary.get("artifact_ref")})
            continue
        summaries.append((task, summary, summary["line"]))
        night_results.append(NightResult(
            domain=task["domain"] or "dev",
            title=f"実験 {summary.get('experiment_id')} の比較",
            summary=summary["line"], evidence_count=1,
            verified_at=_iso_utc(done_at),
            outcome_id=f"{task_id}#{str(summary.get('sha256'))[:12]}",
            reference=str(summary.get("artifact_ref")),
            input_version=plan["input_version"],
            window_start=_iso_utc(window_start),
            window_end=_iso_utc(window_end)))

    running_loops = [{"loop_id": t["task_id"], "domain": t["domain"],
                      "title": t["title"], "state": "running"}
                     for t in tasks
                     if t["state"] == "running"
                     and t["task_id"] not in stale_dispatching_tasks]
    disabled_domains = list(DOMAIN_IDS) if disabled["all"] \
        else disabled["domains"]
    dashboard = build_dashboard(
        tasks=items, approvals=approvals, night_results=night_results,
        running_loops=running_loops, disabled_domains=disabled_domains,
        reconcile_items=reconcile_items, earlier_results=earlier_results)
    # 設定ラベルを表示へ反映する。
    for tab in dashboard["tabs"]:
        tab["label"] = cfg.label(tab["domain"])
    for entry in dashboard["overview"]["disabled_domains"]:
        entry["label"] = cfg.label(entry["domain"])
    for entry in dashboard["overview"]["night_results"]:
        entry["domain_label"] = cfg.label(entry["domain"])
    dashboard["revision"] = snap["revision"]
    dashboard["domain_labels"] = dict(cfg.labels)
    dashboard["needs_reconcile"] = len(needs_reconcile_tasks)
    dashboard["needs_reconcile_tasks"] = needs_reconcile_tasks
    # 現行成果ではない過去の結果と、現在要求中でない確認依頼は別欄で示す。
    dashboard["previous_results"] = previous_results
    dashboard["review_requests"] = request_counts
    dashboard["non_current_requests"] = non_current_requests

    waiting = [t for t, _ in classified["current"]]
    failed = [t for t in live_tasks if t["state"] == "failed"]

    def digest(kind: str) -> str:
        lines = [f"# {'朝報' if kind == 'morning' else '夜報'}", ""]
        if disabled["all"] or disabled["domains"]:
            lines += [f"停止中: {disabled['reason'] or '停止設定により自動実行しません'}",
                      f"停止範囲: {'全体' if disabled['all'] else ', '.join(disabled['domains'])}",
                      ""]
        if needs_reconcile_tasks:
            lines.append(
                f"照合待ち: {len(needs_reconcile_tasks)}件"
                "（再実行せず成果物と照合してください）")
            for tid in needs_reconcile_tasks:
                reason_text = " / ".join(reconcile_reasons.get(tid) or ["要照合"])
                lines.append(f"- {tid}: {reason_text}")
            lines.append("")
        if summaries:
            for task, summary, line in summaries:
                lines += [line, "",
                          f"成果物: {summary.get('artifact_ref')} と検証記録 "
                          f"{summary.get('verification_ref')} を保存しました。"
                          "外部への提出は0件です。", ""]
        elif earlier_results:
            lines += ["今回の対象時間帯に新しく検証された成果はありません"
                      "（過去の有効成果は下記）。", ""]
        else:
            lines += ["検証済みの成果はまだありません（未測定）。", ""]
        if earlier_results:
            lines.append("過去の有効成果（今回の成果として数えません）:")
            for item in earlier_results:
                lines.append(f"- {item['title']}（検証 {item['verified_at']}）")
            lines.append("")
        if previous_results:
            lines.append("現行成果ではない以前の結果（成果として扱いません）:")
            for item in previous_results:
                lines.append(f"- {item['title']}: {item['reason']}")
            lines.append("")
        if waiting:
            lines.append("確認してほしいこと:")
            for t in waiting:
                question = t["payload"].get("question") or t["title"]
                lines.append(f"- [{cfg.label(t['domain'] or 'dev')}] {question}")
            lines.append("")
        else:
            lines += ["要判断はありません。", ""]
        parked = [n for n in non_current_requests
                  if n["status"] in ("suspended", "retired")
                  and n["state"] in _WAITING_STATES]
        if parked:
            lines.append(
                f"現在は聞かない確認依頼: {len(parked)}件"
                "（廃止または親が無効のため保留。履歴は台帳に残っています）")
            for n in parked:
                lines.append(f"- {n['task_id']}（{n['status']}）")
            lines.append("")
        if failed:
            lines.append("失敗・入力不備:")
            for t in failed:
                lines.append(f"- {t['title']}: "
                             f"{t['payload'].get('error', '理由は台帳を確認')}")
            lines.append("")
        if not tasks:
            lines += ["待機中です（実行可能な工程はありません）。", ""]
        return "\n".join(lines).rstrip() + "\n"

    files = {
        "dashboard.html": render_html(dashboard).encode("utf-8"),
        "dashboard.json": _json_bytes(dashboard),
        "digest-morning.md": digest("morning").encode("utf-8"),
        "digest-evening.md": digest("evening").encode("utf-8"),
    }
    return files, shown


def _compute_exit(outcomes: list[dict], *, disabled: dict,
                  needs_reconcile: int) -> tuple[int, list[str]]:
    """終了コードと個別理由。優先順: 3 (停止・照合待ち) > 2 (入力不正) > 1 (実行・検証失敗) > 0。"""
    reasons: list[str] = []
    code = 0
    if any(o.get("outcome") in ("failed", "attempts_exhausted") for o in outcomes):
        reasons.append("execution_failed")
        code = max(code, 1)
    if any(o.get("outcome") == "invalid_input" for o in outcomes):
        reasons.append("invalid_input")
        code = max(code, 2)
    if disabled.get("all") or any(
            o.get("outcome") in ("disabled", "stopped") for o in outcomes):
        reasons.append("disabled")
        code = 3
    if needs_reconcile or any(
            o.get("outcome") == "needs_reconcile" for o in outcomes):
        reasons.append("needs_reconcile")
        code = 3
    return code, reasons


def run_once(root: str | Path, dry_run: bool = False,
             max_steps: int = 10, time_limit_seconds: float = 300.0
             ) -> tuple[dict, int]:
    """1回の起動で実行可能な工程を上限まで処理して終了する。"""
    root = Path(root)
    _require_initialized(root)
    cfg = _load_config(root)
    goals = _load_goals(root)
    disabled = _load_disabled(root)
    if dry_run:
        snap = _ledger_snapshot(root)
        plans = _plans(root, goals, tasks=snap["tasks"])
        inspected = _inspect_runtime_state(root, plans, snap)
        by_id = inspected["by_id"]
        reconcile_reasons = inspected["reconcile_reasons"]
        legacy_ids = inspected["legacy_unverified_ids"]
        plans_by_task_id = {p["task_id"]: p for p in plans}
        planned = []
        preview_outcomes = []
        for plan in plans:
            task = by_id.get(plan["task_id"])
            reason = plan["error"] or ""
            if disabled["all"] or plan["domain"] in disabled["domains"]:
                action = "disabled"
                reason = disabled["reason"] or "停止中"
            elif plan["error"]:
                action = "invalid_input"
            elif plan["task_id"] in reconcile_reasons:
                action = "needs_reconcile"
                reason = " / ".join(reconcile_reasons[plan["task_id"]])
            elif (blocker := _dependency_blocker(
                    plan, by_id, reconcile_reasons, legacy_ids,
                    plans_by_task_id=plans_by_task_id)):
                action = "waiting_dependency"
                reason = blocker
            elif task and task["state"] == "done":
                action = "already_done"
            elif task and task["state"] in ("blocked-gate",
                                             "blocked-user-fact", "held"):
                action = "waiting"
            else:
                action = "would_compare"
            planned.append({
                "goal_id": plan["goal"]["goal_id"],
                "task_id": plan["task_id"], "action": action,
                "input_version": plan["input_version"],
                "reason": reason,
                "needs_approval": False,
            })
            preview_outcomes.append({"outcome": action})
        preview_code, exit_reasons = _compute_exit(
            preview_outcomes, disabled=disabled,
            needs_reconcile=inspected["needs_reconcile"])
        return {"root": str(root), "dry_run": True, "planned": planned,
                "needs_reconcile": inspected["needs_reconcile"],
                "needs_reconcile_tasks": inspected["needs_reconcile_tasks"],
                "exit_reasons": exit_reasons,
                "disabled": disabled,
                "revision": snap["revision"]}, preview_code
    schema = schema_version_of(_paths(root)["ledger"])
    if schema < SCHEMA_VERSION:
        raise LocalLoopError(
            "台帳が旧スキーマです。閲覧・実行では自動移行しません。"
            f"先に python3 -m agent_large migrate --root {root} を"
            "実行してください", 3)
    started = time.monotonic()
    outcomes: list[dict] = []
    executed = 0
    with _run_lock(root):
        # ロック取得後に再読込する（並行起動の後発は完了済みを見る）。
        cfg = _load_config(root)
        goals = _load_goals(root)
        disabled = _load_disabled(root)
        snap = _ledger_snapshot(root)
        plans = _plans(root, goals, tasks=snap["tasks"])
        plans_by_task_id = {p["task_id"]: p for p in plans}
        reconcile_reasons = dict(
            _inspect_runtime_state(root, plans, snap)["reconcile_reasons"])
        ledger = Ledger(str(_paths(root)["ledger"]))
        runner = TwoPhaseRunner(
            ledger, killswitch=KillSwitch(_paths(root)["disabled"].parent),
            max_attempts=MAX_ATTEMPTS)
        # ローカル実験の成果物書込み関数は _process_plan が実関数を
        # register_local_builtin で登録する (PRE-C01)。
        for plan in plans:
            if executed >= max_steps:
                outcomes.append({"goal_id": plan["goal"]["goal_id"],
                                 "task_id": plan["task_id"],
                                 "outcome": "deferred_max_steps",
                                 "executed": False})
                continue
            if time.monotonic() - started > time_limit_seconds:
                outcomes.append({"goal_id": plan["goal"]["goal_id"],
                                 "task_id": plan["task_id"],
                                 "outcome": "deferred_time_limit",
                                 "executed": False})
                continue
            outcome = _process_plan(
                root, ledger, runner, plan, disabled,
                plans_by_task_id=plans_by_task_id,
                reconcile_reasons=reconcile_reasons)
            if outcome["outcome"] == "needs_reconcile":
                reconcile_reasons.setdefault(plan["task_id"], []).append(
                    outcome.get("reason") or "要照合")
            elif outcome["outcome"] in ("done", "already_done"):
                reconcile_reasons.pop(plan["task_id"], None)
            executed += bool(outcome.get("executed"))
            outcomes.append(outcome)
        written = _generate_reports(root, cfg, disabled, plans=plans)
    status_result, _ = status(root)
    exit_code, exit_reasons = _compute_exit(
        outcomes, disabled=disabled,
        needs_reconcile=status_result["needs_reconcile"])
    result = {
        "root": str(root),
        "dry_run": False,
        "executed": executed,
        "outcomes": outcomes,
        "reports_written": written,
        "revision": status_result["revision"],
        "done": status_result["done"],
        "waiting_for_user": status_result["waiting_for_user"],
        "needs_reconcile": status_result["needs_reconcile"],
        "needs_reconcile_tasks": status_result["needs_reconcile_tasks"],
        "exit_reasons": exit_reasons,
        "disabled": disabled,
        "external_submissions": 0,
    }
    return result, exit_code
