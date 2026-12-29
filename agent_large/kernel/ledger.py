"""KRN-01 統合状態台帳 + KRN-02 世代リース排他。

SQLite WAL を単一正本とし、全状態遷移をハッシュ連鎖イベントへ追記する。
work-queue.md は台帳からの決定的投影（事前レビュー修正B: 二重書き期間の一致検査に使う）。
旧世代（epoch不一致・失効・トークン不一致）の書き込みは拒否し、変更0を守る
（拒否経路ではイベントも書かない）。

Public Core: 個人情報・認証情報・機微な行データ・制限付き配布データ を含めない。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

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
    updated_at REAL NOT NULL
);
"""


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


def _validate_evidence(evidence) -> list:
    """done 遷移には検証済み証拠（sha256付き）が最低1件必要。"""
    if not evidence:
        raise EvidenceRequired("done には証拠が必須（証拠なし完了禁止）")
    items = []
    for ev in evidence:
        if hasattr(ev, "__dataclass_fields__"):
            ev = {k: getattr(ev, k) for k in ev.__dataclass_fields__}
        if not isinstance(ev, dict):
            raise EvidenceRequired(f"証拠はdict/Evidenceであること: {ev!r}")
        digest = str(ev.get("sha256", ""))
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
            raise EvidenceRequired("証拠には64桁hexのsha256が必須")
        items.append(ev)
    if not any(ev.get("verified") for ev in items):
        raise EvidenceRequired("検証済み（verified=True）の証拠が最低1件必須")
    return items


class Ledger:
    """KRN-01/02。接続は操作ごとに開き、書込は BEGIN IMMEDIATE で直列化する。

    これにより複数プロセス/スレッドからの並行書込でもハッシュ連鎖が分岐しない。
    """

    def __init__(self, db_path: str, clock=time.time):
        self.db_path = str(db_path)
        self._clock = clock
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        # :memory: は接続ごとに別DBになるため単一接続を保持する
        self._mem = self._connect() if self.db_path == ":memory:" else None
        # executescript は暗黙コミットするため _write_txn の外で実行する
        conn = self._mem or self._connect()
        try:
            conn.executescript(_SCHEMA)
        finally:
            if self._mem is None:
                conn.close()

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
             json.dumps(payload, ensure_ascii=False, sort_keys=True),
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
        return d

    def create_task(self, task_id, title, domain="", state="ready",
                    depends_on=(), deadline=None, expected_value=1.0,
                    burden_reduction=1.0, cost=1.0, payload=None) -> dict:
        if not task_id or not str(task_id).strip():
            raise ValueError("task_id は必須")
        if state not in TASK_STATES:
            raise ValueError(f"未知の状態: {state}")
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
                "expected_value,burden_reduction,cost,payload,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, title, domain, state, json.dumps(deps), deadline,
                 float(expected_value), float(burden_reduction), float(cost),
                 json.dumps(payload, ensure_ascii=False, sort_keys=True), now, now))
            ev = self._append_event(conn, "KRN-01", "task_created", task_id,
                                    payload={"state": state, "domain": domain})
            conn.execute("UPDATE tasks SET revision=? WHERE task_id=?",
                         (self._seq_of(conn, ev), task_id))
        return self.get_task(task_id)

    @staticmethod
    def _seq_of(conn, ev: Event) -> int:
        return int(conn.execute("SELECT seq FROM events WHERE event_id=?",
                                (ev.event_id,)).fetchone()[0])

    def get_task(self, task_id) -> dict:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                               (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(f"タスクなし: {task_id}")
        return self._task_dict(row)

    def find_task(self, task_id) -> dict | None:
        try:
            return self.get_task(task_id)
        except TaskNotFound:
            return None

    def list_tasks(self, state=None, domain=None) -> list[dict]:
        sql, args = "SELECT * FROM tasks WHERE 1=1", []
        if state is not None:
            sql += " AND state=?"; args.append(state)
        if domain is not None:
            sql += " AND domain=?"; args.append(domain)
        sql += " ORDER BY task_id"
        with self._read_conn() as conn:
            return [self._task_dict(r) for r in conn.execute(sql, args).fetchall()]

    def transition(self, task_id, new_state, *, lease: Lease | None = None,
                   evidence=None, payload=None, component="KRN-01") -> dict:
        """状態遷移。lease 指定時は世代検証を同一トランザクション内で行い、
        旧世代なら変更0で拒否する。done は検証済み証拠必須。同状態は冪等no-op。"""
        if new_state not in TASK_STATES:
            raise ValueError(f"未知の状態: {new_state}")
        ev_items = _validate_evidence(evidence) if new_state == "done" else None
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
            now = float(self._clock())
            conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE task_id=?",
                         (new_state, now, task_id))
            body = {"from": cur, "to": new_state}
            if ev_items is not None:
                body["evidence"] = ev_items
            if payload:
                _check_jsonable(payload, "transition payload")
                body["detail"] = payload
            ev = self._append_event(conn, component, "task_transition", task_id,
                                    epoch=lease.epoch if lease else 0, payload=body)
            conn.execute("UPDATE tasks SET revision=? WHERE task_id=?",
                         (self._seq_of(conn, ev), task_id))
        return self.get_task(task_id)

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
    def render_work_queue(self) -> str:
        """台帳から決定的に生成する投影。同一台帳状態ではバイト一致する。"""
        tasks = self.list_tasks()
        rev = self.revision()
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
        text = self.render_work_queue()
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
                "revision": self.revision()}

    def verify_projection(self, path) -> bool:
        """投影ファイルが現在の台帳とバイト一致するか（修正Bの一致検査）。"""
        try:
            with open(path, "rb") as fh:
                actual = fh.read()
        except OSError:
            return False
        return actual == self.render_work_queue().encode()

    def counts_by_state(self) -> dict:
        counts = {s: 0 for s in TASK_STATES}
        for t in self.list_tasks():
            counts[t["state"]] += 1
        return counts
