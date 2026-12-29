"""INIT-11 催促分類（レビュー §15-2）。

ユーザーの発言ID単位で6分類し、単純な会話・通常の質問は分離する。
入力は注入式: 呼び出し側が Message を渡す。実会話ログはここでは読まない。
分類は決定的な規則ベースで、根拠（一致した手がかり）を必ず残す。
曖昧なものは催促に数えず通常会話へ寄せる（絶対件数を水増ししない）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping, Optional, Sequence


class NudgeCategory(str, Enum):
    PROGRESS_CHECK = "進捗確認"
    RESUME_REQUEST = "再開要求"
    COMPLETION_CHECK = "完了確認"
    UNADDRESSED = "未対応指摘"
    REEXPLAIN = "再説明"
    START_REQUEST = "着手要求"
    NORMAL = "通常会話"          # 催促ではない（分離対象）


@dataclass(frozen=True)
class Message:
    """注入される発言1件。text は分類にのみ使い、保存・転送しない。"""
    message_id: str
    text: str
    day: Optional[str] = None    # 集計用の日付キー（任意、注入側が付ける）


@dataclass(frozen=True)
class Classification:
    message_id: str
    category: NudgeCategory
    matched: Optional[str] = None   # 一致した手がかり（通常会話は None）

    @property
    def is_nudge(self) -> bool:
        return self.category is not NudgeCategory.NORMAL


# 判定順が優先順位。未対応・再開は他の言い回しと重なりやすいため先に見る。
_DEFAULT_PATTERNS: tuple[tuple[NudgeCategory, tuple[str, ...]], ...] = (
    (NudgeCategory.UNADDRESSED, (
        r"未対応", r"まだやって(ない|いない)", r"やってない(じゃん|よね|の)",
        r"放置", r"対応して(ない|いない)", r"忘れて(る|ない)", r"抜けて(る|ない)",
        r"言ったのに", r"頼んだのに", r"何回言わせ", r"注意[、。！!]",
    )),
    (NudgeCategory.RESUME_REQUEST, (
        r"再開", r"止ま(って|るな|らないで)", r"止めるな", r"続き(を|やって|進め)",
        r"待って(るだけ|ないで)", r"待機(するな|しないで)", r"動いて(ない|いない)",
    )),
    (NudgeCategory.COMPLETION_CHECK, (
        r"終わっ(た|てる)[？?か]", r"完了(した|してる)[？?か]", r"できた[？?か]",
        r"済ん(だ|でる)[？?か]", r"もう終わり[？?]",
    )),
    (NudgeCategory.PROGRESS_CHECK, (
        r"進捗", r"どうなって(る|いる)", r"今(何|どこ|どう)", r"状況(は|を教えて)",
        r"どこまで(進|やっ|でき)", r"何位", r"結果(は|きた|出た)",
    )),
    (NudgeCategory.REEXPLAIN, (
        r"もう(1|一)回(説明|言って|教えて)", r"意味(が)?(わから|分から)",
        r"詳しく(説明|教えて|解説)", r"なんで[？?]", r"どういうこと",
        r"解説して", r"説明して(よ|ほしい|ください)",
    )),
    (NudgeCategory.START_REQUEST, (
        r"着手", r"始めて", r"進めて", r"やって(よ|ほしい|ください|おいて)",
        r"先取り", r"すぐや(れ|って)", r"今すぐ", r"次(へ|に)進",
    )),
)


class NudgeClassifier:
    """規則ベース分類器。patterns を注入すれば手がかりを差し替えられる。"""

    def __init__(self, patterns: Optional[Mapping[NudgeCategory, Sequence[str]]] = None):
        source = patterns.items() if patterns is not None else _DEFAULT_PATTERNS
        self._compiled = tuple(
            (cat, tuple(re.compile(p) for p in pats)) for cat, pats in source
        )

    def classify(self, message: Message) -> Classification:
        text = (message.text or "").strip()
        if not text:
            return Classification(message.message_id, NudgeCategory.NORMAL)
        for category, regexes in self._compiled:
            for rx in regexes:
                m = rx.search(text)
                if m:
                    return Classification(message.message_id, category, m.group(0))
        return Classification(message.message_id, NudgeCategory.NORMAL)

    def classify_all(self, messages: Iterable[Message]) -> list[Classification]:
        # 発言ID単位: 同一IDの重複注入は1件に数える（先勝ち）。
        seen: set[str] = set()
        out: list[Classification] = []
        for msg in messages:
            if msg.message_id in seen:
                continue
            seen.add(msg.message_id)
            out.append(self.classify(msg))
        return out


@dataclass
class NudgeCounts:
    """絶対件数が主指標（レビュー §15-2）。率は補助でしか出さない。"""
    by_category: dict[NudgeCategory, int] = field(default_factory=dict)
    normal: int = 0

    @property
    def total(self) -> int:
        return sum(self.by_category.values())

    def add(self, c: Classification) -> None:
        if c.is_nudge:
            self.by_category[c.category] = self.by_category.get(c.category, 0) + 1
        else:
            self.normal += 1


def count_nudges(classifications: Iterable[Classification]) -> NudgeCounts:
    counts = NudgeCounts()
    for c in classifications:
        counts.add(c)
    return counts
