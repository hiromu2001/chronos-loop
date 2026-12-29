"""既存台帳の移行（レビュー第7節）。

- 閲覧処理からは自動移行しない。明示的な ``migrate_ledger`` / CLI
  ``migrate`` だけが書き換える。
- 移行前に SQLite のバックアップ機能で整合したコピーを作る（稼働中 WAL の
  主ファイルだけを複製しない）。
- 追加テーブル・索引だけを導入し、既存の件数・結果・イベント連鎖を変えない。
  2回目の実行は変更なし（バックアップも作らない）。
- 旧 ``intent`` / ``unknown`` は照合待ちとして残し、再実行しない。
  旧 ``done`` は証拠を確認できなければ「旧版・未再検証」として旗を立て、
  架空の検証情報を補わない。
- 失敗時は別パスへ復元して検証する（既存ファイルを上書きしない）。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable, Mapping

from .contracts.input_version import (
    InputVersionError, input_version, legacy_input_version,
)

SCHEMA_VERSION = 2
_REQUIRED_TABLES = {"tasks", "effects", "events"}

_DDL = [
    """CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS effect_attempts (
        effect_key TEXT NOT NULL,
        attempt_no INTEGER NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        input_version TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        result TEXT,
        epoch INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 0,
        origin TEXT NOT NULL DEFAULT 'legacy',
        created_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (effect_key, attempt_no))""",
    """CREATE TABLE IF NOT EXISTS legacy_version_map (
        legacy_hash TEXT PRIMARY KEY,
        input_version TEXT,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS evidence_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL DEFAULT '',
        attempt_no INTEGER NOT NULL DEFAULT 0,
        task_id TEXT NOT NULL DEFAULT '',
        input_version TEXT NOT NULL DEFAULT '',
        spec_hash TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT '',
        artifact_ref TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL DEFAULT '',
        sha256 TEXT NOT NULL DEFAULT '',
        bytes INTEGER NOT NULL DEFAULT 0,
        verifier_version TEXT NOT NULL DEFAULT '',
        verdict TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL DEFAULT 0,
        event_seq INTEGER NOT NULL DEFAULT 0,
        UNIQUE (task_id, input_version, artifact_ref, sha256))""",
    """CREATE TABLE IF NOT EXISTS legacy_task_flags (
        task_id TEXT PRIMARY KEY,
        flag TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_effect_attempts_task "
    "ON effect_attempts(task_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_records_task "
    "ON evidence_records(task_id, verdict)",
]
# 既に同名テーブルがある場合に不足列だけ足すための列定義。
_EXTRA_COLUMNS = {
    "effect_attempts": {
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "input_version": "TEXT NOT NULL DEFAULT ''",
        "result": "TEXT",
        "epoch": "INTEGER NOT NULL DEFAULT 0",
        "version": "INTEGER NOT NULL DEFAULT 0",
        "origin": "TEXT NOT NULL DEFAULT 'legacy'",
        "created_at": "REAL NOT NULL DEFAULT 0",
        "updated_at": "REAL NOT NULL DEFAULT 0",
    },
    "evidence_records": {
        "run_id": "TEXT NOT NULL DEFAULT ''",
        "attempt_no": "INTEGER NOT NULL DEFAULT 0",
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "input_version": "TEXT NOT NULL DEFAULT ''",
        "spec_hash": "TEXT NOT NULL DEFAULT ''",
        "kind": "TEXT NOT NULL DEFAULT ''",
        "artifact_ref": "TEXT NOT NULL DEFAULT ''",
        "path": "TEXT NOT NULL DEFAULT ''",
        "event_seq": "INTEGER NOT NULL DEFAULT 0",
        "sha256": "TEXT NOT NULL DEFAULT ''",
        "bytes": "INTEGER NOT NULL DEFAULT 0",
        "verifier_version": "TEXT NOT NULL DEFAULT ''",
        "verdict": "TEXT NOT NULL DEFAULT ''",
        "created_at": "REAL NOT NULL DEFAULT 0",
    },
}


class MigrationError(RuntimeError):
    """移行できない（対象なし・形式違い・整合性不良など）。"""


def _ro_connect(path: Path) -> sqlite3.Connection:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def schema_version_of(db_path: str | Path) -> int:
    """読取専用でスキーマ版を返す。DB が無ければ FileNotFoundError。

    閲覧で空DBを作らない（mode=ro）。旧版は 1 とみなす。
    """
    conn = _ro_connect(Path(db_path))
    try:
        if "schema_meta" not in _tables(conn):
            return 1
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        return int(row[0]) if row else 1
    finally:
        conn.close()


def _snapshot(conn) -> dict:
    tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    by_state = dict(conn.execute(
        "SELECT state, COUNT(*) FROM tasks GROUP BY state").fetchall())
    effects = [dict(r) for r in conn.execute(
        "SELECT effect_key, task_id, input_version, status, result, attempts "
        "FROM effects ORDER BY effect_key")]
    head = conn.execute(
        "SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    return {
        "tasks": tasks,
        "tasks_by_state": by_state,
        "effects": len(effects),
        "effects_by_status": _count_by(effects, "status"),
        "event_count": conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0],
        "event_head": head[0] if head else None,
        "_effects_rows": effects,
    }


def _count_by(rows, key) -> dict:
    out: dict[str, int] = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


def _integrity(conn) -> str:
    return str(conn.execute("PRAGMA integrity_check").fetchone()[0])


def _is_current(conn) -> bool:
    """移行済みで、追記すべき行も残っていないか（2回目を変更なしにする）。"""
    tables = _tables(conn)
    if not {"schema_meta", "effect_attempts", "legacy_version_map",
            "evidence_records", "legacy_task_flags"} <= tables:
        return False
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    if not row or int(row[0]) != SCHEMA_VERSION:
        return False
    missing_attempts = conn.execute(
        "SELECT COUNT(*) FROM effects e WHERE NOT EXISTS ("
        " SELECT 1 FROM effect_attempts a WHERE a.effect_key = e.effect_key)"
    ).fetchone()[0]
    if missing_attempts:
        return False
    unverified_done = conn.execute(
        "SELECT COUNT(*) FROM tasks t WHERE t.state='done' AND NOT EXISTS ("
        " SELECT 1 FROM evidence_records v WHERE v.task_id = t.task_id"
        " AND v.verdict='verified') AND NOT EXISTS ("
        " SELECT 1 FROM legacy_task_flags f WHERE f.task_id = t.task_id)"
    ).fetchone()[0]
    return unverified_done == 0


def _backup(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    dest = backup_dir / f"{db_path.stem}.pre-migration-{stamp}.sqlite"
    n = 1
    while dest.exists():
        dest = backup_dir / f"{db_path.stem}.pre-migration-{stamp}-{n}.sqlite"
        n += 1
    src = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return dest


def migrate_ledger(db_path: str | Path, backup_dir: str | Path | None = None,
                   legacy_payloads: Iterable[Mapping] | None = None,
                   clock=time.time) -> dict:
    """旧台帳を現行スキーマへ移行する。冪等で、結果・履歴を変えない。

    legacy_payloads: 旧入力そのものが分かる場合だけ渡す。旧版ハッシュと
    新版入力版の対応を永続化し、多対一の衝突は保留（held）として残す。
    """
    path = Path(db_path)
    if not path.is_file():
        raise MigrationError(f"移行対象の台帳がありません: {path}")
    # まず読取専用で形式と整合性を確認する（壊れたDBへ書かない）。
    conn = _ro_connect(path)
    try:
        missing = _REQUIRED_TABLES - _tables(conn)
        if missing:
            raise MigrationError(
                f"台帳の必須テーブルがありません: {sorted(missing)}")
        integrity = _integrity(conn)
        if integrity != "ok":
            raise MigrationError(f"integrity_check 不良: {integrity}")
        before = _snapshot(conn)
        already = _is_current(conn) and not legacy_payloads
    finally:
        conn.close()
    report = {
        "db": str(path),
        "schema_version_before": schema_version_of(path),
        "schema_version_after": SCHEMA_VERSION,
        "changed": False,
        "backup": None,
        "tasks": before["tasks"],
        "tasks_by_state": before["tasks_by_state"],
        "effects": before["effects"],
        "effects_by_status": before["effects_by_status"],
        "needs_reconcile": sum(
            before["effects_by_status"].get(s, 0)
            for s in ("intent", "unknown", "dispatching")),
        "event_count": before["event_count"],
        "event_head": before["event_head"],
        "integrity_check": integrity,
        "legacy_mapped": 0,
        "legacy_held": [],
        "legacy_unverified_done": 0,
        "attempts_backfilled": 0,
    }
    if already:
        return report

    backup = _backup(path, Path(backup_dir) if backup_dir
                     else path.parent / "backups")
    report["backup"] = str(backup)
    now = float(clock())
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for ddl in _DDL:
                conn.execute(ddl)
            for table, columns in _EXTRA_COLUMNS.items():
                have = _columns(conn, table)
                for name, decl in columns.items():
                    if name not in have:
                        conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            # 試行の backfill: 旧 effects の試行番号・状態・結果をそのまま残す。
            for row in before["_effects_rows"]:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO effect_attempts(effect_key,"
                    "attempt_no,task_id,input_version,status,result,origin,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,'legacy',?,?)",
                    (row["effect_key"], max(int(row["attempts"] or 0), 1),
                     row["task_id"], row["input_version"], row["status"],
                     row["result"], now, now))
                report["attempts_backfilled"] += cur.rowcount
            # 旧 done は証拠が確認できなければ未再検証として旗を立てる。
            cur = conn.execute(
                "INSERT OR IGNORE INTO legacy_task_flags(task_id,flag,reason,"
                "updated_at) SELECT t.task_id,'legacy_unverified',"
                "'旧版で完了。証拠を再検証できていない',? FROM tasks t "
                "WHERE t.state='done' AND NOT EXISTS (SELECT 1 FROM "
                "evidence_records v WHERE v.task_id=t.task_id AND "
                "v.verdict='verified')", (now,))
            report["legacy_unverified_done"] = cur.rowcount
            # 旧版→新版の対応表（元入力が分かる場合だけ）。
            for payload in legacy_payloads or ():
                try:
                    old = legacy_input_version(payload)
                    new = input_version(payload)
                except (InputVersionError, TypeError, ValueError) as exc:
                    report["legacy_held"].append(
                        {"legacy_hash": None, "reason": f"入力を正規化できない: {exc}"})
                    continue
                existing = conn.execute(
                    "SELECT input_version,status FROM legacy_version_map "
                    "WHERE legacy_hash=?", (old,)).fetchone()
                if existing and existing["status"] == "mapped" \
                        and existing["input_version"] != new:
                    conn.execute(
                        "UPDATE legacy_version_map SET status='held',"
                        "reason='多対一の衝突: 別の入力版へ対応済み',"
                        "updated_at=? WHERE legacy_hash=?", (now, old))
                    report["legacy_held"].append(
                        {"legacy_hash": old, "reason": "多対一の衝突"})
                    continue
                conn.execute(
                    "INSERT INTO legacy_version_map(legacy_hash,input_version,"
                    "status,reason,updated_at) VALUES(?,?,'mapped','',?) "
                    "ON CONFLICT(legacy_hash) DO UPDATE SET "
                    "input_version=excluded.input_version,status='mapped',"
                    "reason='',updated_at=excluded.updated_at",
                    (old, new, now))
                report["legacy_mapped"] += 1
            conn.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        # 移行後の照合: 件数・結果・履歴が変わっていないこと。
        after = _snapshot(conn)
        if _integrity(conn) != "ok":
            raise MigrationError("移行後の integrity_check が不良です。"
                                 f"バックアップ: {backup}")
        for key in ("tasks", "effects", "event_count", "event_head"):
            if after[key] != before[key]:
                raise MigrationError(
                    f"移行で {key} が変わりました: {before[key]} -> {after[key]}。"
                    f"バックアップ: {backup}")
        if after["_effects_rows"] != before["_effects_rows"]:
            raise MigrationError(
                f"移行で effects の結果が変わりました。バックアップ: {backup}")
        dup = conn.execute(
            "SELECT COUNT(*) FROM (SELECT effect_key FROM effects "
            "GROUP BY effect_key HAVING COUNT(*) > 1)").fetchone()[0]
        if dup:
            raise MigrationError(f"effect_key の重複が {dup} 件あります")
    finally:
        conn.close()
    report["changed"] = True
    report["schema_version_after"] = schema_version_of(path)
    return report


def unresolved_effects(db_path: str | Path) -> list[dict]:
    """照合待ち（intent/unknown/dispatching）の操作一覧。読取専用。"""
    conn = _ro_connect(Path(db_path))
    try:
        if "effects" not in _tables(conn):
            return []
        rows = conn.execute(
            "SELECT effect_key,task_id,input_version,status,attempts "
            "FROM effects WHERE status IN ('intent','unknown','dispatching') "
            "ORDER BY task_id,effect_key").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def restore_to_separate_path(backup_path: str | Path, dest_path: str | Path,
                             current_db: str | Path | None = None) -> dict:
    """バックアップを別パスへ復元して検証する。既存ファイルは上書きしない。

    切替後に発生した新規操作を失わないよう、復元側と現在側の未解決操作を
    並べて返す（どちらを正とするかは人が判断する）。
    """
    backup, dest = Path(backup_path), Path(dest_path)
    if not backup.is_file():
        raise MigrationError(f"バックアップがありません: {backup}")
    if dest.exists():
        raise MigrationError(f"復元先が既に存在します（上書きしません）: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    conn = _ro_connect(dest)
    try:
        integrity = _integrity(conn)
        snap = _snapshot(conn) if _REQUIRED_TABLES <= _tables(conn) else None
    finally:
        conn.close()
    if integrity != "ok":
        raise MigrationError(f"復元後の integrity_check が不良です: {integrity}")
    return {
        "backup": str(backup),
        "restored_to": str(dest),
        "integrity_check": integrity,
        "tasks": snap["tasks"] if snap else None,
        "effects": snap["effects"] if snap else None,
        "unresolved_in_backup": unresolved_effects(dest),
        "unresolved_in_current": (unresolved_effects(current_db)
                                  if current_db else []),
    }


def load_legacy_payloads(path: str | Path) -> list:
    """旧入力ペイロード一覧（JSON配列）を読む。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise MigrationError("legacy payloads はJSON配列であること")
    return data
