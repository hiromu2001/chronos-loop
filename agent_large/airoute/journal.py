"""外部実行の操作ジャーナル (P0-04): 送信前に操作意図を永続化する。

送信 (実行器の呼出) の前に ``intent`` を書き、結果が確定してから
``completed`` / ``not_sent`` に更新する。送信後に強制終了しても ``intent`` が残る
ため、再開した別プロセスは「送信したかもしれない」操作として扱い、再送・代替を
しない。保存するのはダイジェストと状態だけで、本文・回答・例外文字列は保存しない。

状態:
  intent    実行器を呼ぶ直前 (呼出後に落ちたら結果不明として扱う)
  unknown   送信後に結果が不明と分かった (照合まで再送・代替しない)
  completed 結果を受け取った
  not_sent  未送信・未処理が確実 (再試行・代替してよい)
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path

UNRESOLVED = ("intent", "unknown")
STATES = ("intent", "unknown", "completed", "not_sent")


class JournalError(RuntimeError):
    pass


def _proc_start(pid: int) -> str:
    """プロセスの開始時刻識別 (pid再利用の判別用)。取得不能なら空文字。"""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", "replace")
        return raw.rsplit(")", 1)[1].split()[19]
    except Exception:
        return ""


def _owner_now() -> dict:
    pid = os.getpid()
    return {"pid": pid, "start": _proc_start(pid),
            "host": socket.gethostname()}


def owner_alive(owner) -> bool:
    """予約した所有者が生存している (または生存を否定できない) か。

    同一ホストで pid が存在し開始時刻も一致すれば生存。別ホスト・所有者情報なし・
    判定不能は「生存を否定できない」として True (生きている予約を解除しない)。"""
    if not isinstance(owner, dict) or not owner.get("pid"):
        return True
    if owner.get("host") != socket.gethostname():
        return True
    pid = int(owner["pid"])
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True
    start = _proc_start(pid)
    if owner.get("start") and start and owner["start"] != start:
        return False   # pid が別プロセスに再利用された
    return True


# 未適用証拠の検証器の登録簿 (Astra第5回 C-2②)。``verified_by`` は自己申告の
# 文字列ではなく、信頼済みの組み込み処理が登録した検証器の名前でなければならず、
# その検証器が記録・証拠を実際に確認して True を返したときだけ未適用と認める。
_UNAPPLIED_VERIFIERS: dict = {}


def register_unapplied_verifier(name: str, fn) -> None:
    """未適用証拠の検証器を登録する。登録できるのは信頼済みの組み込み処理だけ
    (execgate の TRUSTED_LOCAL_MODULES。ローカル実行器の登録と同じ権限)。"""
    from .execgate import _frame_trusted, require_trusted_local_fn
    try:
        trusted = _frame_trusted(sys._getframe(1))
    except Exception:  # pragma: no cover
        trusted = False
    if not trusted:
        # 呼出元は名前 (__name__) だけでなく実ファイルの場所も照合する
        # (exec した文字列などの名前偽装を通さない。Astra第6回前監査 P1-1)。
        raise PermissionError("検証器の登録は信頼済みの組み込み処理だけ")
    if not name or not callable(fn):
        raise ValueError("検証器の名前と関数が必要")
    # 登録する関数自身も、信頼済みモジュールの実ファイルで定義されたものだけ
    # (ローカル実行器の登録 mark_local と同じ検査。信頼済みの呼出元が、外部の
    # 関数・exec で作った関数・属性を差し込んだ呼出可能オブジェクトを渡して
    # 検証器にする経路を塞ぐ。OPUS6-C9)。
    require_trusted_local_fn(fn, depth=3)
    _UNAPPLIED_VERIFIERS[str(name)] = fn


def evidence_binds(rec: dict, op_id: str, evidence) -> bool:
    """未適用の根拠が、この操作・試行・予約・本文・宛先に束縛された検証済み証拠か。

    文字列や辞書の一部だけの自己申告は根拠にしない。``applied`` が明示的に
    False で、op_id・試行番号・予約ID・本文ダイジェスト・宛先が記録と一致し、
    確認者 (verified_by) が登録済みの検証器で、その検証器が確認したものだけ。"""
    if not isinstance(evidence, dict):
        return False
    if evidence.get("applied") is not False:
        return False
    verifier = _UNAPPLIED_VERIFIERS.get(str(evidence.get("verified_by") or ""))
    if verifier is None:
        return False
    if str(evidence.get("op_id")) != str(op_id):
        return False
    if evidence.get("attempt") != rec.get("attempts"):
        return False
    if not rec.get("reservation_id") \
            or evidence.get("reservation_id") != rec.get("reservation_id"):
        return False
    if str(evidence.get("body_sha256") or "") != str(rec.get("body_sha256") or ""):
        return False
    if str(evidence.get("target") or "") != str(rec.get("target") or ""):
        return False
    try:
        return verifier(dict(rec), str(op_id), dict(evidence)) is True
    except Exception:
        return False


def _evidence_present(evidence) -> bool:
    """None・空文字・空の辞書を根拠とみなさない (None の文字列化で通さない)。"""
    if evidence is None or isinstance(evidence, bool):
        return False
    if isinstance(evidence, dict):
        return bool(evidence)
    return bool(str(evidence).strip())


class OperationJournal:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._clock = clock

    # -- 内部 ------------------------------------------------------------
    def _locked(self):
        journal = self

        class _Lock:
            def __enter__(self_inner):
                journal.path.parent.mkdir(parents=True, exist_ok=True)
                self_inner.fd = os.open(journal._lock_path,
                                        os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(self_inner.fd, fcntl.LOCK_EX)
                return self_inner

            def __exit__(self_inner, *exc):
                try:
                    fcntl.flock(self_inner.fd, fcntl.LOCK_UN)
                finally:
                    os.close(self_inner.fd)
        return _Lock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # 破損を「記録なし」にしない。保留に倒す。
            raise JournalError("operation journal is corrupt") from exc
        if not isinstance(data, dict):
            raise JournalError("operation journal is corrupt")
        for rec in data.values():
            # 未知の状態は「記録なし」にも「再実行可」にもしない (厳格拒否)
            if not isinstance(rec, dict) or rec.get("state") not in STATES:
                raise JournalError("operation journal has an invalid record")
        return data

    def _save(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=".journal-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            # 置換後に親ディレクトリを同期してから送信へ進む (P0-04)。
            dfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- 操作 ------------------------------------------------------------
    def reserve(self, op_id: str, *, body_sha256: str = "", target: str = "",
                stage: str = "", exclusive_prefix: str = "",
                inflight_prefix: str = "") -> dict:
        """送信前の予約。予約ID・試行番号を1回の排他更新で払い出す (P0-04)。

        戻り値: {"before": 記録前の状態, "attempt": 試行番号, "reservation_id": 予約ID}。
        before が 'new' / 'not_sent' のときだけ新しい予約を書いた。それ以外
        ('intent' / 'unknown' / 'completed' / 'conflict' / 'sibling_completed') は
        何も書かず、呼び出し側は送らない。予約と試行番号の取得が別の読取りに
        ならないので、照合処理が間に入っても別試行の番号を取り違えない。"""
        op_id = str(op_id)
        with self._locked():
            data = self._load()
            rec = data.get(op_id)
            denied = {"attempt": 0, "reservation_id": ""}
            if exclusive_prefix:
                for other, other_rec in data.items():
                    if other != op_id and other.startswith(exclusive_prefix) \
                            and other_rec.get("state") in UNRESOLVED:
                        return {"before": "conflict", **denied}
            if inflight_prefix:
                # 同じ工程 (本文・候補が違っても) に実行中・結果不明の操作が
                # ある間は、別の本文で並行実行しない (Astra第6回前監査 P1-3/P1-4)。
                for other, other_rec in data.items():
                    if other != op_id and other.startswith(inflight_prefix) \
                            and other_rec.get("state") in UNRESOLVED:
                        return {"before": "conflict", **denied}
            if rec is not None and rec.get("state") != "not_sent":
                return {"before": str(rec.get("state")), **denied}
            if rec is not None and (
                    str(rec.get("body_sha256") or "") != str(body_sha256 or "")
                    or str(rec.get("target") or "") != str(target or "")
                    or str(rec.get("stage") or "") != str(stage or "")):
                # 未送信に戻った操作IDの再予約でも、本文・宛先・工程を変えられない
                # (別の内容を同じ操作IDで送る抜け道を塞ぐ。Astra第6回前監査 P1-4)。
                return {"before": "conflict", **denied}
            if exclusive_prefix:
                for other, other_rec in data.items():
                    if other != op_id and other.startswith(exclusive_prefix) \
                            and other_rec.get("state") == "completed":
                        return {"before": "sibling_completed", **denied}
            attempts = int(rec.get("attempts", 0)) + 1 if rec else 1
            rid = "rsv-" + uuid.uuid4().hex[:20]
            data[op_id] = {"state": "intent", "attempts": attempts,
                           "reservation_id": rid, "owner": _owner_now(),
                           "body_sha256": body_sha256, "target": target,
                           "stage": stage, "updated_at": float(self._clock())}
            self._save(data)
            return {"before": "not_sent" if rec else "new",
                    "attempt": attempts, "reservation_id": rid}

    def begin(self, op_id: str, *, body_sha256: str = "", target: str = "",
              stage: str = "", exclusive_prefix: str = "",
              inflight_prefix: str = "") -> str:
        """``reserve`` の「記録前の状態」だけを返す互換入口。

        完了済みの操作は再実行しない。もう一度実行するには新しい操作IDを使う。
        'sibling_completed' は exclusive_prefix の下に完了済みの兄弟操作がある
        とき (同じ工程が別候補ですでに完了)。候補を変えても完了済みの工程は
        再送しない (候補非依存の業務操作。P0-04)。"""
        return self.reserve(op_id, body_sha256=body_sha256, target=target,
                            stage=stage,
                            exclusive_prefix=exclusive_prefix,
                            inflight_prefix=inflight_prefix)["before"]

    def mark(self, op_id: str, state: str, *, error_type: str = "",
             reason: str = "", attempt: int | None = None,
             reservation_id: str = "") -> bool:
        """intent から確定状態へ進める内部遷移専用 (PRE-C07)。

        試行番号と予約IDの両方が現在の記録と一致しなければ変更しない。
        unknown からの遷移は mark では行わない (証拠なしに not_sent /
        completed へ戻して再予約可能にしない)。unknown の解決は
        evidence 必須の resolve / reconcile 経路だけ。"""
        if state not in STATES or state == "intent":
            raise ValueError(f"不正な状態: {state!r}")
        if type(attempt) is not int or attempt < 1 or not reservation_id:
            raise ValueError(
                "mark には試行番号 (attempt) と予約ID (reservation_id) が必須")
        op_id = str(op_id)
        with self._locked():
            data = self._load()
            rec = data.get(op_id)
            if rec is None or rec.get("state") != "intent":
                return False
            if int(rec.get("attempts", 0)) != attempt:
                return False
            if rec.get("reservation_id") != reservation_id:
                return False
            rec.update({"state": state, "updated_at": float(self._clock()),
                        "error_type": str(error_type)[:80],
                        "reason": str(reason)[:80]})
            data[op_id] = rec
            self._save(data)
            return True

    def resolve(self, op_id: str, outcome: str, *, evidence=None,
                attempt: int | None = None, reservation_id: str = "") -> bool:
        """照合の結果を反映する (outcome: completed / not_sent)。unknown だけ対象。

        未適用 (not_sent) への変更は、この操作・試行・本文・宛先に束縛された検証済み
        証拠 (``evidence_binds``) が必須。attempt は現在の試行番号と一致すること。"""
        if outcome not in ("completed", "not_sent"):
            raise ValueError("outcome は completed か not_sent")
        if attempt is None:
            raise ValueError("照合には対象の試行番号 (attempt) が必要")
        if not reservation_id:
            raise ValueError("照合には対象の予約ID (reservation_id) が必要")
        with self._locked():
            data = self._load()
            rec = data.get(str(op_id))
            if rec is None or rec.get("state") != "unknown":
                return False
            if int(rec.get("attempts", 0)) != int(attempt) \
                    or rec.get("reservation_id") != reservation_id:
                return False
            if outcome == "not_sent" and not evidence_binds(rec, op_id, evidence):
                raise ValueError("未適用への変更には対象に束縛された検証済み証拠が必要")
            if outcome == "completed" and not _evidence_present(evidence):
                raise ValueError("完了への変更にも照合の根拠 (evidence) が必要")
            rec["state"] = outcome
            rec["reconciled_by"] = hashlib.sha256(
                json.dumps(evidence, sort_keys=True, default=str)
                .encode("utf-8")).hexdigest()
            rec["updated_at"] = float(self._clock())
            data[str(op_id)] = rec
            self._save(data)
            return True

    def reconcile(self, op_id: str, outcome: str, *, evidence, attempt: int,
                  reservation_id: str) -> bool:
        """強制終了後に残った intent / unknown を、証拠つきで解決する。

        - 対象の試行番号 (attempt) と、分かれば予約IDが現在の記録と一致すること。
          旧試行の照合で新しい試行を解除しない。
        - intent は所有者プロセスが生存している間は解除しない (生きている予約を
          旧照合で壊さない)。生存を否定できなければ拒否する。
        - 未適用 (not_sent) は対象に束縛された検証済み証拠 (``evidence_binds``) が
          必須。文字列だけの自己申告では再送可能にしない。
        保存するのは根拠のダイジェストだけ。"""
        if outcome not in ("completed", "not_sent"):
            raise ValueError("outcome は completed か not_sent")
        if attempt is None:
            raise ValueError("照合には対象の試行番号 (attempt) が必要")
        if not reservation_id:
            raise ValueError("照合には対象の予約ID (reservation_id) が必要")
        with self._locked():
            data = self._load()
            rec = data.get(str(op_id))
            if rec is None or rec.get("state") not in UNRESOLVED:
                return False
            if int(rec.get("attempts", 0)) != int(attempt):
                return False
            if rec.get("reservation_id") != reservation_id:
                return False
            if rec.get("state") == "intent" and owner_alive(rec.get("owner")):
                return False
            if outcome == "not_sent":
                if not evidence_binds(rec, op_id, evidence):
                    raise ValueError(
                        "未適用への変更には対象に束縛された検証済み証拠が必要")
            elif not _evidence_present(evidence):
                raise ValueError("照合の根拠 (evidence) が必要")
            rec["state"] = outcome
            rec["reconciled_by"] = hashlib.sha256(
                json.dumps(evidence, sort_keys=True, default=str)
                .encode("utf-8")).hexdigest()
            rec["updated_at"] = float(self._clock())
            data[str(op_id)] = rec
            self._save(data)
            return True

    def get(self, op_id: str) -> dict | None:
        with self._locked():
            rec = self._load().get(str(op_id))
        return dict(rec) if rec else None

    def state(self, op_id: str) -> str | None:
        rec = self.get(op_id)
        return rec.get("state") if rec else None

    def unresolved_prefix(self, prefix: str) -> list[str]:
        """prefix で始まる未解決 (intent / unknown) の操作ID。"""
        return [k for k in self.unresolved() if k.startswith(prefix)]

    def unresolved(self) -> list[str]:
        with self._locked():
            data = self._load()
        return sorted(k for k, v in data.items()
                      if isinstance(v, dict) and v.get("state") in UNRESOLVED)


__all__ = ["OperationJournal", "JournalError", "UNRESOLVED", "STATES",
           "owner_alive", "evidence_binds", "register_unapplied_verifier"]
