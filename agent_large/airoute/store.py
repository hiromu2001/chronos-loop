"""AIR-01 原文保存と再審バックログ。

プロンプト・回答は要約で置き換えず原文のまま保存し、SHA-256 で照合する。
上位モデルをスキップして進めた判定は再審バックログへ登録し、解除後に
上位が事後監査できるようにする。個人情報は呼び出し側で入れない前提で、
本モジュールは渡された文字列をそのまま扱う (DLP は SAF トラック担当)。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..contracts.types import sha256_hex
from ..publish.excludes import private_store_path


@dataclass
class TranscriptRecord:
    record_id: str
    ts: float
    task_kind: str
    model_key: str
    effort: str
    prompt_path: str
    answer_path: str
    prompt_sha256: str
    answer_sha256: str
    meta: dict = field(default_factory=dict)

    def verify_files(self) -> bool:
        for path, digest in ((self.prompt_path, self.prompt_sha256),
                             (self.answer_path, self.answer_sha256)):
            p = Path(path)
            if not p.is_file() or sha256_hex(p.read_bytes()) != digest:
                return False
        return True


class TranscriptStore:
    """原文を <root>/<id>-prompt.md / <id>-answer.md + index.jsonl に保存。"""

    def __init__(self, root, *, trusted_root=None):
        # PRE-C09: 保存先は信頼済み非公開ルート配下だけ。未指定は拒否。
        self.root = private_store_path(root, "transcripts",
                                       trusted_root=trusted_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.jsonl"

    def save(self, *, prompt: str, answer: str, task_kind: str = "",
             model_key: str = "", effort: str = "", meta: dict | None = None,
             ts: float | None = None) -> TranscriptRecord:
        record_id = uuid.uuid4().hex
        prompt_path = self.root / f"{record_id}-prompt.md"
        answer_path = self.root / f"{record_id}-answer.md"
        prompt_bytes, answer_bytes = prompt.encode(), answer.encode()
        # 原文そのまま (改行・空白を一切加工しない)
        prompt_path.write_bytes(prompt_bytes)
        answer_path.write_bytes(answer_bytes)
        record = TranscriptRecord(
            record_id=record_id, ts=time.time() if ts is None else ts,
            task_kind=task_kind, model_key=model_key, effort=effort,
            prompt_path=str(prompt_path), answer_path=str(answer_path),
            prompt_sha256=sha256_hex(prompt_bytes),
            answer_sha256=sha256_hex(answer_bytes), meta=dict(meta or {}))
        with self.index_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(record), ensure_ascii=False, sort_keys=True) + "\n")
        return record

    def records(self) -> list[TranscriptRecord]:
        if not self.index_path.is_file():
            return []
        out = []
        for line in self.index_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(TranscriptRecord(**json.loads(line)))
        return out


@dataclass
class BacklogEntry:
    entry_id: str
    ts: float
    task_kind: str
    skipped_model: str        # 上限等で飛ばした上位モデル
    used_model: str           # 代替で進めたモデル
    reason: str
    available_at: float | None = None   # 上位の解除予定 (epoch)
    transcript_id: str = ""
    status: str = "pending"   # pending / done
    done_ts: float | None = None
    note: str = ""
    # AST-03: kind="rereview" は上位を飛ばして下位で成功した後の事後監査、
    # kind="recheck" は必須モデルが使えず保留した作業の再確認予約。
    kind: str = "rereview"
    next_check_at: float | None = None
    revision: int = 0
    auto_start: str = "not_guaranteed"   # 予約の保存は自動起動の保証ではない


class RereviewBacklog:
    """judge-rereview-backlog 相当。追記型 JSONL、完了は状態更新行で表す。"""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def add(self, *, task_kind: str, skipped_model: str, used_model: str,
            reason: str, available_at: float | None = None,
            transcript_id: str = "", ts: float | None = None) -> BacklogEntry:
        entry = BacklogEntry(
            entry_id=uuid.uuid4().hex, ts=time.time() if ts is None else ts,
            task_kind=task_kind, skipped_model=skipped_model,
            used_model=used_model, reason=reason,
            available_at=available_at, transcript_id=transcript_id)
        self._append({"op": "add", **asdict(entry)})
        return entry

    def _append(self, row: dict) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    def entries(self) -> list[BacklogEntry]:
        if not self.path.is_file():
            return []
        by_id: dict[str, BacklogEntry] = {}
        order: list[str] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            op = row.pop("op", "add")
            if op == "add":
                entry = BacklogEntry(**row)
                by_id[entry.entry_id] = entry
                order.append(entry.entry_id)
            elif op == "done" and row.get("entry_id") in by_id:
                e = by_id[row["entry_id"]]
                e.status, e.done_ts, e.note = "done", row.get("done_ts"), row.get("note", "")
            elif op == "reschedule" and row.get("entry_id") in by_id:
                # 解除予定が訂正されたら、保存済みの期限を置き換える (AST-03)。
                e = by_id[row["entry_id"]]
                if e.status == "pending":
                    e.available_at = row.get("available_at")
                    e.next_check_at = row.get("next_check_at")
                    e.revision = int(row.get("revision") or e.revision + 1)
                    if row.get("note"):
                        e.note = str(row["note"])
        return [by_id[i] for i in order]

    def pending(self, *, due_before: float | None = None) -> list[BacklogEntry]:
        out = [e for e in self.entries() if e.status == "pending"]
        if due_before is not None:
            out = [e for e in out
                   if e.available_at is None or e.available_at <= due_before]
        return out

    def mark_done(self, entry_id: str, *, note: str = "",
                  ts: float | None = None) -> bool:
        if entry_id not in {e.entry_id for e in self.pending()}:
            return False
        self._append({"op": "done", "entry_id": entry_id,
                      "done_ts": time.time() if ts is None else ts, "note": note})
        return True

    # --- AST-03 再確認予約 ------------------------------------------------
    def add_recheck(self, *, task_kind: str, model: str, reason: str,
                    next_check_at: float, ts: float | None = None
                    ) -> BacklogEntry:
        """必須モデルが使えず保留した作業の再確認を、永続的に予約する。

        同じ (作業種別, モデル) の未完了予約があれば、新しく作らず期限だけ
        更新する（保留のたびに増殖しない）。予約の保存は、自動起動の保証では
        ない。次回の起動・巡回で ``due_rechecks`` を必ず確認する前提。"""
        now = time.time() if ts is None else ts
        next_check_at = float(next_check_at)
        for e in self.pending():
            if e.kind == "recheck" and e.task_kind == task_kind \
                    and e.skipped_model == model:
                if e.next_check_at != next_check_at or e.reason != reason:
                    self._append({"op": "reschedule", "entry_id": e.entry_id,
                                  "available_at": next_check_at,
                                  "next_check_at": next_check_at,
                                  "revision": e.revision + 1, "note": reason})
                    e.available_at = e.next_check_at = next_check_at
                    e.revision += 1
                    e.reason = reason
                return e
        entry = BacklogEntry(
            entry_id=uuid.uuid4().hex, ts=now, task_kind=task_kind,
            skipped_model=model, used_model="", reason=reason,
            available_at=next_check_at, kind="recheck",
            next_check_at=next_check_at)
        self._append({"op": "add", **asdict(entry)})
        return entry

    def reschedule(self, entry_id: str, *, available_at: float | None,
                   note: str = "") -> bool:
        """保存済みの期限を訂正値へ置き換える。未完了の予約だけ。"""
        for e in self.pending():
            if e.entry_id == entry_id:
                if e.available_at == available_at:
                    return False
                self._append({"op": "reschedule", "entry_id": entry_id,
                              "available_at": available_at,
                              "next_check_at": available_at,
                              "revision": e.revision + 1, "note": note})
                return True
        return False

    def due_rechecks(self, *, now: float) -> list[BacklogEntry]:
        return [e for e in self.pending(due_before=now) if e.kind == "recheck"]
