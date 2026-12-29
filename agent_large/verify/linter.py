"""VRF-04 Communication & Output Linter (出力品質・整合性リンター).

設計 §C VRF-04: 報告の件名・数値出典・未処理放置・廃止ルール混入・
専門用語 (略称) 露出を送信前に自動検査し、違反箇所と修正案を返す。
純関数で、テキストの書き換え・送信はしない (補正は呼び出し側の判断)。

検査項目:
- 件名: 先頭行が「件名: ...」/ 見出し / 【...】のいずれかであること
- 数値出典: 数値主張 (単位付き数値・小数) のある段落に出典マーカーがあること
- 略称解説: 大文字略称・部品コードに、その場の解説 (括弧書き等) があること
- 未処理放置: TODO/未着手等の放置マーカー、⏭️欄の形式違反、
  構造化された pending 項目の滞留 (既定15分超)
- 廃止語: 設定で渡された禁止語の混入
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

_SUBJECT_RE = re.compile(r"^(件名\s*[:：]|#{1,6}\s|【[^】]+】)")
_ABBREV_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Z]{2,}[A-Z0-9]*(?:-[A-Z0-9]+)*"
    r"|[A-Z]\d+(?:-[A-Z0-9]+)*)(?![A-Za-z0-9])")
_NUMBER_CLAIM_RE = re.compile(
    r"(?<![0-9A-Za-z_.])(\d[\d,]*(?:\.\d+)?)\s*"
    r"(%|％|件|円|kg|kcal|時間|分|秒|日|位|手|回|本|人|倍|ポイント|pt)?"
    r"(?![0-9A-Za-z]|\.\d)")
_SOURCE_MARKERS = (
    "出典", "根拠", "記録", "計算", "測定", "実測", "公式", "台帳", "ログ",
    "レポート", "推定", "推測", "http", ".md", ".py", ".json", ".csv",
    ".log", ".yaml", ".toml", "sha", "SHA",
)
_PENDING_MARKERS = ("TODO", "FIXME", "未処理", "未着手", "これからやる",
                    "これからする", "これから検証", "これから実装",
                    "これから確認", "これから実行", "これから対応",
                    "後でやる", "あとでやる", "F2-pending", "放置中")
# 放置マーカーがあっても、担当・理由・次工程が同じ行にあれば「放置」ではない
_PENDING_EXCUSED = ("着手済み", "担当", "次工程", "理由", "予約", "blocked",
                    "✅", "❓", "⌛")
_NEXT_SECTION_MARK = "⏭️"
_NEXT_LINE_OK = ("✅", "❓", "⌛")


@dataclass
class LintViolation:
    code: str
    message: str
    line_no: int = 0          # 1始まり。0 は全体に対する違反
    excerpt: str = ""
    suggestion: str = ""


@dataclass
class LintReport:
    violations: list = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.violations

    @property
    def verdict(self) -> str:
        return "PASS" if self.passed else "FAIL"

    def codes(self) -> list:
        return [v.code for v in self.violations]


@dataclass
class LinterConfig:
    require_subject: bool = True
    require_numeric_source: bool = True
    abbrev_mode: str = "every"       # every: 出現ごとに解説 / first: 初出のみ
    known_abbreviations: dict = field(default_factory=dict)
    # 例 {"VRF-01": "証拠検査"}: 同じ行に解説語があれば解説済みとみなす
    excluded_abbreviations: frozenset = frozenset()
    forbidden_terms: tuple = ()      # 廃止ルール等の混入禁止語
    required_sections: tuple = ()    # 例 ("前提", "結論")
    require_next_section: bool = False
    pending_max_age_minutes: float = 15.0
    source_markers: tuple = _SOURCE_MARKERS


class OutputLinter:
    def __init__(self, config: Optional[LinterConfig] = None):
        self.config = config or LinterConfig()
        if self.config.abbrev_mode not in ("every", "first"):
            raise ValueError(f"未知の abbrev_mode: {self.config.abbrev_mode}")

    def lint(self, text: str, *, pending_items: Iterable[dict] = ()
             ) -> LintReport:
        report = LintReport()
        if not text or not text.strip():
            report.violations.append(LintViolation(
                "EMPTY_TEXT", "本文が空", suggestion="本文を書く"))
            return report
        lines = text.splitlines()
        self._check_subject(lines, report)
        self._check_sections(text, report)
        self._check_numeric_sources(lines, report)
        self._check_abbreviations(lines, report)
        self._check_pending_markers(lines, report)
        self._check_next_section(lines, report)
        self._check_forbidden(lines, report)
        self._check_pending_items(pending_items, report)
        report.violations.sort(key=lambda v: (v.line_no, v.code))
        return report

    # ------------------------------------------------------------ 件名・構成
    def _check_subject(self, lines, report):
        if not self.config.require_subject:
            return
        for i, line in enumerate(lines, start=1):
            if line.strip():
                if not _SUBJECT_RE.match(line.strip()):
                    report.violations.append(LintViolation(
                        "SUBJECT_MISSING", "先頭に件名がない", i,
                        line.strip()[:80],
                        "先頭行を「件名: ○○」にする"))
                return

    def _check_sections(self, text, report):
        for section in self.config.required_sections:
            if section not in text:
                report.violations.append(LintViolation(
                    "SECTION_MISSING", f"必須セクション「{section}」がない",
                    suggestion=f"「{section}」の段落を追加する"))
        if self.config.require_next_section \
                and _NEXT_SECTION_MARK not in text:
            report.violations.append(LintViolation(
                "NEXT_SECTION_MISSING", "⏭️欄 (先取り欄) がない",
                suggestion="末尾に⏭️欄を置き✅/❓/⌛の行だけを書く"))

    # ------------------------------------------------------------ 数値出典
    def _check_numeric_sources(self, lines, report):
        if not self.config.require_numeric_source:
            return
        # 段落 (空行区切り) 単位で出典マーカーの有無を見る
        paragraphs, current = [], []
        for i, line in enumerate(lines, start=1):
            if line.strip():
                current.append((i, line))
            elif current:
                paragraphs.append(current)
                current = []
        if current:
            paragraphs.append(current)

        for para in paragraphs:
            para_text = "\n".join(line for _, line in para)
            has_source = any(m in para_text
                             for m in self.config.source_markers)
            if has_source:
                continue
            for line_no, line in para:
                if line_no == 1 and _SUBJECT_RE.match(line.strip()):
                    continue  # 件名行の数値は対象外
                for m in _NUMBER_CLAIM_RE.finditer(line):
                    number, unit = m.group(1), m.group(2)
                    if unit is None and "." not in number:
                        continue  # 単位なし整数は主張とみなさない (列挙等)
                    if self._is_date_or_time(line, m, unit):
                        continue
                    report.violations.append(LintViolation(
                        "NUMERIC_WITHOUT_SOURCE",
                        f"数値「{m.group(0).strip()}」に出典がない",
                        line_no, line.strip()[:80],
                        "同じ段落に出典 (記録名・計算式・ファイル名) "
                        "または［推測］を添える"))
                    break  # 1行につき1件で十分

    @staticmethod
    def _is_date_or_time(line, match, unit) -> bool:
        before = line[:match.start()]
        if unit == "日" and before.endswith("月"):
            return True            # 12月29日 の「29日」
        if unit == "分" and before.endswith("時"):
            return True            # 19時23分 の「23分」
        if unit == "秒" and before.endswith("分"):
            return True
        return False

    # ------------------------------------------------------------ 略称解説
    def _check_abbreviations(self, lines, report):
        seen = set()
        in_code_block = False
        subject_line = next((i for i, l in enumerate(lines, start=1)
                             if l.strip()), 0)
        for line_no, raw_line in enumerate(lines, start=1):
            if line_no == subject_line and _SUBJECT_RE.match(raw_line.strip()):
                continue  # 件名行のコードは本文での解説で足りる
            if raw_line.strip().startswith("```"):
                in_code_block = not in_code_block
                continue
            if in_code_block:
                continue
            # URL とインラインコードは略称検査の対象外 (パス等の誤検出防止)
            line = re.sub(r"https?://\S+", "", raw_line)
            line = re.sub(r"`[^`]*`", "", line)
            for m in _ABBREV_RE.finditer(line):
                abbr = m.group(0)
                if abbr in self.config.excluded_abbreviations:
                    continue
                if self.config.abbrev_mode == "first" and abbr in seen:
                    continue
                seen.add(abbr)
                if self._is_explained(line, m, abbr):
                    continue
                report.violations.append(LintViolation(
                    "ABBREV_UNEXPLAINED",
                    f"略称「{abbr}」に解説がない", line_no,
                    raw_line.strip()[:80],
                    f"「{abbr}（○○）」のようにその場で解説する"))

    def _is_explained(self, line, match, abbr) -> bool:
        after = line[match.end():]
        # 直後の括弧書き: VRF-01（証拠検査）
        if re.match(r"\s*[（(][^）)]{2,}[）)]", after):
            return True
        # 直後のコロン説明: VRF-01: 証拠検査...
        if re.match(r"\s*[:：]\s*\S{4,}", after):
            return True
        before = line[:match.start()]
        # 括弧内コード: 証拠検査（VRF-01）
        if re.search(r"[^\s（(]{2,}\s*[（(]\s*$", before) \
                and re.match(r"\s*[）)]", after):
            return True
        # 既知略称の解説語が同じ行にある
        explanation = self.config.known_abbreviations.get(abbr)
        if explanation and explanation in line:
            return True
        return False

    # ------------------------------------------------------------ 未処理放置
    def _check_pending_markers(self, lines, report):
        for line_no, line in enumerate(lines, start=1):
            for marker in _PENDING_MARKERS:
                if marker in line and not any(
                        e in line for e in _PENDING_EXCUSED):
                    report.violations.append(LintViolation(
                        "PENDING_UNPROCESSED",
                        f"未処理マーカー「{marker}」が放置されている",
                        line_no, line.strip()[:80],
                        "着手するか、担当・理由・次工程を同じ行に書く"))
                    break

    def _check_next_section(self, lines, report):
        in_next = False
        for line_no, line in enumerate(lines, start=1):
            if _NEXT_SECTION_MARK in line:
                in_next = True
                continue
            if in_next:
                stripped = line.strip().lstrip("-*・ ").strip()
                if not stripped:
                    continue
                if stripped.startswith("#"):
                    in_next = False
                    continue
                if not stripped.startswith(_NEXT_LINE_OK):
                    report.violations.append(LintViolation(
                        "NEXT_LINE_FORMAT",
                        "⏭️欄の行は✅着手済み/❓要判断/⌛失効のいずれかで始める",
                        line_no, line.strip()[:80],
                        "「これからやる」行は書く前に着手して✅にする"))

    def _check_forbidden(self, lines, report):
        for line_no, line in enumerate(lines, start=1):
            for term in self.config.forbidden_terms:
                if term and term in line:
                    report.violations.append(LintViolation(
                        "FORBIDDEN_TERM", f"禁止語「{term}」が混入している",
                        line_no, line.strip()[:80],
                        "廃止済みルール・語彙を除く"))

    def _check_pending_items(self, pending_items, report):
        for item in pending_items:
            if not isinstance(item, dict):
                raise ValueError(f"pending 項目が dict ではない: {item!r}")
            state = item.get("state", "ready")
            if state in ("running", "done", "failed", "held",
                         "blocked-judge", "blocked-limit", "blocked-gate",
                         "blocked-user-fact", "scheduled"):
                continue
            age = item.get("age_minutes")
            if age is None or age > self.config.pending_max_age_minutes:
                report.violations.append(LintViolation(
                    "PENDING_STALE",
                    f"未処理項目 {item.get('id', '?')} が滞留している"
                    f" (状態={state}, 経過={age}分)",
                    suggestion="即着手するか、滞留理由と再開条件を記録する"))
