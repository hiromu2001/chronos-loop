"""INIT-12 第2段階: 共通読取 ledger_read.snapshot（レビュー §6）。

全読取経路をここへ寄せるための共通入口。既存のファイル形式・行順・
対象外の記述・改行をバイト単位で保持する（正規化しない）。
revision は内容ハッシュ。期待 revision と食い違えば旧世代として拒否する。
読取専用: このモジュールは一切書かない。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

# 既定の「対象行」判定: キュー行らしい箇条書き・表の行。
# 呼び出し側は is_target を注入して対象を厳密化できる。
_DEFAULT_TARGET = re.compile(r"^\s*[-*]\s|^\|")


def default_is_target(line: str) -> bool:
    return bool(_DEFAULT_TARGET.match(line))


class StaleRevisionError(RuntimeError):
    """期待 revision と現在の内容が食い違う（旧世代の読取）。"""


@dataclass(frozen=True)
class Snapshot:
    revision: str                    # 内容の sha256
    raw: bytes                       # 原文バイト列（改行含め保持）
    lines: tuple[bytes, ...]         # 改行を保持した行分割
    source: Optional[str] = None     # 由来パス（注入バイト列なら None）

    @property
    def text_lines(self) -> tuple[str, ...]:
        return tuple(l.decode("utf-8") for l in self.lines)

    def target_lines(self, is_target: Callable[[str], bool] = default_is_target
                     ) -> tuple[bytes, ...]:
        return tuple(
            raw for raw, txt in zip(self.lines, self.text_lines) if is_target(txt)
        )

    def non_target_bytes(self, is_target: Callable[[str], bool] = default_is_target
                         ) -> bytes:
        return b"".join(
            raw for raw, txt in zip(self.lines, self.text_lines)
            if not is_target(txt)
        )


def _split_keepends(raw: bytes) -> tuple[bytes, ...]:
    # \n のみを行区切りとし、\r\n や末尾改行なしをそのまま保持する。
    parts: list[bytes] = []
    start = 0
    while True:
        idx = raw.find(b"\n", start)
        if idx == -1:
            break
        parts.append(raw[start:idx + 1])
        start = idx + 1
    if start < len(raw):
        parts.append(raw[start:])
    return tuple(parts)


def snapshot(
    source: Union[Path, str, bytes],
    revision: Optional[str] = None,
) -> Snapshot:
    """共通読取。path なら読取専用で読み、bytes なら注入値を使う。

    revision を渡すと、その世代であることを照合し、食い違えば
    StaleRevisionError（旧世代のまま処理を進めない）。
    """
    if isinstance(source, (bytes, bytearray)):
        raw, origin = bytes(source), None
    else:
        path = Path(source)
        raw, origin = path.read_bytes(), str(path)
    digest = hashlib.sha256(raw).hexdigest()
    if revision is not None and revision != digest:
        raise StaleRevisionError(
            f"revision mismatch: expected {revision[:12]}…, got {digest[:12]}…")
    return Snapshot(revision=digest, raw=raw, lines=_split_keepends(raw),
                    source=origin)
