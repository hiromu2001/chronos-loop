"""OBS-04 Zero-Nudge Intake: 転記ゼロ取込の構造化＋信頼度ゲート（修正H）。

入力はテキスト（OCR結果含む）／構造化JSON／一言申告。構造化して
フィールドごとに信頼度を付け、閾値未満は正本（canonical sink）に書かず
確認待ち（pending）に仮置きする。確認は1回だけ聞く。重複取込は弾く。
OCR自体は行わない（入力テキスト受付）。正本への書き込みは注入された
sink コールバック経由のみで、ここから本番状態は変更しない。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..contracts.types import canonical, sha256_hex

DEFAULT_THRESHOLD = 0.85

# 汎用フィールド定義: (単位パターン, 妥当範囲, 変換)
# 固有の正本名・個人の目標値は持たない（呼び出し側が schema で注入可能）。
DEFAULT_SCHEMA: dict[str, dict] = {
    "metric_a":     {"units": ("kg",), "range": (20.0, 300.0)},
    "metric_b":     {"units": ("kcal",), "range": (0.0, 10000.0)},
    "metric_c":     {"units": ("g",), "range": (0.0, 500.0)},
    "steps":         {"units": ("歩", "steps"), "range": (0, 100000)},
    "pages":         {"units": ("ページ", "p", "pages"), "range": (0, 10000)},
    "duration_min":  {"units": ("分", "min"), "range": (0, 1440)},
    "score":         {"units": ("点",), "range": (0.0, 100000.0)},
}
# テキスト中のラベル→フィールド（汎用語のみ）
_LABELS = {
    "指標A": "metric_a", "metric_a": "metric_a",
    "指標B": "metric_b", "metric_b": "metric_b",
    "指標C": "metric_c", "metric_c": "metric_c",
    "歩数": "steps", "steps": "steps",
    "ページ": "pages", "pages": "pages",
    "時間": "duration_min", "duration": "duration_min",
    "スコア": "score", "score": "score",
}
_NUM = r"(-?\d+(?:\.\d+)?)"


@dataclass
class FieldValue:
    name: str
    value: Any
    confidence: float
    source_text: str = ""


@dataclass
class IntakeResult:
    record_id: str
    status: str  # accepted / partial / pending_confirmation / duplicate / empty
    accepted: dict = field(default_factory=dict)       # 正本へ書いてよい分
    pending: dict = field(default_factory=dict)        # 確認待ち（仮値）
    fields: list = field(default_factory=list)         # FieldValue 一覧
    confirmation_asked: bool = False


class IntakeGate:
    """信頼度ゲート付き取込。sink(record_dict) が正本書き込み口。"""

    def __init__(self, sink: Optional[Callable[[dict], None]] = None,
                 threshold: float = DEFAULT_THRESHOLD,
                 schema: Optional[dict] = None):
        if not 0.0 < threshold <= 1.0:
            raise ValueError("threshold は (0, 1]")
        self.sink = sink
        self.threshold = threshold
        self.schema = schema or DEFAULT_SCHEMA
        self._seen_hashes: set[str] = set()
        self._pending: dict[str, IntakeResult] = {}

    # -- 構造化 ------------------------------------------------------------
    def parse_text(self, text: str) -> list[FieldValue]:
        """ラベル付き数値・key=value・単位付き数値を抽出する。

        信頼度: ラベル+単位=0.95 / ラベルor単位=0.90 / key=value=0.95。
        妥当範囲外は 0.40 へ落とす（誤読の可能性として確認待ちへ）。
        """
        found: dict[str, FieldValue] = {}
        # key=value / key: value
        for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*" + _NUM, text):
            name = _LABELS.get(m.group(1), m.group(1))
            if name in self.schema:
                self._put(found, name, float(m.group(2)), 0.95, m.group(0))
        # ラベル + 数値 (+単位)
        for label, name in _LABELS.items():
            if name not in self.schema or name in found:
                continue
            pat = re.escape(label) + r"\s*[:：]?\s*" + _NUM + r"\s*([A-Za-zぁ-んァ-ヶ一-龠]*)"
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                unit = m.group(2)
                conf = 0.95 if unit in self.schema[name]["units"] else 0.90
                self._put(found, name, float(m.group(1)), conf, m.group(0))
        # 単位だけの数値（ラベルなし。指標A(kg)・歩数など一意な単位のみ）
        unit_owner: dict[str, list[str]] = {}
        for name, spec in self.schema.items():
            for u in spec["units"]:
                unit_owner.setdefault(u, []).append(name)
        for unit, owners in unit_owner.items():
            if len(owners) != 1 or owners[0] in found:
                continue
            m = re.search(_NUM + r"\s*" + re.escape(unit) + r"(?![A-Za-z])", text)
            if m:
                self._put(found, owners[0], float(m.group(1)), 0.88, m.group(0))
        return list(found.values())

    def _put(self, found: dict, name: str, value: float,
             conf: float, src: str) -> None:
        lo, hi = self.schema[name]["range"]
        if not lo <= value <= hi:
            conf = min(conf, 0.40)  # 範囲外は誤読疑い→確認待ち
        if float(value).is_integer() and isinstance(lo, int):
            value = int(value)
        prev = found.get(name)
        if prev is None or conf > prev.confidence:
            found[name] = FieldValue(name, value, conf, src)

    def parse_structured(self, obj: dict,
                         confidences: Optional[dict] = None) -> list[FieldValue]:
        """構造化JSON受付。信頼度が渡されなければ 0.98 とみなす。"""
        out: dict[str, FieldValue] = {}
        for key, value in obj.items():
            name = _LABELS.get(key, key)
            if name not in self.schema or not isinstance(value, (int, float)):
                continue
            conf = (confidences or {}).get(key, (confidences or {}).get(name, 0.98))
            self._put(out, name, float(value), float(conf), f"{key}={value}")
        return list(out.values())

    # -- 取込（ゲート適用） --------------------------------------------------
    def ingest(self, source: Any, *, source_kind: str = "text",
               confidences: Optional[dict] = None) -> IntakeResult:
        """テキスト/JSON文字列/dict を取り込む。

        閾値以上のフィールドだけ sink へ書き、未満は確認待ちに仮置き。
        同一内容の再取込は duplicate として二重書きしない。
        """
        if isinstance(source, dict):
            fields = self.parse_structured(source, confidences)
            raw = canonical(source)
        elif isinstance(source, str) and source.strip().startswith("{"):
            try:
                obj = json.loads(source)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                fields = self.parse_structured(obj, confidences)
            else:
                fields = self.parse_text(source)
            raw = source.encode()
        elif isinstance(source, str):
            fields = self.parse_text(source)
            raw = source.encode()
        else:
            raise TypeError(f"未対応の入力型: {type(source).__name__}")

        digest = sha256_hex(raw)
        record_id = digest[:16]
        if digest in self._seen_hashes:
            return IntakeResult(record_id, "duplicate", fields=fields)
        if not fields:
            return IntakeResult(record_id, "empty", fields=[])
        self._seen_hashes.add(digest)

        accepted = {f.name: f.value for f in fields
                    if f.confidence >= self.threshold}
        pending = {f.name: f.value for f in fields
                   if f.confidence < self.threshold}
        if accepted and self.sink is not None:
            self.sink(dict(accepted))  # 正本へは信頼度合格分だけ
        status = ("accepted" if not pending else
                  "partial" if accepted else "pending_confirmation")
        result = IntakeResult(record_id, status, accepted, pending, fields)
        if pending:
            self._pending[record_id] = result
        return result

    # -- 確認フロー（1回だけ聞く） -------------------------------------------
    def confirmation_prompt(self, record_id: str) -> Optional[str]:
        """確認待ちへの質問文。既に聞いていたら None（催促しない）。"""
        result = self._pending.get(record_id)
        if result is None or result.confirmation_asked:
            return None
        result.confirmation_asked = True
        items = "、".join(f"{k}={v}" for k, v in sorted(result.pending.items()))
        return f"読み取りが不確かな値があります: {items}。合っていますか？"

    def confirm(self, record_id: str,
                corrections: Optional[dict] = None) -> Optional[IntakeResult]:
        """確認済み（必要なら訂正値付き）で正本へ書く。"""
        result = self._pending.pop(record_id, None)
        if result is None:
            return None
        values = dict(result.pending)
        if corrections:
            values.update({k: v for k, v in corrections.items()
                           if k in self.schema})
        if values and self.sink is not None:
            self.sink(dict(values))
        result.accepted.update(values)
        result.pending = {}
        result.status = "accepted"
        return result

    def reject(self, record_id: str) -> bool:
        """確認待ちを破棄する（正本には何も書かれていない）。"""
        return self._pending.pop(record_id, None) is not None

    @property
    def pending_count(self) -> int:
        return len(self._pending)
