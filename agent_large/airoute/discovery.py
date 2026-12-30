"""既存CLIの検出 (local_probe 許可があるときだけ)。

VM に最初から入っている外部AIのCLIを、本人が選んだ系統についてだけ、
許可をもらってから確認する。検出では実行ファイルを起動しない
(``--version`` も呼ばない。自動更新・テレメトリ送信を避けるため)。
ログイン・インストール・更新のコマンドも起動しない (表示だけ)。

- 調べる対象は「本人が選んだ系統 ∩ 許可 ∩ 既知CLI一覧」だけ。
  一覧にない名前は探さず、PATH 全体も列挙しない。
- PATH は絶対パスで実在し、作業ルートの外にあり、誰でも書き込める
  ディレクトリでないものだけ残す (``.``・空要素・相対パスは捨てる)。
  作業ルート配下や誰でも書き込める場所の同名ファイルは採用しない
  (PATH 乗っ取り対策)。
- 実体 (realpath) の所有者が root か本人で、誰でも書き込めず、
  通常ファイルで実行権があるものだけ ``detected`` とする。
- パス・ハッシュは VM 内ファイル (``discovery.local.json``) だけに置き、
  profile・export・標準出力にはフルパスを出さない。
- 見つかっても課金区分とモデル名は推測しない。本人の申告がそろうまで
  実行は保留のまま。アダプター未登録のCLIは ``unsupported``
  (見つかったけど未対応) と正直に表示する。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat as stat_mod
import time
from dataclasses import dataclass
from pathlib import Path

from .consent import FAMILIES

HASH_LIMIT_BYTES = 64 * 1024 * 1024

DISCOVERY_STATES = ("not_probed", "detected", "not_found",
                    "untrusted_location", "unsupported", "changed")


@dataclass(frozen=True)
class KnownCli:
    adapter_id: str               # AdapterRegistry のID
    family: str                   # chatgpt / claude / google / other
    executables: tuple[str, ...]  # 実行ファイル名だけ (パスは持たない)
    label: str


# 実在が確認できるCLI名だけを載せる (架空の名前は入れない)。
# 載っていることは「対応済み」を意味しない。実行できるのは
# アダプターが登録され、状態確認と送信許可がそろったときだけ。
KNOWN_CLIS: dict[str, KnownCli] = {
    "codex": KnownCli("codex", "chatgpt", ("codex",), "Codex CLI"),
    "claude": KnownCli("claude", "claude", ("claude",), "Claude Code"),
    "gemini": KnownCli("gemini", "google", ("gemini",), "Gemini CLI"),
    "agy": KnownCli("agy", "google", ("agy",), "Antigravity CLI"),
}

FAMILY_LABELS = {
    "chatgpt": "ChatGPT系",
    "claude": "Claude系",
    "google": "Google系",
    "other": "その他の接続",
}

__all__ = [
    "KnownCli", "KNOWN_CLIS", "FAMILY_LABELS", "DISCOVERY_STATES",
    "HASH_LIMIT_BYTES", "family_of_connection", "selected_families",
    "safe_path_dirs", "probe_known_cli", "detect_clis",
    "identity_matches", "sanitized_entry", "load_entries",
]


def family_of_connection(connection_id: str, conn) -> str:
    """接続が属する系統。アダプター名・接続IDの順に判定し、不明は other。"""
    adapter = conn.get("adapter") if isinstance(conn, dict) else None
    if adapter in KNOWN_CLIS:
        return KNOWN_CLIS[adapter].family
    if connection_id in FAMILIES:
        return connection_id
    if adapter in FAMILIES:
        return str(adapter)
    return "other"


def selected_families(profile) -> list[str]:
    """本人が選んだ系統 (接続として保存・下書きされたもの)。"""
    conns = (profile or {}).get("connections") or {}
    found = {family_of_connection(cid, conn) for cid, conn in conns.items()}
    return [f for f in FAMILIES if f in found]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def safe_path_dirs(path_env: str | None, root) -> list[str]:
    """信頼できる PATH ディレクトリだけを残す。

    絶対パスで実在するディレクトリのうち、作業ルート配下と
    誰でも書き込めるものを除く。``.``・空要素・相対パスは捨てる。
    """
    root_path = Path(root)
    out: list[str] = []
    for raw in (path_env or "").split(os.pathsep):
        if not raw or raw == "." or not os.path.isabs(raw):
            continue
        candidate = Path(raw)
        try:
            real = candidate.resolve()
            info = os.stat(real)
        except OSError:
            continue
        if not stat_mod.S_ISDIR(info.st_mode):
            continue
        if info.st_mode & stat_mod.S_IWOTH:
            continue  # 誰でも書き込める場所は信用しない
        if _is_within(real, root_path):
            continue  # 作業ルート配下の同名ファイルは採用しない
        text = str(real)
        if text not in out:
            out.append(text)
    return out


def _location_kind(realpath: str) -> str:
    home = str(Path.home())
    if realpath == home or realpath.startswith(home + os.sep):
        return "home"
    if realpath.startswith(("/usr/", "/opt/", "/bin/", "/sbin/")):
        return "system"
    return "other"


def _fingerprint(path: Path, info) -> dict:
    """実行ファイルの同一性フィンガープリント。

    サイズ上限で SHA-256 を省略しない (1MB チャンクのストリーム計算で
    大きな実行ファイルでも SHA を必ず取る。P0-03)。"""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "sha256": digest.hexdigest()}


def probe_known_cli(known: KnownCli, *, path_env: str | None, root,
                    registered_adapters=()) -> dict:
    """既知CLI1件の存在確認。stat とハッシュだけ。起動はしない。"""
    safe_dirs = safe_path_dirs(path_env, root)
    found_path = None
    for name in known.executables:
        hit = shutil.which(name, path=os.pathsep.join(safe_dirs))
        if hit:
            found_path = hit
            break
    base = {"adapter": known.adapter_id, "family": known.family,
            "label": known.label, "found": False}
    if not found_path:
        return {**base, "state": "not_found", "reason_code": "not_found"}
    real = Path(found_path).resolve()
    try:
        info = os.stat(real)
    except OSError:
        return {**base, "state": "not_found", "reason_code": "not_found"}
    trusted = (
        stat_mod.S_ISREG(info.st_mode)
        and bool(info.st_mode & 0o111)
        and not (info.st_mode & stat_mod.S_IWOTH)
        and info.st_uid in (0, os.getuid())
        and not _is_within(real, Path(root)))
    if not trusted:
        return {**base, "found": True, "state": "untrusted_location",
                "reason_code": "untrusted_location",
                "location_kind": _location_kind(str(real))}
    entry = {**base, "found": True, "realpath": str(real),
             "location_kind": _location_kind(str(real)),
             **_fingerprint(real, info)}
    if known.adapter_id not in set(registered_adapters or ()):
        # 見つかったが、この実装ではまだ使えない (対応済みと書かない)
        entry.update(state="unsupported", reason_code="adapter_unsupported")
    else:
        entry.update(state="detected", reason_code="")
    return entry


def detect_clis(store, profile, *, consent_targets, consent_id=None,
                root=".", path_env=None, registered_adapters=(),
                now=None) -> dict:
    """許可された系統の既知CLIだけを調べ、結果を VM 内に保存する。

    選ばれていない系統は調べず、一覧にも保存にも出さない。許可されて
    いない選択済みの系統は ``probe_not_approved`` として一覧に出す。
    profile は書き換えない。
    """
    if path_env is None:
        path_env = os.environ.get("PATH", "")
    selected = set(selected_families(profile))
    consented = set(consent_targets or ())
    entries: dict[str, dict] = {}
    for known in KNOWN_CLIS.values():
        if known.family not in selected:
            # 選んでいない系統は調べないだけでなく、出力にも保存にも載せない
            # (通常出力は選択対象に限る。受入16)
            continue
        elif known.family not in consented:
            entries[known.adapter_id] = {
                "adapter": known.adapter_id, "family": known.family,
                "label": known.label, "found": False,
                "state": "not_probed",
                "reason_code": "probe_not_approved"}
        else:
            entries[known.adapter_id] = probe_known_cli(
                known, path_env=path_env, root=root,
                registered_adapters=registered_adapters)
    # 一覧にないアダプターの接続は、PATH を見ずに unsupported とする
    for conn_id, conn in ((profile or {}).get("connections") or {}).items():
        adapter = conn.get("adapter") if isinstance(conn, dict) else None
        if adapter and adapter not in KNOWN_CLIS and adapter not in entries:
            entries[adapter] = {
                "adapter": adapter,
                "family": family_of_connection(conn_id, conn),
                "label": adapter, "found": False,
                "state": "unsupported", "reason_code": "adapter_not_known"}
    saved = {
        "entries": entries,
        "consent_id": consent_id,
        "detected_at": time.time() if now is None else float(now),
    }
    store.save_discovery(saved)
    return saved


def load_entries(store) -> dict:
    data = store.load_discovery() or {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def identity_matches(entry) -> bool:
    """記録済み実行ファイルが今も同一か (起動前に照合し直す)。

    SHA-256 が必須。欠落 (サイズと更新時刻だけの弱い一致) は保留にする (P0-03)。"""
    if not isinstance(entry, dict) or not entry.get("realpath"):
        return False
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64 \
            or any(c not in "0123456789abcdef" for c in expected_sha.lower()):
        return False
    real = Path(entry["realpath"])
    try:
        info = os.stat(real)
    except OSError:
        return False
    if not stat_mod.S_ISREG(info.st_mode):
        return False
    if info.st_size != entry.get("size"):
        return False
    try:
        return _fingerprint(real, info)["sha256"] == expected_sha.lower()
    except OSError:
        return False


def sanitized_entry(entry: dict) -> dict:
    """出力用。フルパス・ハッシュは出さない (置き場所の区分だけ)。"""
    out = {k: entry.get(k) for k in
           ("adapter", "family", "label", "found", "state", "reason_code",
            "location_kind")}
    if entry.get("found"):
        name = Path(entry.get("realpath") or entry.get("adapter") or "").name
        out["location_display"] = f"{entry.get('location_kind', 'other')}:{name}"
    return out
