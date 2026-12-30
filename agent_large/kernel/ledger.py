"""KRN-01 統合状態台帳 + KRN-02 世代リース排他。

Chronos-Loop R01-R04: effects は試行(attempts)・版(version)・実行権限世代(epoch)
で条件付き更新し、done は実ファイル証拠を検証した running からの遷移だけに限る。

SQLite WAL を単一正本とし、全状態遷移をハッシュ連鎖イベントへ追記する。
work-queue.md は台帳からの決定的投影（事前レビュー修正B: 二重書き期間の一致検査に使う）。
旧世代（epoch不一致・失効・トークン不一致）の書き込みは拒否し、変更0を守る
（拒否経路ではイベントも書かない）。

Public Core: 個人情報・認証情報・機微な行データ・制限付き配布データ を含めない。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_large.contracts.types import TASK_STATES, Event, canonical, sha256_hex

GENESIS_HASH = "0" * 64

# 許可される状態遷移。done は終端（証拠なし完了・完了の巻き戻しを防ぐ）。
TRANSITIONS = {
    "ready": {"running", "scheduled", "blocked-judge", "blocked-limit",
              "blocked-gate", "blocked-user-fact", "held", "failed"},
    "running": {"ready", "done", "failed", "held", "blocked-judge",
                "blocked-limit", "blocked-gate", "blocked-user-fact"},
    "scheduled": {"ready", "held", "failed"},
    "blocked-judge": {"ready", "scheduled", "held", "failed"},
    "blocked-limit": {"ready", "scheduled", "held", "failed"},
    "blocked-gate": {"ready", "scheduled", "held", "failed"},
    "blocked-user-fact": {"ready", "scheduled", "held", "failed"},
    "held": {"ready", "scheduled", "failed"},
    "failed": {"ready", "held"},
    "done": set(),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    depends_on TEXT NOT NULL DEFAULT '[]',
    deadline REAL,
    expected_value REAL NOT NULL DEFAULT 1.0,
    burden_reduction REAL NOT NULL DEFAULT 1.0,
    cost REAL NOT NULL DEFAULT 1.0,
    payload TEXT NOT NULL DEFAULT '{}',
    evidence_spec TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    ts REAL NOT NULL,
    component TEXT NOT NULL,
    type TEXT NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    epoch INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS leases (
    resource_id TEXT PRIMARY KEY,
    worker_id TEXT NOT NULL DEFAULT '',
    epoch INTEGER NOT NULL DEFAULT 0,
    token TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS effects (
    effect_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    input_version TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    epoch INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 0,
    domain TEXT NOT NULL DEFAULT '',
    step TEXT NOT NULL DEFAULT '',
    spec_hash TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    operation TEXT NOT NULL DEFAULT '',
    occurrence_id TEXT NOT NULL DEFAULT '',
    protocol INTEGER NOT NULL DEFAULT 1,
    lease_resource TEXT NOT NULL DEFAULT '',
    locality TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS effect_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    effect_key TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    status TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0,
    lease_resource TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS effect_history_no_update
BEFORE UPDATE ON effect_history
BEGIN SELECT RAISE(ABORT, 'effect_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS effect_history_no_delete
BEFORE DELETE ON effect_history
BEGIN SELECT RAISE(ABORT, 'effect_history is append-only'); END;
CREATE TABLE IF NOT EXISTS ledger_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_pins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    input_version TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    required TEXT NOT NULL,
    created_at REAL NOT NULL,
    effect_key TEXT NOT NULL DEFAULT '',
    UNIQUE (task_id, run_id, attempt_no)
);
CREATE TABLE IF NOT EXISTS evidence_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    attempt_no INTEGER NOT NULL DEFAULT 0,
    input_version TEXT NOT NULL DEFAULT '',
    spec_hash TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'file',
    artifact_ref TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    verifier_version TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT 'verified',
    created_at REAL NOT NULL,
    event_seq INTEGER NOT NULL DEFAULT 0
);
"""

# 旧DB移行で追加する列 (protocol=1 は旧方式: intent でも送信済みの可能性がある)
_EFFECT_COLUMNS = {
    "version": "INTEGER NOT NULL DEFAULT 0",
    "domain": "TEXT NOT NULL DEFAULT ''",
    "step": "TEXT NOT NULL DEFAULT ''",
    "spec_hash": "TEXT NOT NULL DEFAULT ''",
    "scope": "TEXT NOT NULL DEFAULT ''",
    "target": "TEXT NOT NULL DEFAULT ''",
    "operation": "TEXT NOT NULL DEFAULT ''",
    "occurrence_id": "TEXT NOT NULL DEFAULT ''",
    "protocol": "INTEGER NOT NULL DEFAULT 1",
    "lease_resource": "TEXT NOT NULL DEFAULT ''",
    "locality": "TEXT NOT NULL DEFAULT ''",
}


class KernelError(Exception):
    """核ループ共通エラー。"""


class TaskNotFound(KernelError):
    pass


class DuplicateTask(KernelError):
    pass


class InvalidTransition(KernelError):
    pass


class EvidenceRequired(KernelError):
    """証拠なし完了の試み（終了コード0だけで完了にしない）。"""


class LeaseRejected(KernelError):
    """リース競合・失効・トークン不一致。拒否時は変更0。"""


class StaleEpochError(LeaseRejected):
    """旧世代ワーカーの遅延書き込み（fencing）。"""


class _AllTasks(set):
    """すべてのタスクを含むとみなす集合 (旗の表を読めないときの安全側)。"""

    def __contains__(self, item) -> bool:  # noqa: D105
        return True


@dataclass(frozen=True)
class Lease:
    resource_id: str
    worker_id: str
    epoch: int
    token: str
    expires_at: float


def _check_jsonable(obj, what: str) -> None:
    try:
        canonical(obj)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} はJSON化可能でなければならない: {exc}") from exc


_EVIDENCE_KINDS = ("file", "text", "json", "csv")


def _evidence_items(evidence) -> list:
    """証拠入力を list[dict] へ正規化する。文字列・真偽値の緩い解釈はしない。"""
    if evidence is None:
        raise EvidenceRequired("done には証拠が必須（証拠なし完了禁止）")
    if isinstance(evidence, dict) or hasattr(evidence, "__dataclass_fields__"):
        evidence = [evidence]
    if not isinstance(evidence, (list, tuple)) or not evidence:
        raise EvidenceRequired("証拠は1件以上の list でなければならない")
    items = []
    for ev in evidence:
        if hasattr(ev, "__dataclass_fields__"):
            ev = {k: getattr(ev, k) for k in ev.__dataclass_fields__}
        if not isinstance(ev, dict):
            raise EvidenceRequired(f"証拠はdict/Evidenceであること: {ev!r}")
        items.append(dict(ev))
    return items


def _norm_rel(path, root: Path) -> str:
    """root 配下の相対パス (posix) へ正規化する。root 外・.. は拒否。"""
    root = Path(root).resolve()
    p = Path(str(path))
    resolved = (p if p.is_absolute() else root / p).resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise EvidenceRequired(f"成果物パスが許可範囲外: {path}") from exc


_COND_FIELDS = ("schema", "required_keys", "required_columns", "min_rows",
                "required_substrings")


def _verify_evidence(evidence, *, task_id, root: Path, artifact_store,
                     expected_input_version=None, expected_spec_hash=None,
                     run_id=None, attempt_no=None, evidence_spec=None,
                     pin=None) -> list:
    """done 用証拠の実体を検証し、正規化した記録を返す (R04 / P0-06)。

    - verified は全件 `is True` のみ。文字列 "false" 等は不合格。
    - path は root 配下の実ファイルで、非空・宣言 size/sha256 と実体が一致。
    - 実行前に固定した pin (run_id/attempt_no/input_version/spec_hash と
      必須成果物の相対パス・検証条件) があれば、期待値はその値だけを使う。
      呼出側の期待値が pin と食い違えば拒否。証拠側は task_id/run_id/
      attempt_no/input_version/spec_hash をすべて持ち、一致が必須 (欠落も不合格)。
      検証条件 (schema 等) は pin のものだけを使い、提出側の指定は使わない。
    - 必須成果物は相対パスで個別に対応付ける (同名別ファイル不可)。
    - 内容アドレス保管先に既存のファイルがあれば、その実体も再検証する。
    DB書込ロックの外で呼ぶこと。
    """
    from agent_large.verify.evidence import (
        VERIFIER_VERSION, EvidenceSpec, EvidenceVerifier)

    items = _evidence_items(evidence)
    spec = evidence_spec or {}
    if not isinstance(spec, dict):
        raise EvidenceRequired("evidence_spec は dict でなければならない")
    root = Path(root).resolve()
    if pin is not None:
        for field, given, pinned in (
                ("input_version", expected_input_version, pin["input_version"]),
                ("spec_hash", expected_spec_hash, pin["spec_hash"]),
                ("run_id", run_id, pin["run_id"]),
                ("attempt_no", attempt_no, pin["attempt_no"])):
            if given is not None and given != pinned:
                raise EvidenceRequired(
                    f"呼出側の {field} が実行前に固定した値と一致しない")
        exp_iv, exp_sh = pin["input_version"], pin["spec_hash"]
        run_id, attempt_no = pin["run_id"], pin["attempt_no"]
        required = list(pin["required"])
    else:
        exp_iv = expected_input_version if expected_input_version is not None \
            else spec.get("input_version")
        exp_sh = expected_spec_hash if expected_spec_hash is not None \
            else spec.get("spec_hash")
        required = list(spec.get("required") or [])
    for req in required:
        if not isinstance(req, dict):
            raise EvidenceRequired("evidence_spec.required は dict の list")
    pinned_by_path = {}
    for req in required:
        if req.get("path"):
            pinned_by_path[_norm_rel(req["path"], root)] = req
    verifier = EvidenceVerifier(allowed_root=str(root))
    records = []
    for ev in items:
        if ev.get("verified") is not True:
            raise EvidenceRequired(
                "全ての証拠で verified is True が必須（文字列等の真偽判定は不可）")
        kind = ev.get("kind", "file")
        if kind not in _EVIDENCE_KINDS:
            raise EvidenceRequired(f"未知の証拠 kind: {kind!r}")
        path = ev.get("path")
        if not isinstance(path, str) or not path.strip():
            raise EvidenceRequired("証拠 path は空でない文字列が必須")
        digest = ev.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64 or \
                any(c not in "0123456789abcdef" for c in digest.lower()):
            raise EvidenceRequired("証拠には64桁hexのsha256が必須")
        size = ev.get("size", ev.get("bytes"))
        if type(size) is not int or size < 1:
            raise EvidenceRequired("証拠 size は1以上の整数が必須（空成果物不可）")
        if pin is not None and "task_id" not in ev:
            raise EvidenceRequired("証拠に task_id が無い")
        if "task_id" in ev and ev["task_id"] != task_id:
            raise EvidenceRequired("別タスクの証拠では完了できない")
        for field, expected in (("input_version", exp_iv),
                                ("spec_hash", exp_sh),
                                ("run_id", run_id),
                                ("attempt_no", attempt_no)):
            if expected is not None and ev.get(field) != expected:
                raise EvidenceRequired(
                    f"証拠の {field} が対象と一致しない: {ev.get(field)!r}")
        resolved = Path(path)
        if not resolved.is_absolute():
            resolved = root / resolved
        rel = _norm_rel(resolved, root)
        pinned_req = pinned_by_path.get(rel) if pin is not None else None
        if pinned_req is None:
            pinned_req = pinned_by_path.get(rel)
        # 検証条件は固定した仕様のものだけ。仕様がある場合、提出側の指定
        # (schema 等) は使わない。仕様が全く無い旧経路 (非固定) のときだけ
        # 提出側の条件を使う。
        cond = pinned_req if pinned_req is not None \
            else (ev if (pin is None and not required) else {})
        spec_obj = EvidenceSpec(
            path=str(resolved), kind=kind, min_size=1,
            expected_size=size, expected_sha256=digest.lower(),
            schema=cond.get("schema"),
            required_keys=tuple(cond.get("required_keys") or ()),
            required_columns=tuple(cond.get("required_columns") or ()),
            min_rows=cond.get("min_rows"),
            required_substrings=tuple(cond.get("required_substrings") or ()))
        result = verifier.verify([spec_obj])
        if not result.passed:
            codes = ",".join(result.codes()) or result.verdict
            raise EvidenceRequired(
                f"証拠の実体検証に不合格 ({result.verdict}: {codes}): {path}")
        artifact_ref = str(resolved)
        if artifact_store:
            store = Path(artifact_store)
            store.mkdir(parents=True, exist_ok=True)
            dest = store / digest.lower()
            if dest.exists():
                # 既存の保管物も再検証する (改変・差し替えを再利用しない)
                if hashlib.sha256(dest.read_bytes()).hexdigest() \
                        != digest.lower():
                    raise EvidenceRequired("保管済みの成果物が改変されている")
            else:
                data = resolved.read_bytes()
                if hashlib.sha256(data).hexdigest() != digest.lower():
                    raise EvidenceRequired("検証直後に証拠内容が変わった")
                tmp = store / f".tmp-{uuid.uuid4().hex}"
                try:
                    tmp.write_bytes(data)
                    os.replace(tmp, dest)
                finally:
                    if tmp.exists():
                        tmp.unlink()
            artifact_ref = str(dest)
        records.append({
            "task_id": task_id, "run_id": ev.get("run_id", run_id or ""),
            "attempt_no": ev.get("attempt_no", attempt_no or 0),
            "input_version": ev.get("input_version", exp_iv or ""),
            "spec_hash": ev.get("spec_hash", exp_sh or ""),
            "kind": kind, "artifact_ref": artifact_ref, "path": path,
            "rel_path": rel,
            "sha256": digest.lower(), "bytes": size, "size": size,
            "verifier_version": VERIFIER_VERSION, "verdict": "verified",
            "verified": True})
    used = set()
    for req in required:
        want_rel = _norm_rel(req["path"], root) if req.get("path") else None
        matched = [i for i, r in enumerate(records)
                   if i not in used
                   and (not req.get("kind") or r["kind"] == req["kind"])
                   and (want_rel is None or r["rel_path"] == want_rel)]
        if not matched:
            raise EvidenceRequired(f"必須成果物が不足: {req}")
        if req.get("min_size") is not None and \
                max(records[i]["bytes"] for i in matched) < int(req["min_size"]):
            raise EvidenceRequired(f"必須成果物のサイズ不足: {req}")
        used.add(matched[0])  # 1つの証拠で複数の必須を満たさない
    for r in records:
        r.pop("rel_path", None)
    return records



_ANCHOR_FILE = ".chronos-restore-anchors.json"


def _anchor_path(db_path) -> Path:
    return Path(db_path).resolve().parent / _ANCHOR_FILE


def _read_restore_anchor(origin_db_path, restore_id: str) -> dict | None:
    """元台帳側の固定簿から、この復元の固定値を読む (無ければ None)。"""
    try:
        data = json.loads(_anchor_path(origin_db_path).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rec = data.get(restore_id) if isinstance(data, dict) else None
    return rec if isinstance(rec, dict) else None


def write_restore_anchor(origin_db_path, restore_id: str, record: dict) -> None:
    """元台帳と同じディレクトリの固定簿へ、復元の固定値を排他的に追記する。"""
    path = _anchor_path(origin_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8")) \
                if path.exists() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[restore_id] = dict(record)
        tmp = path.with_name(f".anchors-{uuid.uuid4().hex[:12]}.tmp")
        try:
            tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def claim_restore_anchor(origin_db_path, restore_id: str,
                         claimant_path: str) -> bool:
    """元台帳側の固定簿の固定値を、1つの復元先だけが消費できるようにする。

    固定値は復元先のパス (``restored_to``) に束縛され、照合成功時にそのパスだけが
    排他的に消費する。復元物のコピー (別パス・別ledger_id) が同じ固定値で
    もう1つ解除されることを防ぐ (Astra第6回前監査 P0-6)。消費済みの固定値は
    別の復元先からは使えない。同じパスの再照合は可 (障害後の再試行)。"""
    path = _anchor_path(origin_db_path)
    try:
        lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        rec = data.get(restore_id) if isinstance(data, dict) else None
        if not isinstance(rec, dict):
            return False
        claimed = rec.get("claimed_by")
        if claimed and claimed != claimant_path:
            return False
        if rec.get("restored_to") and \
                str(Path(rec["restored_to"]).resolve()) != claimant_path:
            return False
        rec["claimed_by"] = claimant_path
        data[restore_id] = rec
        tmp = path.with_name(f".anchors-{uuid.uuid4().hex[:12]}.tmp")
        try:
            tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()
        return True
    except OSError:
        return False
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def release_restore_anchor_claim(origin_db_path, restore_id: str,
                                 claimant_path: str) -> None:
    """照合を完了できなかった (元台帳が照合中に進行した等) 場合に消費を戻す。

    戻した固定値は、固定時の先頭と一致しない元台帳に対しては使えない。"""
    path = _anchor_path(origin_db_path)
    try:
        lock_fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        rec = data.get(restore_id) if isinstance(data, dict) else None
        if isinstance(rec, dict) and rec.get("claimed_by") == claimant_path:
            rec.pop("claimed_by", None)
            tmp = path.with_name(f".anchors-{uuid.uuid4().hex[:12]}.tmp")
            try:
                tmp.write_text(json.dumps(data, sort_keys=True),
                               encoding="utf-8")
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()
    except OSError:
        pass
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


class Ledger:
    """KRN-01/02。接続は操作ごとに開き、書込は BEGIN IMMEDIATE で直列化する。

    これにより複数プロセス/スレッドからの並行書込でもハッシュ連鎖が分岐しない。
    """

    def __init__(self, db_path: str, clock=time.time, evidence_root=None,
                 artifact_store=None, require_pinned_evidence: bool = True):
        self.db_path = str(db_path)
        self._clock = clock
        # done は実行前に固定した証拠仕様 (pin_run かタスクの evidence_spec) が
        # あるときだけ許す (P0-06)。False は互換用で、本番経路では使わない。
        self.require_pinned_evidence = bool(require_pinned_evidence)
        if not self.require_pinned_evidence and os.environ.get(
                "CHRONOS_ALLOW_UNPINNED_COMPAT") != "1":
            # 互換動作は通常の自動運用経路では使えない (P0-06)。明示の環境変数
            # (試験・移行作業用) がなければ拒否する。
            raise ValueError(
                "require_pinned_evidence=False は互換用で、"
                "CHRONOS_ALLOW_UNPINNED_COMPAT=1 のときだけ使える")
        # 証拠の許可範囲。既定は台帳と同じディレクトリ配下。
        if evidence_root is not None:
            self.evidence_root = Path(evidence_root)
        elif self.db_path != ":memory:":
            self.evidence_root = Path(os.path.dirname(
                os.path.abspath(self.db_path)))
        else:
            self.evidence_root = Path.cwd()
        # 検証済み成果物の内容アドレス保管先。"" を渡すと複製しない。
        self.artifact_store = (self.evidence_root / ".chronos-evidence"
                               if artifact_store is None else artifact_store)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        # :memory: は接続ごとに別DBになるため単一接続を保持する
        self._mem = self._connect() if self.db_path == ":memory:" else None
        # executescript は暗黙コミットするため _write_txn の外で実行する
        conn = self._mem or self._connect()
        try:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            self._pin_evidence_root(conn)
        finally:
            if self._mem is None:
                conn.close()

    def _pin_evidence_root(self, conn) -> None:
        """証拠ルートを台帳に固定する (P0-06)。

        再起動後に別のルートで開き直すと、同じ pin・証拠仕様の検証対象を
        差し替えられる。初回は保存し、以後は一致を要求する。一致しない
        (別パスへ復元した・ルートを変えて開いた) 台帳は、開いて照会・照合は
        できるが、新しい実行・完了・pin 登録は ``reconcile_restore`` で元の
        台帳と照合するまで拒否する (P0-07)。"""
        self.restore_unreconciled = False
        if self.db_path == ":memory:":
            return
        root = str(Path(self.evidence_root).resolve())
        row = conn.execute(
            "SELECT value FROM ledger_settings WHERE key='evidence_root'"
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO ledger_settings(key,value) "
                "VALUES('evidence_root',?)", (root,))
            row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='evidence_root'"
            ).fetchone()
        self.restore_unreconciled = False
        if self.db_path == ":memory:":
            return
        root = str(Path(self.evidence_root).resolve())
        row = conn.execute(
            "SELECT value FROM ledger_settings WHERE key='evidence_root'"
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO ledger_settings(key,value) "
                "VALUES('evidence_root',?)", (root,))
            row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='evidence_root'"
            ).fetchone()
        # 現行台帳の永続識別子 (自己照合・別台帳での解除を防ぐ。P0-07)。
        id_row = conn.execute(
            "SELECT value FROM ledger_settings WHERE key='ledger_id'"
        ).fetchone()
        if id_row is None:
            conn.execute(
                "INSERT OR IGNORE INTO ledger_settings(key,value) "
                "VALUES('ledger_id',?)", (uuid.uuid4().hex,))
        flag_row = conn.execute(
            "SELECT value FROM ledger_settings WHERE key='restore_unreconciled'"
        ).fetchone()
        persisted_unreconciled = (flag_row is not None and flag_row[0] == "1")
        id_row = conn.execute(
            "SELECT value FROM ledger_settings WHERE key='ledger_id'"
        ).fetchone()
        self.ledger_id = id_row[0] if id_row else ""
        duplicate_copy = self._register_ledger_path(self.ledger_id)
        retired = self._retired_in_conn(conn)
        self.restore_unreconciled = (row[0] != root) \
            or persisted_unreconciled or duplicate_copy or retired

    def _registry_path(self) -> Path:
        return Path(self.db_path).resolve().parent / \
            ".chronos-ledger-registry.json"

    def _registry_paths(self) -> list:
        """台帳IDの登録簿。台帳のディレクトリに加え、証拠ルートにも置く。

        台帳ファイル1個を別ディレクトリへコピーし ``evidence_root`` を元と同じに
        指定して開いても、証拠ルート側の登録簿が元パスを覚えているため重複を
        検出できる (Astra第6回前監査 P0-7)。"""
        paths = [self._registry_path()]
        try:
            root_reg = Path(self.evidence_root).resolve() / \
                ".chronos-ledger-registry.json"
        except OSError:
            root_reg = None
        if root_reg is not None and root_reg not in paths:
            paths.append(root_reg)
        return paths

    def _register_ledger_path(self, ledger_id: str,
                              *, force: bool = False) -> bool:
        """同一 ledger_id が別パスに現れたら手作業コピーとして未照合化する。

        台帳ファイルだけをコピーしても、同じディレクトリ (と証拠ルート) の
        登録簿が元パスを覚えているため重複を検出できる (PRE-C06)。元パスが
        既に存在しない場合は移動 (rename) として登録を付け替える。
        登録簿ごとコピー・削除された場合の検出は原理的に不可能で、
        その限界は reconcile_restore の全体照合で補う。
        戻り値 True = 別パスの実体が生きている重複コピー。"""
        if self.db_path == ":memory:" or not ledger_id:
            return False
        duplicate = False
        for registry in self._registry_paths():
            if self._register_in(registry, ledger_id, force=force):
                duplicate = True
        return duplicate

    def _register_in(self, registry: Path, ledger_id: str,
                     *, force: bool = False) -> bool:
        my_path = str(Path(self.db_path).resolve())
        try:
            registry.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(str(registry) + ".lock",
                              os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return True  # 登録できない環境では安全側に未照合とする
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                data = json.loads(registry.read_text(encoding="utf-8")) \
                    if registry.exists() else {}
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                return True  # 登録簿破損は安全側に未照合
            bound = data.get(ledger_id)
            if bound and bound != my_path and os.path.exists(bound) \
                    and not force:
                return True
            if bound != my_path:
                data[ledger_id] = my_path
                tmp = registry.with_name(
                    f".registry-{uuid.uuid4().hex[:12]}.tmp")
                try:
                    tmp.write_text(json.dumps(data, sort_keys=True),
                                   encoding="utf-8")
                    os.replace(tmp, registry)
                finally:
                    if tmp.exists():
                        tmp.unlink()
            return False
        except OSError:
            return True
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    @staticmethod
    def _retired_in_conn(conn) -> bool:
        """この台帳が、復元先との照合成功で退役済みか (DB の退役印を読む)。

        復元先が ``reconcile_restore`` に成功すると、元台帳は退役印
        (``restore_retired``) を書かれて実行できなくなる。復元先と元台帳の
        両方が同じ操作を実行できる状態を残さない (Opus第6回事前監査 OPUS6-C2)。"""
        try:
            row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='restore_retired'"
            ).fetchone()
        except sqlite3.Error:
            return False
        return row is not None and str(row[0]) == "1"

    def is_retired(self) -> bool:
        """退役印を DB から読み直して返す (開いたままのオブジェクトでも最新)。"""
        if self.db_path == ":memory:":
            return False
        with self._read_conn() as conn:
            return self._retired_in_conn(conn)

    def _require_reconciled(self, what: str) -> None:
        if self.is_retired():
            self.restore_unreconciled = True
            raise KernelError(
                f"この台帳は復元先との照合で退役済みのため{what}できない "
                "(復元先の台帳を使う)")
        if getattr(self, "restore_unreconciled", False):
            raise KernelError(
                f"台帳が未照合 (復元先・別ルート) であるため、"
                f"元の台帳との照合 (reconcile_restore) までは{what}できない")

    _RECONCILE_TABLES = (
        "tasks", "events", "leases", "effects", "effect_history",
        "run_pins", "evidence_records", "ledger_settings",
        "legacy_version_map", "legacy_task_flags", "schema_meta",
        "effect_attempts")

    @classmethod
    def _table_digests(cls, conn) -> dict:
        """主要テーブル全体のダイジェスト (PRE-C06)。

        タスク・pin・証拠・イベント等の改変コピーを、効果行だけの
        照合で見逃さない。ledger_settings は復元管理キー
        (restore_* / ledger_id) を除いて照合する。"""
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        digests = {}
        for table in cls._RECONCILE_TABLES:
            if table not in present:
                continue
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            rows = []
            for row in conn.execute(f"SELECT * FROM {table}"):
                d = dict(zip(cols, row))
                if table == "ledger_settings" and (
                        str(d.get("key", "")).startswith("restore_")
                        or d.get("key") == "ledger_id"):
                    continue
                rows.append(repr(sorted(d.items())))
            digests[table] = sha256_hex(
                canonical({"cols": cols, "rows": sorted(rows)}))
        return digests

    @staticmethod
    def _anchor_differences(anchor: dict, origin_head, origin_ledger_id,
                            origin_db_path, my_path: str = "") -> list:
        """復元時の固定値 (anchor) と、いま照合する元台帳の食い違い。

        固定値は復元物の中だけでなく、元台帳と同じディレクトリの固定簿にも
        残す。復元物の設定だけを書き換えても、元側の固定簿と一致しなければ
        解除できない。"""
        diff = []
        head_hash = anchor.get("restore_anchor_head_hash") or ""
        head_seq = anchor.get("restore_anchor_head_seq") or ""
        anchor_origin = anchor.get("restore_anchor_origin_id") or ""
        restore_id = anchor.get("restore_id") or ""
        if not (head_hash and head_seq and anchor_origin and restore_id):
            return ["origin_anchor_missing"]
        if str(origin_head[0]) != str(head_seq) or origin_head[1] != head_hash:
            diff.append("origin_head_mismatch")
        if not origin_ledger_id or origin_ledger_id != anchor_origin:
            diff.append("origin_anchor_id_mismatch")
        side = _read_restore_anchor(origin_db_path, restore_id)
        if side is None:
            diff.append("origin_side_anchor_missing")
        elif (str(side.get("head_seq")), side.get("head_hash"),
              side.get("origin_id")) != (str(head_seq), head_hash,
                                         anchor_origin):
            diff.append("origin_side_anchor_mismatch")
        else:
            # 固定値は復元先のパスに束縛される。別パスへコピーした復元物は
            # 同じ固定値で解除できない (Astra第6回前監査 P0-6)。
            restored_to = side.get("restored_to")
            if not restored_to or not my_path \
                    or str(Path(str(restored_to)).resolve()) != my_path:
                diff.append("origin_side_anchor_restored_to_mismatch")
            claimed = side.get("claimed_by")
            if claimed and claimed != my_path:
                diff.append("origin_side_anchor_already_consumed")
        return diff

    @classmethod
    def _origin_snapshot(cls, origin_db_path: str) -> dict | None:
        """元台帳の識別・先頭・内容を1つの読取スナップショットで取る。"""
        origin = None
        try:
            origin = sqlite3.connect(Path(str(origin_db_path)).resolve().as_uri()
                                      + "?mode=ro",
                                     uri=True, isolation_level=None)
            origin.row_factory = sqlite3.Row
            origin.execute("BEGIN")
            digests = cls._table_digests(origin)
            head_row = origin.execute(
                "SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            head = (int(head_row[0]), str(head_row[1])) \
                if head_row else (0, "")
            root_row = origin.execute(
                "SELECT value FROM ledger_settings WHERE key='evidence_root'"
            ).fetchone()
            id_row = origin.execute(
                "SELECT value FROM ledger_settings WHERE key='ledger_id'"
            ).fetchone()
            return {"digests": digests, "head": head,
                    "root": root_row[0] if root_row else None,
                    "ledger_id": id_row[0] if id_row else None,
                    "retired": cls._retired_in_conn(origin)}
        except sqlite3.Error:
            return None
        finally:
            if origin is not None:
                origin.close()

    @classmethod
    def _retire_origin(cls, origin_db_path: str, *, head, digests: dict,
                       ledger_id: str, retired_by: str, now: float) -> str:
        """元台帳に退役印を書く。成功なら空文字、失敗なら理由コード。

        書込みロック (BEGIN IMMEDIATE) の中で、照合した内容 (先頭・全テーブル・
        ledger_id) から変化していないことを確認してから印を書く。確認と退役が
        1つのトランザクションなので、間に元台帳が進行することはない。
        退役印は ``restore_`` 接頭辞のキーで、照合ダイジェストの対象外。"""
        conn = None
        try:
            conn = sqlite3.connect(str(origin_db_path), timeout=30.0,
                                   isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_digests = cls._table_digests(conn)
                head_row = conn.execute(
                    "SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                now_head = (int(head_row[0]), str(head_row[1])) \
                    if head_row else (0, "")
                id_row = conn.execute(
                    "SELECT value FROM ledger_settings WHERE key='ledger_id'"
                ).fetchone()
                if now_head != tuple(head) or now_digests != digests \
                        or (id_row[0] if id_row else None) != ledger_id:
                    conn.execute("ROLLBACK")
                    return "origin_advanced_during_reconcile"
                for key, value in (("restore_retired", "1"),
                                   ("restore_retired_by", str(retired_by)),
                                   ("restore_retired_at", str(now))):
                    conn.execute(
                        "INSERT INTO ledger_settings(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            return ""
        except sqlite3.Error:
            return "origin_retire_failed"
        finally:
            if conn is not None:
                conn.close()

    def reconcile_restore(self, origin_db_path: str) -> dict:
        """復元先を元の台帳と照合し、一致したときだけ実行を再開できる状態にする。

        - 自己照合 (同じファイルパス・同じ実体) は拒否する (P0-07)。
        - 元台帳の ledger_id が欠落していれば照合成功にしない (PRE-C06)。
          restore_origin_id がある場合はそれと、無い場合は自台帳の
          ledger_id (コピー元と同一のはず) と一致を要求する。
        - evidence_root と主要テーブル全体のダイジェストを双方向照合する。
          タスク・pin・証拠・イベントの改変は不一致になる。
        - 照合成功時は新しい ledger_id を発行し、元台帳と同一IDのまま
          並行実行できる状態を残さない。

        公開版では、この照合による実行再開をコード上で保留する (Astra第6回追随
        C-5)。復元物は未照合・照会専用のままで、元台帳の退役も復元先の解除も
        書かない (元の台帳と復元先が同時に使える状態を作らない)。解除できるのは
        試験専用の経路 (``safety.exthold.lift_for_tests``) だけ。"""
        from agent_large.safety import exthold
        if exthold.restore_reconcile_held():
            return {"reconciled": False,
                    "differences": [exthold.RESTORE_HOLD_REASON],
                    "origin_root": None}
        if self.db_path != ":memory:":
            origin_path = Path(origin_db_path).resolve()
            my_path = Path(self.db_path).resolve()
            if origin_path == my_path:
                return {"reconciled": False, "differences": ["self_origin"],
                        "origin_root": None}
            try:
                if os.path.exists(origin_path) and os.path.exists(my_path) \
                        and os.path.samefile(origin_path, my_path):
                    return {"reconciled": False, "differences": ["self_origin"],
                            "origin_root": None}
            except OSError:
                pass
        # 元台帳の識別・先頭・内容は1つの読取スナップショットで取る
        # (照合中に進行した元台帳を許さない。Astra第5回 C-5)。
        snap = self._origin_snapshot(origin_db_path)
        if snap is None:
            return {"reconciled": False,
                    "differences": ["origin_unreadable"],
                    "origin_root": None}
        theirs = snap["digests"]
        origin_head = snap["head"]
        origin_root = snap["root"]
        origin_ledger_id = snap["ledger_id"]
        with self._read_conn() as conn:
            anchor = {r[0]: r[1] for r in conn.execute(
                "SELECT key, value FROM ledger_settings "
                "WHERE key LIKE 'restore_anchor_%' OR key='restore_id'")}
            mine = self._table_digests(conn)
            my_root_row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='evidence_root'"
            ).fetchone()
            my_root = my_root_row[0] if my_root_row else None
            restore_origin_row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='restore_origin_id'"
            ).fetchone()
            expected_origin_id = restore_origin_row[0] \
                if restore_origin_row else None
            my_id_row = conn.execute(
                "SELECT value FROM ledger_settings WHERE key='ledger_id'"
            ).fetchone()
            my_ledger_id = my_id_row[0] if my_id_row else None
        diff = [f"table:{t}" for t in sorted(set(mine) | set(theirs))
                if mine.get(t) != theirs.get(t)]
        if my_root is None or origin_root is None or my_root != origin_root:
            diff.append("evidence_root_mismatch")
        if snap.get("retired"):
            # 既に別の復元先へ照合済みで退役した元台帳は、元として使えない
            diff.append("origin_retired")
        if not origin_ledger_id:
            diff.append("origin_ledger_id_missing")
        elif expected_origin_id:
            if expected_origin_id != origin_ledger_id:
                diff.append("origin_ledger_id_mismatch")
        elif not my_ledger_id or my_ledger_id != origin_ledger_id:
            # 復元手続きを経ていないコピーは、コピー元と同一IDである
            # こと自体を lineage の証拠とする。無関係な台帳では解除しない。
            diff.append("origin_ledger_id_mismatch")
        # 復元時に固定した元台帳の先頭・識別と一致する元だけを正当な元とする。
        # 古いバックアップ・別コピー・復元後に進行した元台帳は拒否する (C-5)。
        my_path = str(Path(self.db_path).resolve()) \
            if self.db_path != ":memory:" else ""
        diff.extend(self._anchor_differences(
            anchor, origin_head, origin_ledger_id, origin_db_path,
            my_path=my_path))
        ok = not diff
        claimed = False
        if ok:
            # 固定値を排他的に消費する (復元物のコピーが同じ固定値で2つ目を
            # 解除することを防ぐ。Astra第6回前監査 P0-6)。
            if not claim_restore_anchor(origin_db_path,
                                        anchor.get("restore_id", ""), my_path):
                diff.append("origin_side_anchor_already_consumed")
                ok = False
            else:
                claimed = True
        if ok:
            # 解除の直前に元台帳をもう一度読み、スナップショット後に進行して
            # いないことを確認する (照合中の進行を許さない。Astra第6回前監査 P0-8)。
            again = self._origin_snapshot(origin_db_path)
            if again is None or again["head"] != origin_head \
                    or again["digests"] != theirs \
                    or again["ledger_id"] != origin_ledger_id:
                diff.append("origin_advanced_during_reconcile")
                ok = False
        if not ok and claimed:
            release_restore_anchor_claim(
                origin_db_path, anchor.get("restore_id", ""), my_path)
        if ok:
            now = float(self._clock())
            new_ledger_id = uuid.uuid4().hex
            with self._write_txn() as conn:
                for key, value in (
                        ("restore_unreconciled", "0"),
                        ("restore_reconciled_at", str(now)),
                        ("restore_reconciled_origin", str(origin_db_path)),
                        ("restore_origin_id", str(origin_ledger_id)),
                        ("ledger_id", new_ledger_id)):
                    conn.execute(
                        "INSERT INTO ledger_settings(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))
                self._append_event(
                    conn, "KRN-01", "restore_reconciled", "",
                    payload={"origin": str(origin_db_path),
                             "origin_root": origin_root,
                             "origin_ledger_id": origin_ledger_id})
            # 解除を書いた後にもう一度確認する。書込み前の再読と解除の間に元台帳が
            # 進行していたら、解除を取り消して未照合に戻す (書込みロックを取らずに
            # 元台帳の進行を検出する。元の書き手の停止は運用側の前提)。
            last = self._origin_snapshot(origin_db_path)
            revoke = ""
            if last is None or last["head"] != origin_head \
                    or last["digests"] != theirs \
                    or last["ledger_id"] != origin_ledger_id:
                revoke = "origin_advanced_during_reconcile"
            else:
                # 照合成功と元台帳の退役は一体: 元台帳に退役印を書けなければ
                # (または書込み直前に進行していたら) 照合成功にしない。
                revoke = self._retire_origin(
                    origin_db_path, head=origin_head, digests=theirs,
                    ledger_id=origin_ledger_id, retired_by=new_ledger_id,
                    now=now)
            if revoke:
                with self._write_txn() as conn:
                    conn.execute(
                        "INSERT INTO ledger_settings(key,value) "
                        "VALUES('restore_unreconciled','1') "
                        "ON CONFLICT(key) DO UPDATE SET value='1'")
                    self._append_event(
                        conn, "KRN-01", "restore_reconcile_revoked", "",
                        payload={"origin": str(origin_db_path),
                                 "reason": revoke})
                release_restore_anchor_claim(
                    origin_db_path, anchor.get("restore_id", ""), my_path)
                self.restore_unreconciled = True
                return {"reconciled": False,
                        "differences": [revoke],
                        "origin_root": origin_root}
            self.ledger_id = new_ledger_id
            self._register_ledger_path(new_ledger_id)
            self.restore_unreconciled = False
        return {"reconciled": ok, "differences": diff,
                "origin_root": origin_root}

    @staticmethod
    def _migrate(conn) -> None:
        """旧DBへ列を追加する。既存行は保持し、effects は protocol=1 のまま。"""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(effects)")}
        for name, decl in _EFFECT_COLUMNS.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE effects ADD COLUMN {name} {decl}")
        # pin と実際の操作 (effect_key) を一対一にする列 (Astra第5回 C-4)。
        # 旧DBの pin は effect_key が空のまま (自動完了には使えない)。
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(run_pins)")}
        if pcols and "effect_key" not in pcols:
            conn.execute("ALTER TABLE run_pins ADD COLUMN effect_key "
                         "TEXT NOT NULL DEFAULT ''")
        if pcols:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS run_pins_effect_attempt "
                "ON run_pins(effect_key, attempt_no) WHERE effect_key != ''")
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        if "evidence_spec" not in tcols:
            conn.execute("ALTER TABLE tasks ADD COLUMN evidence_spec "
                         "TEXT NOT NULL DEFAULT ''")

    # -- 接続 -------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _write_txn(self):
        conn = self._mem or self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            if self._mem is None:
                conn.close()

    @contextmanager
    def _read_conn(self):
        conn = self._mem or self._connect()
        try:
            yield conn
        finally:
            if self._mem is None:
                conn.close()

    def journal_mode(self) -> str:
        with self._read_conn() as conn:
            return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    # -- イベント（ハッシュ連鎖） -----------------------------------------
    def _append_event(self, conn, component, type_, task_id="", epoch=0,
                      payload=None, ts=None) -> Event:
        payload = dict(payload or {})
        _check_jsonable(payload, "event payload")
        row = conn.execute(
            "SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        prev = row[0] if row else GENESIS_HASH
        ev = Event(component=component, type=type_, task_id=task_id,
                   epoch=int(epoch), payload=payload,
                   ts=float(self._clock() if ts is None else ts))
        ev.seal(prev)
        conn.execute(
            "INSERT INTO events(event_id,ts,component,type,task_id,epoch,"
            "payload,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
            (ev.event_id, ev.ts, ev.component, ev.type, ev.task_id, ev.epoch,
             json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False),
             ev.prev_hash, ev.hash))
        return ev

    def append_event(self, component, type_, task_id="", epoch=0, payload=None,
                     lease: Lease | None = None) -> Event:
        """外部部品向けイベント追記。lease 指定時は世代を検証してから書く。"""
        with self._write_txn() as conn:
            if lease is not None:
                self._validate_lease(conn, lease)
            return self._append_event(conn, component, type_, task_id,
                                      lease.epoch if lease else epoch, payload)

    def list_events(self, task_id: str | None = None, limit: int = 1000) -> list[dict]:
        with self._read_conn() as conn:
            if task_id is None:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY seq LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE task_id=? ORDER BY seq LIMIT ?",
                    (task_id, limit)).fetchall()
        return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]

    def verify_chain(self) -> dict:
        """ハッシュ連鎖の全件検証。改竄・欠落・分岐を検出する。"""
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
        prev = GENESIS_HASH
        for r in rows:
            ev = Event(component=r["component"], type=r["type"],
                       task_id=r["task_id"], epoch=r["epoch"],
                       payload=json.loads(r["payload"]), ts=r["ts"],
                       event_id=r["event_id"], prev_hash=r["prev_hash"],
                       hash=r["hash"])
            if r["prev_hash"] != prev or not ev.verify():
                return {"ok": False, "count": len(rows), "bad_seq": r["seq"]}
            prev = r["hash"]
        return {"ok": True, "count": len(rows), "head_hash": prev}

    def revision(self) -> int:
        with self._read_conn() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()
            return int(row[0])

    # -- タスク ------------------------------------------------------------
    @staticmethod
    def _task_dict(row) -> dict:
        d = dict(row)
        d["depends_on"] = json.loads(d["depends_on"])
        d["payload"] = json.loads(d["payload"])
        raw_spec = d.get("evidence_spec") or ""
        d["evidence_spec"] = json.loads(raw_spec) if raw_spec else None
        return d

    def create_task(self, task_id, title, domain="", state="ready",
                    depends_on=(), deadline=None, expected_value=1.0,
                    burden_reduction=1.0, cost=1.0, payload=None,
                    evidence_spec=None) -> dict:
        if not task_id or not str(task_id).strip():
            raise ValueError("task_id は必須")
        if state not in TASK_STATES:
            raise ValueError(f"未知の状態: {state}")
        if state == "done":
            raise EvidenceRequired(
                "新規登録で done は不可。running から証拠検証を経て完了すること")
        if evidence_spec is not None:
            if not isinstance(evidence_spec, dict):
                raise ValueError("evidence_spec は dict でなければならない")
            _check_jsonable(evidence_spec, "evidence_spec")
            if "required" in evidence_spec:
                req = evidence_spec["required"]
                if not isinstance(req, list) or not req or not all(
                        isinstance(r, dict) and isinstance(r.get("path"), str)
                        and r["path"].strip() for r in req):
                    # 必須条件が不完全な仕様は登録時に拒否する (P0-06)
                    raise ValueError(
                        "evidence_spec.required は path を持つ dict の"
                        "空でない list でなければならない")
        if float(cost) <= 0:
            raise ValueError("cost は正でなければならない")
        if float(expected_value) < 0 or float(burden_reduction) < 0:
            raise ValueError("expected_value / burden_reduction は非負")
        deps = [str(d) for d in depends_on]
        if task_id in deps:
            raise ValueError("自己依存は禁止")
        payload = dict(payload or {})
        _check_jsonable(payload, "task payload")
        now = float(self._clock())
        with self._write_txn() as conn:
            if conn.execute("SELECT 1 FROM tasks WHERE task_id=?",
                            (task_id,)).fetchone():
                raise DuplicateTask(f"タスク重複: {task_id}")
            conn.execute(
                "INSERT INTO tasks(task_id,title,domain,state,depends_on,deadline,"
                "expected_value,burden_reduction,cost,payload,evidence_spec,"
                "created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, title, domain, state, json.dumps(deps), deadline,
                 float(expected_value), float(burden_reduction), float(cost),
                 json.dumps(payload, ensure_ascii=False, sort_keys=True,
                            allow_nan=False),
                 json.dumps(evidence_spec, ensure_ascii=False, sort_keys=True,
                            allow_nan=False) if evidence_spec else "",
                 now, now))
            ev = self._append_event(conn, "KRN-01", "task_created", task_id,
                                    payload={"state": state, "domain": domain})
            conn.execute("UPDATE tasks SET revision=? WHERE task_id=?",
                         (self._seq_of(conn, ev), task_id))
        return self.get_task(task_id)

    @staticmethod
    def _seq_of(conn, ev: Event) -> int:
        return int(conn.execute("SELECT seq FROM events WHERE event_id=?",
                                (ev.event_id,)).fetchone()[0])

    @staticmethod
    def _legacy_unverified_ids(conn) -> set:
        """旧版で完了し、証拠を再検証できていないタスク (移行の旗)。"""
        try:
            flagged = {r[0] for r in conn.execute(
                "SELECT task_id FROM legacy_task_flags "
                "WHERE flag='legacy_unverified'")}
            # 移行済みの台帳では、検証済みの証拠記録を持たない完了は、旗が個別に
            # 欠落していても未再検証として扱い、依存工程を解放しない
            # (Astra第5回 C-5)。未移行の台帳 (schema_meta なし) は対象外。
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='schema_meta'").fetchone() is not None:
                flagged |= {r[0] for r in conn.execute(
                    "SELECT t.task_id FROM tasks t WHERE t.state='done' "
                    "AND NOT EXISTS (SELECT 1 FROM evidence_records v "
                    "WHERE v.task_id=t.task_id AND v.verdict='verified')")}
            return flagged
        except sqlite3.OperationalError:
            # 移行済み (schema_meta あり) なのに旗の表を読めない場合は、旧完了を
            # 正常な完了として依存解放に使わない (全タスクを未再検証扱い。P0-07)。
            # 一度も移行していない台帳 (schema_meta なし) は旗なし。
            try:
                migrated = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='schema_meta'").fetchone() is not None
            except sqlite3.Error:
                migrated = True
            return _AllTasks() if migrated else set()

    def get_task(self, task_id) -> dict:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                               (task_id,)).fetchone()
            flagged = self._legacy_unverified_ids(conn)
        if row is None:
            raise TaskNotFound(f"タスクなし: {task_id}")
        d = self._task_dict(row)
        d["legacy_unverified"] = d["task_id"] in flagged
        return d

    def find_task(self, task_id) -> dict | None:
        try:
            return self.get_task(task_id)
        except TaskNotFound:
            return None

    def _list_tasks_in(self, conn, state=None, domain=None) -> list[dict]:
        sql, args = "SELECT * FROM tasks WHERE 1=1", []
        if state is not None:
            sql += " AND state=?"; args.append(state)
        if domain is not None:
            sql += " AND domain=?"; args.append(domain)
        sql += " ORDER BY task_id"
        flagged = self._legacy_unverified_ids(conn)
        out = [self._task_dict(r) for r in conn.execute(sql, args).fetchall()]
        for d in out:
            d["legacy_unverified"] = d["task_id"] in flagged
        return out

    def list_tasks(self, state=None, domain=None) -> list[dict]:
        with self._read_conn() as conn:
            return self._list_tasks_in(conn, state, domain)

    def read_snapshot(self) -> dict:
        """タスク・効果・revision を1つの読取トランザクションで取る (R10)。

        投影・集計・表示を同じスナップショットから作るための入口。別々に
        list_tasks()/revision() を呼ぶと、その間の書込で本文と revision が
        食い違う。ここで返す revision は返した tasks と同じ時点のもの。"""
        with self._read_conn() as conn:
            conn.execute("BEGIN")
            try:
                tasks = self._list_tasks_in(conn)
                effects = [dict(r) for r in conn.execute(
                    "SELECT effect_key,task_id,status,attempts,lease_resource "
                    "FROM effects ORDER BY effect_key").fetchall()]
                rev = int(conn.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])
            finally:
                conn.execute("ROLLBACK")
        counts = {s: 0 for s in TASK_STATES}
        for t in tasks:
            counts[t["state"]] += 1
        return {"tasks": tasks, "effects": effects, "revision": rev,
                "counts": counts}

    def transition(self, task_id, new_state, *, lease: Lease | None = None,
                   evidence=None, payload=None, component="KRN-01",
                   evidence_root=None, expected_input_version=None,
                   expected_spec_hash=None, run_id=None,
                   attempt_no=None) -> dict:
        """状態遷移。lease 指定時は世代検証を同一トランザクション内で行い、
        旧世代なら変更0で拒否する。同状態は冪等no-op。

        done は running からのみ。証拠の実体検証 (ファイル読取) は書込ロックの
        外で行い、検証記録・done・イベントは同一トランザクションで確定する。
        検証中にタスク状態/revision が変わっていたら変更0で拒否する。
        """
        if new_state not in TASK_STATES:
            raise ValueError(f"未知の状態: {new_state}")
        if payload:
            _check_jsonable(payload, "transition payload")
        records = None
        seen_revision = None
        if new_state == "done":
            self._require_reconciled("完了")
            current = self.get_task(task_id)  # なければ TaskNotFound
            if evidence_root is not None and \
                    Path(evidence_root).resolve() != self.evidence_root.resolve():
                raise EvidenceRequired(
                    "完了時の証拠ルートを台帳の設定から変更できない")
            if current["state"] == "done":
                if evidence is not None and current.get("legacy_unverified"):
                    # 旧版完了の再検証は、対象との対応を確認する専用手続き
                    # (reverify_legacy_done) だけが行う。通常の完了要求では
                    # 旧未検証フラグを外さない (Astra第5回 C-4)。
                    raise EvidenceRequired(
                        "旧版完了の再検証は reverify_legacy_done "
                        "(対象・実行・試行を明示する専用手続き) を使う")
                if evidence is not None:
                    # 通常の完了済みへの再要求は、証拠の再検証だけ行う (変更0)
                    _verify_evidence(
                        evidence, task_id=task_id,
                        root=self.evidence_root,
                        artifact_store=self.artifact_store,
                        expected_input_version=expected_input_version,
                        expected_spec_hash=expected_spec_hash,
                        run_id=run_id, attempt_no=attempt_no,
                        evidence_spec=current.get("evidence_spec"),
                        pin=self.latest_run_pin(task_id))
                return current  # 完了済みへの再要求はイベント追加なし
            if current["state"] != "running":
                raise InvalidTransition(
                    f"{current['state']} -> done は許可されない"
                    "（完了は running からのみ）")
            seen_revision = current["revision"]
            if run_id is not None and attempt_no is not None:
                seen_pin = self.get_run_pin(task_id, run_id, attempt_no)
            else:
                seen_pin = self.latest_run_pin(task_id)
            task_spec = current.get("evidence_spec") or {}
            if seen_pin is None and self.require_pinned_evidence:
                # 自動完了には、実行開始時に確定した完全な pin が必須 (P0-06)。
                # タスクの evidence_spec.required だけでは、実行ID・試行番号・
                # 入力版・仕様ハッシュが固定されないため完了できない。
                raise EvidenceRequired(
                    "実行開始時に固定された完全な証拠仕様 (pin) が無いため"
                    "自動完了できない（旧DBの証拠は明示的な照合手続きで扱う）")
            if seen_pin is not None and attempt_no is not None \
                    and int(seen_pin["attempt_no"]) != int(attempt_no):
                raise EvidenceRequired(
                    "指定された attempt_no と証拠仕様 (pin) の試行番号が一致しない")
            records = _verify_evidence(
                evidence, task_id=task_id,
                root=self.evidence_root,
                artifact_store=self.artifact_store,
                expected_input_version=expected_input_version,
                expected_spec_hash=expected_spec_hash,
                run_id=run_id, attempt_no=attempt_no,
                evidence_spec=current.get("evidence_spec"), pin=seen_pin)
        with self._write_txn() as conn:
            if lease is not None:
                self._validate_lease(conn, lease)
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                               (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(f"タスクなし: {task_id}")
            cur = row["state"]
            if cur == new_state:
                return self._task_dict(row)
            if new_state not in TRANSITIONS[cur]:
                raise InvalidTransition(f"{cur} -> {new_state} は許可されない")
            if records is not None and int(row["revision"]) != seen_revision:
                raise InvalidTransition(
                    "証拠検証中にタスクが変わったため完了を保留する")
            if records is not None:
                latest = conn.execute(
                    "SELECT id FROM run_pins WHERE task_id=? "
                    "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
                if (latest["id"] if latest else None) != \
                        (seen_pin["id"] if seen_pin else None):
                    raise InvalidTransition(
                        "証拠検証中に実行の世代が変わったため完了を保留する")
                if seen_pin is not None:
                    # PRE-C02: pin に対応する confirmed な効果が同じ
                    # トランザクション内で確認できなければ完了しない。
                    # 未実行の pin・別試行の confirmed では完了できない。
                    # C-4: pin が束縛された操作 (effect_key) 自身の confirmed
                    # だけを採用する。同じタスク・試行番号・入力版・仕様の別操作の
                    # confirmed では完了できない。
                    pin_key = seen_pin.get("effect_key") or ""
                    if not pin_key:
                        raise EvidenceRequired(
                            "pin が実行した操作に束縛されていないため完了できない")
                    confirmed = conn.execute(
                        "SELECT 1 FROM effects WHERE task_id=? "
                        "AND effect_key=? "
                        "AND status='confirmed' AND attempts=? "
                        "AND input_version=? AND spec_hash=?",
                        (task_id, pin_key, int(seen_pin["attempt_no"]),
                         seen_pin["input_version"],
                         seen_pin["spec_hash"])).fetchone()
                    if confirmed is None:
                        raise EvidenceRequired(
                            "pin に対応する confirmed な実行記録が無いため"
                            "完了できない")
            now = float(self._clock())
            cur_update = conn.execute(
                "UPDATE tasks SET state=?, updated_at=? "
                "WHERE task_id=? AND state=?",
                (new_state, now, task_id, cur))
            if cur_update.rowcount != 1:
                raise InvalidTransition("状態遷移の競合により変更0で保留する")
            body = {"from": cur, "to": new_state}
            if records is not None:
                body["evidence"] = records
            if payload:
                body["detail"] = payload
            ev = self._append_event(conn, component, "task_transition", task_id,
                                    epoch=lease.epoch if lease else 0, payload=body)
            seq = self._seq_of(conn, ev)
            conn.execute("UPDATE tasks SET revision=? WHERE task_id=?",
                         (seq, task_id))
            if records is not None:
                for rec in records:
                    conn.execute(
                        "INSERT INTO evidence_records(task_id,run_id,attempt_no,"
                        "input_version,spec_hash,kind,artifact_ref,path,sha256,"
                        "bytes,verifier_version,verdict,created_at,event_seq)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (task_id, rec["run_id"], rec["attempt_no"],
                         rec["input_version"], rec["spec_hash"], rec["kind"],
                         rec["artifact_ref"], rec["path"], rec["sha256"],
                         rec["bytes"], rec["verifier_version"], rec["verdict"],
                         now, seq))
        return self.get_task(task_id)

    def reverify_legacy_done(self, task_id, evidence, *, run_id, attempt_no,
                             input_version, spec_hash,
                             lease: Lease | None = None,
                             component="KRN-01") -> dict:
        """旧版 (証拠なし) の完了を、対象と対応した証拠で再検証する専用手続き。

        旧未検証フラグを外せるのはこの手続きだけ (Astra第5回 C-4)。
        対象タスク・実行ID・試行番号・入力版・仕様ハッシュをすべて明示させ、
        固定済みの証拠仕様 (pin) と完全に一致し、全ての証拠が同じ対象のもので
        あることを確認する。証拠記録・イベント・フラグ解除は1トランザクション。
        """
        self._require_reconciled("旧版完了の再検証")
        for name, value in (("run_id", run_id), ("input_version", input_version),
                            ("spec_hash", spec_hash)):
            if not isinstance(value, str) or not value:
                raise EvidenceRequired(f"{name} の明示が必須")
        if type(attempt_no) is not int or attempt_no < 1:
            raise EvidenceRequired("attempt_no の明示が必須")
        current = self.get_task(task_id)
        if current["state"] != "done" or not current.get("legacy_unverified"):
            raise InvalidTransition("再検証の対象は旧版の未検証な完了だけ")
        pin = self.get_run_pin(task_id, run_id, attempt_no)
        if pin is None:
            raise EvidenceRequired("対象の実行・試行に固定済みの証拠仕様 (pin) が無い")
        if pin["input_version"] != input_version or pin["spec_hash"] != spec_hash:
            raise EvidenceRequired("入力版・仕様が固定済みの証拠仕様と一致しない")
        # pin が実行開始時に束縛した操作 (effect_key) 自身が、このタスクの
        # confirmed な効果であること (Astra第6回前監査 P0-5)。pin だけの存在・
        # 字段一致 (後付けの pin・別操作の confirmed) では旧版の旗を外さない。
        if not pin.get("effect_key"):
            raise EvidenceRequired(
                "証拠仕様 (pin) が実行した操作に束縛されていない "
                "(後付けの pin では再検証できない)")
        with self._read_conn() as conn:
            problem = self._legacy_binding_problem(
                conn, task_id, pin, attempt_no, input_version, spec_hash)
        if problem:
            raise EvidenceRequired(problem)
        items = evidence if isinstance(evidence, list) else None
        if not items:
            raise EvidenceRequired("再検証には証拠が必要")
        for ev in items:
            if not isinstance(ev, dict) or ev.get("task_id") != task_id:
                raise EvidenceRequired("別タスク・対象不明の証拠では再検証できない")
        reverified = _verify_evidence(
            items, task_id=task_id, root=self.evidence_root,
            artifact_store=self.artifact_store,
            expected_input_version=input_version,
            expected_spec_hash=spec_hash, run_id=run_id,
            attempt_no=attempt_no,
            evidence_spec=current.get("evidence_spec"), pin=pin)
        now = float(self._clock())
        with self._write_txn() as conn:
            if lease is not None:
                self._validate_lease(conn, lease)
            row = conn.execute("SELECT state, revision FROM tasks "
                               "WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["state"] != "done" \
                    or int(row["revision"]) != int(current["revision"]):
                raise InvalidTransition("再検証中にタスクが変わったため保留する")
            # 解除する書込みの中で、pin・操作・完了の対応をもう一度確認する
            # (検証の間に束縛や操作が変わっていたら、旗を外さない)。
            latest_pin = conn.execute(
                "SELECT * FROM run_pins WHERE task_id=? AND run_id=? "
                "AND attempt_no=?", (task_id, run_id, attempt_no)).fetchone()
            problem = (
                "再検証中に証拠仕様 (pin) が変わったため保留する"
                if latest_pin is None
                or (latest_pin["effect_key"] or "") != pin["effect_key"]
                or latest_pin["id"] != pin["id"]
                else self._legacy_binding_problem(
                    conn, task_id, self._pin_dict(latest_pin), attempt_no,
                    input_version, spec_hash))
            if problem:
                raise EvidenceRequired(problem)
            ev = self._append_event(
                conn, component, "task_evidence_reverified", task_id,
                epoch=lease.epoch if lease else 0,
                payload={"evidence": reverified, "run_id": run_id,
                         "attempt_no": attempt_no,
                         "input_version": input_version,
                         "spec_hash": spec_hash})
            seq = self._seq_of(conn, ev)
            for rec in reverified:
                conn.execute(
                    "INSERT INTO evidence_records(task_id,run_id,"
                    "attempt_no,input_version,spec_hash,kind,"
                    "artifact_ref,path,sha256,bytes,"
                    "verifier_version,verdict,created_at,"
                    "event_seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, rec["run_id"], rec["attempt_no"],
                     rec["input_version"], rec["spec_hash"],
                     rec["kind"], rec["artifact_ref"],
                     rec["path"], rec["sha256"], rec["bytes"],
                     rec["verifier_version"], rec["verdict"],
                     now, seq))
            conn.execute(
                "DELETE FROM legacy_task_flags WHERE task_id=? "
                "AND flag='legacy_unverified'", (task_id,))
        return self.get_task(task_id)

    @staticmethod
    def _legacy_binding_problem(conn, task_id, pin, attempt_no, input_version,
                                spec_hash) -> str:
        """旧完了の再検証で、pin・操作・完了の対応を証明できない理由 (空なら証明済み)。

        通常の完了 (transition) と同じく、pin が束縛した操作自身の confirmed で、
        試行番号・入力版・仕様ハッシュが一致することを要求する。さらに、pin の固定
        と操作の確定が、旧完了 (done への遷移) より前の記録であることをイベント鎖で
        確認する。完了後に作った操作・pin では旗を外さない (Astra第6回追随 C-4 /
        OPUS6-C6)。証明できなければ未検証のまま保持する。"""
        key = pin.get("effect_key") or ""
        if not key:
            return "証拠仕様 (pin) が実行した操作に束縛されていない"
        bound = conn.execute(
            "SELECT status, task_id, attempts, input_version, spec_hash "
            "FROM effects WHERE effect_key=?", (key,)).fetchone()
        if bound is None or bound["task_id"] != task_id \
                or bound["status"] != "confirmed":
            return "証拠仕様 (pin) が束縛した操作が確定 (confirmed) していない"
        if int(bound["attempts"]) != int(pin["attempt_no"]) \
                or int(pin["attempt_no"]) != int(attempt_no) \
                or bound["input_version"] != pin["input_version"] \
                or bound["input_version"] != input_version \
                or bound["spec_hash"] != pin["spec_hash"] \
                or bound["spec_hash"] != spec_hash:
            return ("束縛された操作の試行番号・入力版・仕様ハッシュが"
                    "証拠仕様 (pin) と一致しない")
        done_seq = None
        pin_seq = None
        confirm_seq = None
        for row in conn.execute(
                "SELECT seq, type, payload FROM events WHERE task_id=? "
                "ORDER BY seq", (task_id,)):
            try:
                body = json.loads(row["payload"])
            except ValueError:
                continue
            if not isinstance(body, dict):
                continue
            kind = row["type"]
            if kind == "task_transition" and body.get("to") == "done":
                if done_seq is None:
                    done_seq = int(row["seq"])
            elif kind == "run_pinned" and body.get("effect_key") == key \
                    and body.get("attempt_no") == int(pin["attempt_no"]):
                if pin_seq is None:
                    pin_seq = int(row["seq"])
            elif kind in ("effect_confirmed", "effect_reconciled") \
                    and body.get("effect_key") == key \
                    and body.get("attempt_no", int(pin["attempt_no"])) \
                    == int(pin["attempt_no"]) \
                    and body.get("status", "confirmed") == "confirmed":
                confirm_seq = int(row["seq"])
        if done_seq is None:
            return ("旧完了の完了記録 (イベント) が無く、操作・pin が完了より"
                    "前のものか証明できない")
        if pin_seq is None or pin_seq > done_seq:
            return "証拠仕様 (pin) の固定が旧完了より前の記録として確認できない"
        if confirm_seq is None or confirm_seq > done_seq:
            return "束縛された操作の確定が旧完了より前の記録として確認できない"
        return ""

    def _normalize_pin(self, run_id, attempt_no, input_version, spec_hash,
                       required):
        """固定条件の検証と正規化。(norm, body) を返す。"""
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id は空でない文字列が必須")
        if type(attempt_no) is not int or attempt_no < 1:
            raise ValueError("attempt_no は1以上の整数が必須")
        for name, value in (("input_version", input_version),
                            ("spec_hash", spec_hash)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} は空でない文字列が必須")
        reqs = list(required or [])
        if not reqs:
            raise ValueError("required は1件以上の必須成果物が必要")
        norm = []
        for req in reqs:
            if not isinstance(req, dict) or not isinstance(
                    req.get("path"), str) or not req["path"].strip():
                raise ValueError("required の各要素は path を持つ dict")
            item = dict(req)
            item["path"] = _norm_rel(req["path"], self.evidence_root)
            norm.append(item)
        _check_jsonable(norm, "required")
        body = json.dumps(norm, ensure_ascii=False, sort_keys=True,
                          allow_nan=False)
        return norm, body

    def pin_run(self, task_id, *, run_id, attempt_no, input_version, spec_hash,
                required) -> dict:
        """実行開始前に、完了時に検証する条件を台帳へ固定する (P0-06)。

        required は [{path(root からの相対), kind, min_size, schema,
        required_keys, required_columns, min_rows, required_substrings}]。
        同じ (task, run_id, attempt_no) の再固定は内容が同じときだけ冪等。
        実行ランナーは run(pin=...) で、実行開始 (intent 確定) と同じ
        トランザクションの中で固定できる (開始と固定が別々にならない)。
        """
        self._require_reconciled("証拠仕様を固定")
        norm, body = self._normalize_pin(run_id, attempt_no, input_version,
                                         spec_hash, required)
        current = self.get_task(task_id)
        if current["state"] == "done" or current.get("legacy_unverified"):
            # 完了済み・旧版未検証のタスクへ証拠仕様を後付けして、自作の証拠で
            # 旗を外す経路を塞ぐ (Astra第6回前監査 P0-5)。
            raise InvalidTransition(
                "完了済み・旧版未検証のタスクへ証拠仕様 (pin) を後付けできない")
        with self._write_txn() as conn:
            st = conn.execute("SELECT state FROM tasks WHERE task_id=?",
                              (task_id,)).fetchone()
            if st is not None and st["state"] == "done":
                raise InvalidTransition(
                    "完了済みのタスクへ証拠仕様 (pin) を後付けできない")
            # 実行開始後の初回固定は受け付けない (P0-06)。
            # 試行番号を増やして (attempt_no=2 等) 後付けする経路も塞ぐため、
            # 既存の pin が無い場合は、そのタスクに dispatching/unknown/confirmed な
            # 効果が1件でもあれば試行番号にかかわらず拒否する。
            exists = conn.execute(
                "SELECT 1 FROM run_pins WHERE task_id=? AND run_id=? "
                "AND attempt_no=?", (task_id, run_id, attempt_no)).fetchone()
            if exists is None:
                any_pin = conn.execute(
                    "SELECT 1 FROM run_pins WHERE task_id=? LIMIT 1",
                    (task_id,)).fetchone()
                # PRE-C02: 効果行が存在すれば状態を問わず (failed / intent
                # 含む) 初回 pin の後付けを拒否する。既存 pin がある場合も、
                # 既に実行された試行番号への pin 後付けは拒否する。
                if any_pin is None:
                    started = conn.execute(
                        "SELECT 1 FROM effects WHERE task_id=?",
                        (task_id,)).fetchone()
                else:
                    started = conn.execute(
                        "SELECT 1 FROM effects WHERE task_id=? AND attempts>=?",
                        (task_id, attempt_no)).fetchone()
                if started is not None:
                    raise InvalidTransition(
                        "実行開始後に証拠仕様 (pin) を後付け登録できない")
            return self._pin_in_txn(conn, task_id, run_id, attempt_no,
                                    input_version, spec_hash, norm, body)

    def _pin_in_txn(self, conn, task_id, run_id, attempt_no, input_version,
                    spec_hash, norm, body, effect_key: str = "") -> dict:
        # 完了済み・旧版未検証のタスクには、新規固定も既存 pin への操作の後付け
        # 束縛も行わない。Runner 経由の呼出しも pin_run と同じ検査をここで受ける
        # (Astra第6回追随 C-4 / OPUS6-C6)。完了前に束縛済みの同じ操作の
        # 冪等な再呼出しだけは変更0で通す。
        task_row = conn.execute(
            "SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        post_done = task_row is not None and (
            task_row["state"] == "done"
            or task_id in self._legacy_unverified_ids(conn))
        row = conn.execute(
            "SELECT * FROM run_pins WHERE task_id=? AND run_id=? "
            "AND attempt_no=?", (task_id, run_id, attempt_no)).fetchone()
        if post_done:
            same_bound = row is not None and effect_key \
                and (row["effect_key"] or "") == effect_key \
                and (row["input_version"], row["spec_hash"], row["required"]) \
                == (input_version, spec_hash, body)
            if not same_bound:
                raise InvalidTransition(
                    "完了済み・旧版未検証のタスクへ証拠仕様 (pin) の新規固定・"
                    "操作の後付け束縛はできない")
        if row is not None:
            if (row["input_version"], row["spec_hash"], row["required"]) \
                    != (input_version, spec_hash, body):
                raise InvalidTransition(
                    "同じ試行に異なる証拠仕様は固定できない")
            # pin と実際の操作は一対一 (Astra第5回 C-4)。実行開始時に操作
            # (effect_key) へ一度だけ束縛し、別の操作が同じ pin を使えない。
            bound = row["effect_key"] or ""
            if effect_key:
                if bound and bound != effect_key:
                    raise InvalidTransition(
                        "この証拠仕様 (pin) は別の操作に束縛済み")
                if not bound:
                    conn.execute(
                        "UPDATE run_pins SET effect_key=? WHERE id=? "
                        "AND effect_key=''", (effect_key, row["id"]))
                    row = conn.execute("SELECT * FROM run_pins WHERE id=?",
                                       (row["id"],)).fetchone()
            return self._pin_dict(row)
        # 実行開始後の別 run_id による条件差替えを禁止する (P0-06)。
        # 新しい固定を許すのは同じ run_id の後続試行 (attempt_no 増加) だけ。
        latest = conn.execute(
            "SELECT * FROM run_pins WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (task_id,)).fetchone()
        if latest is not None:
            if latest["run_id"] != run_id:
                raise InvalidTransition(
                    "実行開始後に別 run_id で証拠仕様を差し替えできない")
            if attempt_no <= int(latest["attempt_no"]):
                raise InvalidTransition(
                    "既存の試行以下の attempt_no で証拠仕様を再固定できない")
            if (latest["input_version"], latest["spec_hash"],
                    latest["required"]) != (input_version, spec_hash, body):
                raise InvalidTransition(
                    "再試行でも実行仕様・必須成果物を差し替えできない")
        conn.execute(
            "INSERT INTO run_pins(task_id,run_id,attempt_no,input_version,"
            "spec_hash,required,created_at,effect_key) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (task_id, run_id, attempt_no, input_version, spec_hash, body,
             float(self._clock()), effect_key or ""))
        self._append_event(conn, "KRN-01", "run_pinned", task_id,
                           payload={"run_id": run_id,
                                    "effect_key": effect_key or "",
                                    "attempt_no": attempt_no,
                                    "input_version": input_version,
                                    "spec_hash": spec_hash,
                                    "required": norm})
        row = conn.execute(
            "SELECT * FROM run_pins WHERE task_id=? AND run_id=? "
            "AND attempt_no=?", (task_id, run_id, attempt_no)).fetchone()
        return self._pin_dict(row)

    @staticmethod
    def _pin_dict(row) -> dict:
        d = dict(row)
        d["required"] = json.loads(d["required"])
        return d

    def get_run_pin(self, task_id, run_id: str, attempt_no: int) -> dict | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM run_pins WHERE task_id=? AND run_id=? "
                "AND attempt_no=?", (task_id, run_id, int(attempt_no))).fetchone()
        return self._pin_dict(row) if row else None

    def latest_run_pin(self, task_id) -> dict | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM run_pins WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task_id,)).fetchone()
        return self._pin_dict(row) if row else None

    def list_evidence_records(self, task_id: str | None = None) -> list[dict]:
        with self._read_conn() as conn:
            if task_id is None:
                rows = conn.execute(
                    "SELECT * FROM evidence_records ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM evidence_records WHERE task_id=? ORDER BY id",
                    (task_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- KRN-02 リース ------------------------------------------------------
    def acquire_lease(self, resource_id, worker_id, ttl_seconds,
                      now: float | None = None) -> Lease:
        """期限付きリース取得。競合時は変更0で LeaseRejected。

        同一ワーカーの再取得は同一epochで延長（冪等）。他者・失効後は
        epoch を単調増加させ、旧世代の書込を fencing する。
        """
        if float(ttl_seconds) <= 0:
            raise ValueError("ttl_seconds は正でなければならない")
        now = float(self._clock() if now is None else now)
        with self._write_txn() as conn:
            row = conn.execute("SELECT * FROM leases WHERE resource_id=?",
                               (resource_id,)).fetchone()
            if row and row["expires_at"] > now:
                if row["worker_id"] != worker_id:
                    raise LeaseRejected(
                        f"リース競合: {resource_id} は {row['worker_id']} が保持中")
                expires = now + float(ttl_seconds)
                conn.execute("UPDATE leases SET expires_at=? WHERE resource_id=?",
                             (expires, resource_id))
                self._append_event(conn, "KRN-02", "lease_renewed", resource_id,
                                   epoch=row["epoch"],
                                   payload={"worker_id": worker_id})
                return Lease(resource_id, worker_id, int(row["epoch"]),
                             row["token"], expires)
            epoch = int(row["epoch"]) + 1 if row else 1
            token = uuid.uuid4().hex
            expires = now + float(ttl_seconds)
            conn.execute(
                "INSERT INTO leases(resource_id,worker_id,epoch,token,expires_at)"
                " VALUES(?,?,?,?,?) ON CONFLICT(resource_id) DO UPDATE SET"
                " worker_id=excluded.worker_id, epoch=excluded.epoch,"
                " token=excluded.token, expires_at=excluded.expires_at",
                (resource_id, worker_id, epoch, token, expires))
            self._append_event(conn, "KRN-02", "lease_acquired", resource_id,
                               epoch=epoch, payload={"worker_id": worker_id})
            return Lease(resource_id, worker_id, epoch, token, expires)

    def _validate_lease(self, conn, lease: Lease, now: float | None = None) -> None:
        now = float(self._clock() if now is None else now)
        row = conn.execute("SELECT * FROM leases WHERE resource_id=?",
                           (lease.resource_id,)).fetchone()
        if row is None:
            raise LeaseRejected(f"リースなし: {lease.resource_id}")
        if int(row["epoch"]) != int(lease.epoch) or row["token"] != lease.token:
            raise StaleEpochError(
                f"旧世代書込を拒否: {lease.resource_id} "
                f"提示epoch={lease.epoch} 現在epoch={row['epoch']}")
        if row["expires_at"] <= now:
            raise LeaseRejected(f"リース失効: {lease.resource_id}")

    def validate_lease(self, lease: Lease) -> bool:
        with self._read_conn() as conn:
            self._validate_lease(conn, lease)
        return True

    def release_lease(self, lease: Lease) -> None:
        """解放。epoch は墓標として残し、次取得で単調増加させる。"""
        with self._write_txn() as conn:
            self._validate_lease(conn, lease)
            conn.execute(
                "UPDATE leases SET worker_id='', token='', expires_at=0"
                " WHERE resource_id=?", (lease.resource_id,))
            self._append_event(conn, "KRN-02", "lease_released",
                               lease.resource_id, epoch=lease.epoch)

    def current_epoch(self, resource_id) -> int:
        with self._read_conn() as conn:
            row = conn.execute("SELECT epoch FROM leases WHERE resource_id=?",
                               (resource_id,)).fetchone()
            return int(row[0]) if row else 0

    # -- work-queue.md 投影 -------------------------------------------------
    def render_work_queue(self, snapshot: dict | None = None) -> str:
        """台帳から決定的に生成する投影。同一台帳状態ではバイト一致する。
        snapshot を渡すと、その1時点の内容だけから生成する。"""
        snap = snapshot if snapshot is not None else self.read_snapshot()
        tasks = snap["tasks"]
        rev = snap["revision"]
        lines = ["# work-queue（KRN-01 台帳投影）", "",
                 f"revision: {rev}", f"tasks: {len(tasks)}", ""]
        for state in TASK_STATES:
            group = [t for t in tasks if t["state"] == state]
            if not group:
                continue
            group.sort(key=lambda t: (t["deadline"] is None,
                                      t["deadline"] or 0.0, t["task_id"]))
            lines += [f"## {state} ({len(group)})", "",
                      "| task_id | domain | title | deadline | depends_on |",
                      "|---|---|---|---|---|"]
            for t in group:
                title = str(t["title"]).replace("|", "\\|").replace("\n", " ")
                deadline = "" if t["deadline"] is None else f"{t['deadline']:.0f}"
                deps = ",".join(t["depends_on"])
                lines.append(f"| {t['task_id']} | {t['domain']} | {title} "
                             f"| {deadline} | {deps} |")
            lines.append("")
        return "\n".join(lines).rstrip("\n") + "\n"

    def write_projection(self, path) -> dict:
        """投影を原子的に書く（tmp + os.replace）。sha256 を返す。"""
        snap = self.read_snapshot()  # 本文と revision を同じ時点から作る
        text = self.render_work_queue(snap)
        data = text.encode()
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        tmp = os.path.join(directory, f".projection-{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return {"path": str(path), "sha256": sha256_hex(data), "size": len(data),
                "revision": snap["revision"], "counts": snap["counts"]}

    def verify_projection(self, path) -> bool:
        """投影ファイルが現在の台帳とバイト一致するか（修正Bの一致検査）。"""
        try:
            with open(path, "rb") as fh:
                actual = fh.read()
        except OSError:
            return False
        return actual == self.render_work_queue().encode()

    def counts_by_state(self, snapshot: dict | None = None) -> dict:
        if snapshot is not None:
            return dict(snapshot["counts"])
        return self.read_snapshot()["counts"]
