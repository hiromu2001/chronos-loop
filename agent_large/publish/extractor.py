"""PUB-01 クリーン抽出。

履歴（.git 等）・キャッシュ・秘密ファイル・データファイル・Private
Overlay 側ディレクトリを除外してコピーを作り、抽出後に再走査して
漏洩0件を確認してから確定する。

安全規則:
- 既存の出力先を上書き・削除しない（空でない既存ディレクトリは拒否）。
- まず同階層の一時ステージングへコピーし、再走査が通った時だけ
  出力先へ rename する。失敗時はステージングだけを片付け、出力先と
  元ツリーには触れない。
- ロールバックは削除ではなく退避 rename（内容を残す）。
- 外部送信・公開・push は行わない。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .excludes import (EXCLUDED_DIR_NAMES, EXCLUDED_FILE_PATTERNS,
                       PRIVATE_DIR_NAMES)
from .scanner import (DATA_SUFFIXES, SKIP_SUFFIXES, PublishConfig, ScanReport,
                      scan_tree)

MANIFEST_NAME = "EXTRACTION_MANIFEST.json"
# 除外条件は excludes.py(.gitignore と共通の正本)から取る。
__all__ = ["EXCLUDED_DIR_NAMES", "EXCLUDED_FILE_PATTERNS", "PRIVATE_DIR_NAMES"]


class ExtractionRefused(RuntimeError):
    """既存を壊す恐れがある、または再走査で漏洩が出たため抽出を中止。"""


@dataclass
class ExtractionResult:
    dest: Path
    extraction_id: str
    files: list[dict] = field(default_factory=list)     # path/sha256/size
    excluded: list[str] = field(default_factory=list)   # 相対パス
    scan: ScanReport | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def total_bytes(self) -> int:
        return sum(f["size"] for f in self.files)


def _is_excluded(rel: str, name: str, is_dir: bool,
                 cfg: PublishConfig) -> bool:
    if is_dir and name in EXCLUDED_DIR_NAMES:
        return True
    if not is_dir:
        if name.endswith(SKIP_SUFFIXES):
            return True
        if any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p)
               for p in EXCLUDED_FILE_PATTERNS):
            return True
        suffix = Path(name).suffix.lower()
        if suffix in DATA_SUFFIXES and not any(
                fnmatch.fnmatch(rel, p) for p in cfg.allowed_data_files):
            return True
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(name, p)
               for p in cfg.extra_exclude_patterns)


def _collect(source: Path, cfg: PublishConfig) -> tuple[list[Path], list[str]]:
    """コピー対象（相対パス）と除外一覧を集める。リンクは辿らず除外する。"""
    included: list[Path] = []
    excluded: list[str] = []

    def walk(directory: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            rel = entry.relative_to(source)
            rel_posix = rel.as_posix()
            if entry.is_symlink():
                excluded.append(rel_posix)
                continue
            if entry.is_dir():
                if _is_excluded(rel_posix, entry.name, True, cfg):
                    excluded.append(rel_posix)
                    continue
                walk(entry)
            elif _is_excluded(rel_posix, entry.name, False, cfg):
                excluded.append(rel_posix)
            else:
                included.append(rel)

    walk(source)
    return included, excluded


def extract_clean(source: str | Path, dest: str | Path,
                  config: PublishConfig | None = None) -> ExtractionResult:
    """source から履歴なしクリーンコピーを dest へ作る。

    dest が既に存在して空でない場合は拒否する。再走査で漏洩が
    1件でも出たら dest を作らずに ExtractionRefused を投げる。
    """
    cfg = config or PublishConfig()
    source, dest = Path(source), Path(dest)
    if not source.is_dir():
        raise ExtractionRefused(f"source is not a directory: {source.name}")
    src_resolved, dst_resolved = source.resolve(), dest.resolve()
    if src_resolved == dst_resolved:
        raise ExtractionRefused("source and dest are the same directory")
    if dst_resolved.is_relative_to(src_resolved):
        raise ExtractionRefused("dest must not be inside source")
    if src_resolved.is_relative_to(dst_resolved):
        raise ExtractionRefused("source must not be inside dest")
    dest_preexisting_empty = False
    if dest.exists():
        if not dest.is_dir() or any(dest.iterdir()):
            raise ExtractionRefused(
                "dest already exists and is not empty; refusing to overwrite")
        dest_preexisting_empty = True

    included, excluded = _collect(source, cfg)
    extraction_id = uuid.uuid4().hex
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.parent / f".{dest.name}.staging-{extraction_id[:12]}"
    if staging.exists():
        raise ExtractionRefused("staging path already exists; refusing")
    files: list[dict] = []
    try:
        staging.mkdir(parents=True)
        for rel in included:
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            data = (source / rel).read_bytes()
            target.write_bytes(data)
            files.append({"path": rel.as_posix(),
                          "sha256": hashlib.sha256(data).hexdigest(),
                          "size": len(data)})
        # 除外した個人ファイルのパスはマニフェストに列挙しない。
        # 件数だけを残す（パス一覧は呼び出し側の戻り値のみ）。
        manifest = {
            "kind": "clean_extraction",
            "extraction_id": extraction_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "file_count": len(files),
            "total_bytes": sum(f["size"] for f in files),
            "files": files,
            "excluded_count": len(excluded),
            "history_included": False,
        }
        (staging / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        scan = scan_tree(staging, cfg)
        if not scan.is_clean:
            raise ExtractionRefused(
                f"post-extraction scan found {scan.leak_count} leak(s): "
                f"{scan.by_category()}")
        if dest_preexisting_empty:
            dest.rmdir()  # 空であることを確認済みの既存ディレクトリだけ
        staging.rename(dest)
    except BaseException:
        if staging.exists():
            shutil.rmtree(staging)  # 自分が作ったステージングだけ片付ける
        raise
    return ExtractionResult(dest=dest, extraction_id=extraction_id,
                            files=files, excluded=excluded, scan=scan)


def rollback_extraction(dest: str | Path) -> Path:
    """抽出結果を削除せず退避 rename する。マニフェスト無しは拒否する。"""
    dest = Path(dest)
    manifest_path = dest / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ExtractionRefused(
            "no extraction manifest; refusing to move a directory "
            "this tool did not create")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtractionRefused(f"unreadable extraction manifest: {exc}") from exc
    if manifest.get("kind") != "clean_extraction" or not manifest.get("extraction_id"):
        raise ExtractionRefused("manifest is not a clean extraction; refusing")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    aside = dest.parent / f"{dest.name}.rollback-{stamp}-{uuid.uuid4().hex[:8]}"
    if aside.exists():
        raise ExtractionRefused("rollback target already exists; refusing")
    dest.rename(aside)
    return aside
