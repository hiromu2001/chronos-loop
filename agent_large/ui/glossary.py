"""UIX-01 略称解説。略称は初出だけでなく毎回、内容の解説を付ける。

呼び出し側（Private Overlay）が分野固有の略称辞書を渡す。Public Core には
汎用略称だけを持つ。未登録のコード（例: E6, H02 のような英字+数字）は
解説なしで出さないよう検出できる。
"""
from __future__ import annotations

import re

# 汎用略称のみ（個人情報・固有名詞なし）
DEFAULT_GLOSSARY: dict[str, str] = {
    "KPI": "重要指標",
    "LB": "順位表",
    "UI": "画面",
    "API": "外部連携の窓口",
    "SHA": "改竄検知用の指紋",
}

_CODE_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Z]{1,4}-?\d{1,3}[a-z]?(?![A-Za-z0-9])")


def annotate(text: str, glossary: dict[str, str] | None = None) -> str:
    """辞書にある略称の全出現箇所に「（解説）」を付ける（毎回解説）。

    既に直後が「（」の箇所は二重に付けない。長い略称を先に処理する。
    """
    merged = {**DEFAULT_GLOSSARY, **(glossary or {})}
    for abbr in sorted(merged, key=len, reverse=True):
        if not abbr:
            continue
        pattern = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(abbr) + r"(?![A-Za-z0-9_-])(?!（)")
        text = pattern.sub(f"{abbr}（{merged[abbr]}）", text)
    return text


def find_unexplained_codes(text: str, glossary: dict[str, str] | None = None) -> list[str]:
    """解説辞書に無いコード（英字+数字）を出現順・重複なしで返す。

    解説付きで出ている（直後が「（」）コードは対象外。
    """
    known = {**DEFAULT_GLOSSARY, **(glossary or {})}
    found: list[str] = []
    for m in _CODE_RE.finditer(text):
        code = m.group(0)
        if code in known or code in found:
            continue
        if text[m.end():m.end() + 1] == "（":
            continue
        found.append(code)
    return found
