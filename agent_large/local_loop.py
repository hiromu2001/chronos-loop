"""ローカル実験の比較と朝報（レビュー第6節）＋初回導入（R14/R15）。

入力済みの実験結果JSONを1件、観測→計画→実行→検証→記録→報告まで
ローカルで通す。学習ジョブ投入・外部提出・外部AI依頼・通知送信はしない
（external_send=false / production_activation=false を維持）。

終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
2=入力・設定不正（未初期化含む）、3=停止中または照合が必要で進めない。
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

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


class InputInvalid(LocalLoopError):
    def __init__(self, message: str):
        super().__init__(message, exit_code=1)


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
            if handler == "experiment_compare":
                if not isinstance(step.get("input_ref"), str) \
                        or not step["input_ref"]:
                    raise LocalLoopError(
                        f"step {goal_id}:{step_id} には input_ref が必要です", 2)
                folds = step.get("expected_fold_ids")
                if folds is not None and (
                        not isinstance(folds, list) or not folds
                        or len(set(map(str, folds))) != len(folds)):
                    raise LocalLoopError("expected_fold_ids は重複のない配列であること", 2)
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
    version = contract_input_version(data)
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
                    or not math.isfinite(v):
                raise InputInvalid(f"fold {fold['id']} の {key} は有限の数値であること")
    if expected_fold_ids is not None and set(map(str, expected_fold_ids)) != set(ids):
        raise InputInvalid(
            f"fold集合が期待と違います: 期待 {sorted(map(str, expected_fold_ids))} / "
            f"実際 {sorted(ids)}（欠落・混在を確定しません）")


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


def _fmt(value: float) -> str:
    return f"{value:.3f}" if abs(value) < 100 else f"{value:.6g}"


def _summary_line(result: Mapping) -> str:
    return (f"実験 {result['experiment_id']} の比較が完了しました。"
            f"{result['fold_count']}分割の平均{str(result['metric']).upper()}は"
            f"{_fmt(result['baseline_mean'])}から{_fmt(result['candidate_mean'])}"
            f"（差 {_fmt(result['delta'])}、{result['wins']}勝{result['losses']}敗）。"
            f"{result['worst_fold']['id']}では{_fmt(abs(result['worst_fold']['delta']))}"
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
            legacy_unverified = 0
            if "legacy_task_flags" in tables:
                legacy_unverified = conn.execute(
                    "SELECT COUNT(*) FROM legacy_task_flags "
                    "WHERE flag='legacy_unverified'").fetchone()[0]
            if "schema_meta" in tables and "evidence_records" in tables:
                # 旗が個別に欠落していても、検証済みの証拠を持たない完了は
                # 未再検証に数える (Astra第5回 C-5)。旗付きとの重複は除く。
                legacy_unverified = conn.execute(
                    "SELECT COUNT(*) FROM tasks t WHERE t.state='done' AND ("
                    " EXISTS (SELECT 1 FROM legacy_task_flags f WHERE "
                    "  f.task_id=t.task_id AND f.flag='legacy_unverified') "
                    " OR NOT EXISTS (SELECT 1 FROM evidence_records v WHERE "
                    "  v.task_id=t.task_id AND v.verdict='verified'))"
                ).fetchone()[0] if "legacy_task_flags" in tables else \
                    conn.execute(
                        "SELECT COUNT(*) FROM tasks t WHERE t.state='done' "
                        "AND NOT EXISTS (SELECT 1 FROM evidence_records v "
                        "WHERE v.task_id=t.task_id AND v.verdict='verified')"
                    ).fetchone()[0]
            return {"tasks": tasks, "effects": effects, "leases": leases,
                    "taken_at": float(time.time()),
                    "revision": int(revision),
                    "legacy_unverified": int(legacy_unverified)}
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
    tasks, effects = snap["tasks"], snap["effects"]
    by_state: dict[str, int] = {}
    for t in tasks:
        by_state[t["state"]] = by_state.get(t["state"], 0) + 1
    # 実行中 (タスクが running の dispatching) は照合待ちに含めない。
    # 実行中と回復待ちを二重に数えない (R11)。
    # 共通判定 dispatching_is_alive (資源・世代・期限・取得時刻の一致) を使い、
    # 失効・世代不一致の dispatching は照合待ちにする (run と同じ。R11)。
    from agent_large.ui.live import dispatching_is_alive
    leases = snap.get("leases") or {}
    taken_at = float(snap.get("taken_at", 0.0))
    needs_reconcile = [
        e for e in effects
        if e["status"] in ("intent", "unknown")
        or (e["status"] == "dispatching"
            and not dispatching_is_alive(e, leases, taken_at))]
    waiting = [t for t in tasks
               if t["state"] in ("blocked-gate", "blocked-user-fact")]
    done_times = [t["updated_at"] for t in tasks if t["state"] == "done"]
    confirmed_times = [e["updated_at"] for e in effects
                       if e["status"] == "confirmed"]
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
        "done": by_state.get("done", 0),
        "waiting_for_user": len(waiting),
        "waiting_breakdown": {
            "blocked-gate": by_state.get("blocked-gate", 0),
            "blocked-user-fact": by_state.get("blocked-user-fact", 0)},
        "needs_reconcile": len(needs_reconcile),
        "needs_reconcile_tasks": sorted({e["task_id"] for e in needs_reconcile}),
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
    exit_code = 3 if (disabled["all"] or needs_reconcile) else 0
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


def _plans(root: Path, goals: list[dict]) -> list[dict]:
    plans = []
    for goal in goals:
        domain = canonical_domain_id(str(goal["domain"]))
        steps = {s["step_id"]: s for s in goal["steps"]}
        for step in goal["steps"]:
            if step["handler"] != "experiment_compare":
                continue
            data, version, error = _read_experiment(root, step)
            review_step = next(
                (s for s in goal["steps"]
                 if s["handler"] == "user_review"
                 and step["step_id"] in s.get("depends_on", [])), None)
            spec = {"handler": step["handler"],
                    "expected_fold_ids": step.get("expected_fold_ids"),
                    "aggregation": "mean_of_fold_scores"}
            plans.append({
                "goal": goal, "step": step, "domain": domain,
                "data": data, "input_version": version, "error": error,
                "spec_hash": contract_spec_hash(spec),
                "task_id": f"{goal['goal_id']}:{step['step_id']}:{version[:12]}",
                "review_step": review_step,
                "review_task_id": (
                    f"{goal['goal_id']}:{review_step['step_id']}:{version[:12]}"
                    if review_step else None),
                "steps": steps,
            })
    return plans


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


def _artifact_paths(root: Path, plan: dict) -> tuple[Path, Path]:
    exp = _safe_segment(str((plan["data"] or {}).get("experiment_id", "unknown")))
    directory = _paths(root)["artifacts"] / exp / plan["input_version"][:16]
    return directory / "comparison.json", directory / "verification.json"


def _expected_comparison(plan: dict) -> dict:
    return compare_experiment(plan["data"], plan["input_version"])


def _artifact_state(root: Path, plan: dict) -> tuple[str, dict | None]:
    """('valid'|'absent'|'invalid', summary) 。照合の根拠にする。"""
    comparison_path, verification_path = _artifact_paths(root, plan)
    if not comparison_path.exists():
        return "absent", None
    try:
        actual = json.loads(comparison_path.read_text(encoding="utf-8"),
                            parse_constant=_reject_constant)
        expected = _expected_comparison(plan)
        if actual != expected:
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
        summary = {
            "experiment_id": expected["experiment_id"],
            "artifact_ref": str(comparison_path.relative_to(root)),
            "verification_ref": str(verification_path.relative_to(root)),
            "baseline_mean": expected["baseline_mean"],
            "candidate_mean": expected["candidate_mean"],
            "delta": expected["delta"],
            "wins": expected["wins"], "losses": expected["losses"],
            "sha256": ev.sha256, "bytes": ev.size,
        }
        return "valid", summary
    except (OSError, ValueError):
        return "invalid", None


def _write_artifact(root: Path, plan: dict) -> dict:
    comparison_path, verification_path = _artifact_paths(root, plan)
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
    ev = result.evidences[0]
    _atomic_write(verification_path, _json_bytes({
        "verdict": result.verdict,
        "record_hash": result.record_hash,
        "task_id": plan["task_id"],
        "input_version": plan["input_version"],
        "spec_hash": plan["spec_hash"],
        "artifact_ref": str(comparison_path.relative_to(root)),
        "sha256": ev.sha256, "bytes": ev.size,
        "verifier_version": "evidence-verifier-1",
    }))
    state, summary = _artifact_state(root, plan)
    if state != "valid" or summary is None:
        raise RuntimeError("保存した成果物を再検証できませんでした")
    return summary


def _ensure_review(ledger: Ledger, plan: dict, summary: dict) -> str | None:
    review_step = plan["review_step"]
    if review_step is None:
        return None
    goal = plan["goal"]
    review_id = plan["review_task_id"]
    if ledger.find_task(review_id) is None:
        ledger.create_task(
            review_id,
            f"{goal.get('title', goal['goal_id'])} の確認",
            plan["domain"], state="blocked-user-fact",
            depends_on=[plan["task_id"]],
            payload={"goal_id": goal["goal_id"],
                     "step_id": review_step["step_id"],
                     "handler": "user_review",
                     "input_version": plan["input_version"],
                     "question": review_step.get(
                         "question",
                         "比較結果を確認して次の進め方を決めてください"),
                     "experiment_id": summary.get("experiment_id")})
    # 古い入力版への判断依頼を新しい結果へ流用しない（保留へ移す）。
    for task in ledger.list_tasks():
        payload = task["payload"]
        if task["task_id"] != review_id \
                and payload.get("goal_id") == goal["goal_id"] \
                and payload.get("step_id") == review_step["step_id"] \
                and task["state"] == "blocked-user-fact":
            ledger.transition(task["task_id"], "held",
                              payload={"superseded_by": review_id})
    return review_id



def _process_plan(root: Path, ledger: Ledger, runner: TwoPhaseRunner,
                  plan: dict, disabled: dict) -> dict:
    goal = plan["goal"]
    base = {"goal_id": goal["goal_id"], "task_id": plan["task_id"],
            "input_version": plan["input_version"]}
    if disabled["all"] or plan["domain"] in disabled["domains"]:
        return base | {"outcome": "disabled", "executed": False,
                       "reason": disabled["reason"] or "停止中"}
    task = ledger.find_task(plan["task_id"])
    if plan["error"]:
        if task is None:
            task = ledger.create_task(
                plan["task_id"], f"{goal.get('title', goal['goal_id'])} 比較",
                plan["domain"], state="ready",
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
    if task is None:
        task = ledger.create_task(
            plan["task_id"], f"{goal.get('title', goal['goal_id'])} 比較",
            plan["domain"], state="ready",
            payload={"goal_id": goal["goal_id"],
                     "step_id": plan["step"]["step_id"],
                     "handler": "experiment_compare",
                     "input_ref": plan["step"]["input_ref"],
                     "input_version": plan["input_version"],
                     "spec_hash": plan["spec_hash"],
                     "experiment_id": plan["data"]["experiment_id"]})
    if task["state"] == "done":
        state, summary = _artifact_state(root, plan)
        if state != "valid" or summary is None:
            return base | {"outcome": "needs_reconcile", "executed": False,
                           "reason": "完了済みですが成果物を再検証できません"}
        if task.get("legacy_unverified"):
            # 旧版で完了した操作は、成果物の実体を再検証できたときだけ旗を外す
            # (再実行しない。検証できなければ旗を残し、依存を解放しない。P0-07)。
            comparison_path, _ = _artifact_paths(root, plan)
            item = {"path": str(comparison_path), "kind": "json",
                    "verified": True, "sha256": summary["sha256"],
                    "size": summary["bytes"], "task_id": plan["task_id"],
                    "input_version": plan["input_version"],
                    "spec_hash": plan["spec_hash"]}
            pinned = ledger.latest_run_pin(plan["task_id"])
            if pinned is None:
                # 対象の実行・試行が固定されていない旧版完了は、対応を確認できない
                # ので旗を外さない (専用の再検証手続きは pin の完全一致が必須)。
                return base | {"outcome": "needs_reconcile", "executed": False,
                               "reason": "旧版で完了した成果物の対象実行が"
                                         "固定されていないため再検証できません"}
            item["run_id"] = pinned["run_id"]
            item["attempt_no"] = pinned["attempt_no"]
            item["input_version"] = pinned["input_version"]
            item["spec_hash"] = pinned["spec_hash"]
            try:
                ledger.reverify_legacy_done(
                    plan["task_id"], [item], run_id=pinned["run_id"],
                    attempt_no=int(pinned["attempt_no"]),
                    input_version=pinned["input_version"],
                    spec_hash=pinned["spec_hash"])
            except KernelError:
                return base | {"outcome": "needs_reconcile", "executed": False,
                               "reason": "旧版で完了した成果物を再検証できません"}
        review_id = _ensure_review(ledger, plan, summary)
        return base | {"outcome": "already_done", "executed": False,
                       "review_task_id": review_id, "summary": summary}
    # 依存工程が終わっていなければ実行しない。旧版未再検証の done では解放しない (P0-07)。
    for dep in plan["step"].get("depends_on", []):
        dep_id = f"{goal['goal_id']}:{dep}:{plan['input_version'][:12]}"
        dep_task = ledger.find_task(dep_id)
        if dep_task is None or dep_task["state"] != "done" \
                or dep_task.get("legacy_unverified"):
            return base | {"outcome": "waiting_dependency", "executed": False,
                           "reason": f"依存工程 {dep} が未完了です"}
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
            return _write_artifact(root, plan)

        # PRE-C01: 実際に実行する関数そのものを組み込み処理として登録する。
        # 工程名だけの登録では local_only 実行・未適用照合を許可しない。
        runner.register_local_builtin("run", effect_fn)

        result = runner.run(plan["task_id"], _effect_input(plan), effect_fn,
                            lease=lease, stop_domain=plan["domain"],
                            skill=str((plan.get("step") or {}).get("skill") or ""),
                            spec_hash=plan["spec_hash"],
                            local_only=True, pin=pin_spec)
        if result["status"] in ("confirmed", "duplicate_confirmed", "unknown",
                                "needs_reconcile") and result.get("attempts"):
            attempt_no = int(result["attempts"])
        if result["status"] == "needs_reconcile":
            state, summary = _artifact_state(root, plan)
            if state == "valid" and summary is not None:
                result = runner.reconcile(
                    plan["task_id"], _effect_input(plan),
                    lambda: (True, summary), lease=lease)
            elif state == "absent":
                # ローカル成果物が無い＝未適用が確定。再試行は1回だけ。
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
                # 照合成功を確認してから、次の試行を新しい固定条件で開始する。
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
                               "reason": "成果物が期待と一致しません。"
                                         "再実行せず照合してください"}
        if result["status"] in ("confirmed", "duplicate_confirmed"):
            state, summary = _artifact_state(root, plan)
            if state != "valid" or summary is None:
                return base | {"outcome": "needs_reconcile",
                               "executed": executed,
                               "reason": "確定済みですが成果物を検証できません"}
            comparison_path, _ = _artifact_paths(root, plan)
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
            review_id = _ensure_review(ledger, plan, summary)
            return base | {"outcome": "done", "executed": executed,
                           "review_task_id": review_id, "summary": summary}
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


def _generate_reports(root: Path, cfg: DomainConfig, disabled: dict) -> list[str]:
    snap = _ledger_snapshot(root)
    tasks, effects = snap["tasks"], snap["effects"]
    items = [TaskItem(t["task_id"], t["domain"] or "dev", t["title"],
                      t["state"]) for t in tasks]
    approvals = [
        ApprovalCard(
            approval_id=f"task:{t['task_id']}",
            domain=t["domain"] or "dev", title=t["title"],
            payload={"task_id": t["task_id"], "state": t["state"],
                     "question": t["payload"].get("question", "")},
            risk=("要回答" if t["state"] == "blocked-user-fact" else "要承認"))
        for t in tasks if t["state"] in ("blocked-gate", "blocked-user-fact")]
    # 夜間成果: 目標ごとに最新の完了比較だけを数える（再描画で増えない）。
    latest: dict[str, tuple[float, dict, dict]] = {}
    effect_by_task = {e["task_id"]: e for e in effects
                      if e["status"] == "confirmed" and e["result"]}
    for t in tasks:
        if t["state"] != "done" \
                or t["payload"].get("handler") != "experiment_compare":
            continue
        effect = effect_by_task.get(t["task_id"])
        if not effect:
            continue
        goal_id = t["payload"].get("goal_id", t["task_id"])
        if goal_id not in latest or t["updated_at"] > latest[goal_id][0]:
            latest[goal_id] = (t["updated_at"], t, effect["result"])
    night_results = []
    summaries = []
    unreadable_results: list[str] = []
    for goal_id in sorted(latest):
        _, task, summary = latest[goal_id]
        comparison_path = root / summary.get("artifact_ref", "")
        try:
            result = json.loads(comparison_path.read_text(encoding="utf-8"))
            line = _summary_line(result)
        except (OSError, ValueError, KeyError):
            # 成果物を読めないときは完了として見せない (R11)。読めない旨を
            # 載せ、成果数・夜間成果には数えない。
            unreadable_results.append(
                f"実験 {summary.get('experiment_id')} の成果物を読めません。"
                "完了扱いにせず確認してください。")
            continue
        summaries.append((task, summary, line))
        night_results.append(NightResult(
            domain=task["domain"] or "dev",
            title=f"実験 {summary.get('experiment_id')} の比較",
            summary=line, evidence_count=1))
    from agent_large.ui.live import dispatching_is_alive
    leases = snap.get("leases") or {}
    taken_at = float(snap.get("taken_at", 0.0))
    # ui/live.py と同じ共通判定: 期限切れ・世代不一致の dispatching 効果は
    # 実行中ではなく回復待ちへ一本化する (R11)。
    stale_dispatching_tasks = {
        e["task_id"] for e in effects
        if e["status"] == "dispatching"
        and not dispatching_is_alive(e, leases, taken_at)
    }
    running_loops = [{"loop_id": t["task_id"], "domain": t["domain"],
                      "title": t["title"], "state": "running"}
                     for t in tasks
                     if t["state"] == "running"
                     and t["task_id"] not in stale_dispatching_tasks]
    disabled_domains = list(DOMAIN_IDS) if disabled["all"] \
        else disabled["domains"]
    dashboard = build_dashboard(
        tasks=items, approvals=approvals, night_results=night_results,
        running_loops=running_loops, disabled_domains=disabled_domains)
    # 設定ラベルを表示へ反映する。
    for tab in dashboard["tabs"]:
        tab["label"] = cfg.label(tab["domain"])
    for entry in dashboard["overview"]["disabled_domains"]:
        entry["label"] = cfg.label(entry["domain"])
    for entry in dashboard["overview"]["night_results"]:
        entry["domain_label"] = cfg.label(entry["domain"])
    dashboard["revision"] = snap["revision"]
    dashboard["domain_labels"] = dict(cfg.labels)

    needs_reconcile = [
        e for e in effects
        if e["status"] in ("intent", "unknown")
        or (e["status"] == "dispatching"
            and not dispatching_is_alive(e, leases, taken_at))]
    waiting = [t for t in tasks
               if t["state"] in ("blocked-gate", "blocked-user-fact")]
    failed = [t for t in tasks if t["state"] == "failed"]

    def digest(kind: str) -> str:
        lines = [f"# {'朝報' if kind == 'morning' else '夜報'}", ""]
        if disabled["all"] or disabled["domains"]:
            lines += [f"停止中: {disabled['reason'] or '停止設定により自動実行しません'}",
                      f"停止範囲: {'全体' if disabled['all'] else ', '.join(disabled['domains'])}",
                      ""]
        if needs_reconcile:
            lines += [f"照合待ち: {len(needs_reconcile)}件"
                      "（再実行せず成果物と照合してください）", ""]
        for text in unreadable_results:
            lines += [text, ""]
        if summaries:
            for task, summary, line in summaries:
                lines += [line, "",
                          f"成果物: {summary.get('artifact_ref')} と検証記録 "
                          f"{summary.get('verification_ref')} を保存しました。"
                          "外部への提出は0件です。", ""]
        else:
            lines += ["検証済みの成果はまだありません（未測定）。", ""]
        if waiting:
            lines.append("確認してほしいこと:")
            for t in waiting:
                question = t["payload"].get("question") or t["title"]
                lines.append(f"- [{cfg.label(t['domain'] or 'dev')}] {question}")
            lines.append("")
        else:
            lines += ["要判断はありません。", ""]
        if failed:
            lines.append("失敗・入力不備:")
            for t in failed:
                lines.append(f"- {t['title']}: "
                             f"{t['payload'].get('error', '理由は台帳を確認')}")
            lines.append("")
        if not tasks:
            lines += ["待機中です（実行可能な工程はありません）。", ""]
        return "\n".join(lines).rstrip() + "\n"

    reports_dir = _paths(root)["reports"]
    files = {
        "dashboard.html": render_html(dashboard).encode("utf-8"),
        "dashboard.json": _json_bytes(dashboard),
        "digest-morning.md": digest("morning").encode("utf-8"),
        "digest-evening.md": digest("evening").encode("utf-8"),
    }
    # 表示ファイル一式は、作業用に生成・検証してから置換する。途中失敗で
    # 新旧の版が混在しない (R10)。変更のないファイルは触らない。
    from agent_large.ui.atomic import publish_set
    changed = publish_set(reports_dir, files, only_if_changed=True)
    return [f"private/reports/{name}" for name in changed]


def run_once(root: str | Path, dry_run: bool = False,
             max_steps: int = 10, time_limit_seconds: float = 300.0
             ) -> tuple[dict, int]:
    """1回の起動で実行可能な工程を上限まで処理して終了する。"""
    root = Path(root)
    _require_initialized(root)
    cfg = _load_config(root)
    goals = _load_goals(root)
    disabled = _load_disabled(root)
    plans = _plans(root, goals)
    if dry_run:
        snap = _ledger_snapshot(root)
        by_id = {t["task_id"]: t for t in snap["tasks"]}
        planned = []
        for plan in plans:
            task = by_id.get(plan["task_id"])
            if disabled["all"] or plan["domain"] in disabled["domains"]:
                action = "disabled"
            elif plan["error"]:
                action = "invalid_input"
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
                "reason": plan["error"] or "",
                "needs_approval": False,
            })
        return {"root": str(root), "dry_run": True, "planned": planned,
                "disabled": disabled,
                "revision": snap["revision"]}, \
            (3 if disabled["all"] else 0)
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
        plans = _plans(root, goals)
        ledger = Ledger(str(_paths(root)["ledger"]))
        runner = TwoPhaseRunner(
            ledger, killswitch=KillSwitch(_paths(root)["disabled"].parent))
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
            outcome = _process_plan(root, ledger, runner, plan, disabled)
            executed += bool(outcome.get("executed"))
            outcomes.append(outcome)
        written = _generate_reports(root, cfg, disabled)
    status_result, _ = status(root)
    exit_code = 0
    if any(o["outcome"] in ("invalid_input", "failed", "attempts_exhausted")
           for o in outcomes):
        exit_code = 1
    if any(o["outcome"] in ("needs_reconcile", "disabled", "stopped")
           for o in outcomes) or status_result["needs_reconcile"]:
        exit_code = 3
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
        "disabled": disabled,
        "external_submissions": 0,
    }
    return result, exit_code
