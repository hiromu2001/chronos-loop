"""VRF-01 Artifact & Evidence Verifier (証拠・成果物完了検査器).

設計 §C VRF-01: 終了コード0を信用せず、成果物の実在・サイズ・
SHA-256・スキーマ・行数・非空検査がすべて通った時のみ verified へ遷移。
事前レビュー修正L: 機械判定できるゴールは verified で閉じ、判定できないものは
ユーザーの採否で閉じ、3周格上げしても閉じなければ別仮説/判定連鎖へ移す。

Public Core: 個人情報を含まない。読み取り専用で、外部送信・書き込みはしない。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from ..contracts.types import Evidence, canonical, sha256_hex

VERIFIED, HELD, FAILED = "verified", "held", "failed"
VERIFIER_VERSION = "evidence-v2"  # 非有限値・非標準JSON定数を拒否する版


@dataclass
class Violation:
    code: str
    message: str
    path: str = ""
    detail: str = ""


@dataclass
class EvidenceSpec:
    """期待証拠仕様。path は必須、それ以外は任意の追加条件。"""
    path: str
    kind: str = "file"                 # file | text | json | csv
    min_size: int = 1                  # 非空の既定。0 を明示した場合のみ空を許す
    expected_size: Optional[int] = None
    expected_sha256: Optional[str] = None
    min_lines: Optional[int] = None
    max_lines: Optional[int] = None
    required_substrings: Sequence[str] = ()
    # json 用: {"field": "int"} 形式、または
    # {"field": {"type": "int", "required": True, "min": 0, "enum": [...]}} 形式
    schema: Optional[dict] = None
    required_keys: Sequence[str] = ()  # json トップレベル必須キー
    # csv 用
    required_columns: Sequence[str] = ()
    min_rows: Optional[int] = None     # ヘッダを除くデータ行数
    unique_column: Optional[str] = None  # この列の重複を禁止 (ID重複検査)


@dataclass
class VerificationResult:
    verdict: str                       # verified | held | failed
    evidences: list = field(default_factory=list)    # list[Evidence]
    violations: list = field(default_factory=list)   # list[Violation]
    record_hash: str = ""              # 改竄検知用ハッシュ (署名付き証拠レコード相当)

    @property
    def passed(self) -> bool:
        return self.verdict == VERIFIED

    def codes(self) -> list:
        return [v.code for v in self.violations]

    def seal(self) -> "VerificationResult":
        body = {
            "verdict": self.verdict,
            "evidences": [asdict(e) for e in self.evidences],
            "violations": [asdict(v) for v in self.violations],
        }
        self.record_hash = sha256_hex(canonical(body))
        return self

    def verify_record(self) -> bool:
        """record_hash が現在の内容と一致するか (後からの改竄検知)。"""
        if not self.record_hash:
            return False
        clone = VerificationResult(self.verdict, list(self.evidences),
                                   list(self.violations))
        return clone.seal().record_hash == self.record_hash


# ---------------------------------------------------------------- schema 検査
_TYPE_CHECKS = {
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "float": lambda v: (isinstance(v, (int, float))
                        and not isinstance(v, bool) and math.isfinite(v)),
    "number": lambda v: (isinstance(v, (int, float))
                         and not isinstance(v, bool) and math.isfinite(v)),
    "str": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
    "any": lambda v: True,
}


def validate_schema(data: Any, schema: dict, path: str = "$") -> list:
    """最小スキーマ検査。違反 Violation のリストを返す (空なら合格)。

    schema 形式:
      {"type": "dict", "required": ["a"], "properties": {"a": {...}}}
      {"type": "list", "min_length": 1, "items": {...}}
      {"type": "int", "min": 0, "max": 10}
      {"type": "str", "min_length": 1, "pattern": "^...$", "enum": [...]}
    トップレベルで properties だけ渡した場合は dict 型として扱う。
    フィールド単位の簡易形 {"a": "int", "b": {...}} も受け付ける
    (この場合キーは必須扱い。任意にしたい場合は {"required": False} を書く)。
    """
    violations: list = []

    def add(code, msg, detail=""):
        violations.append(Violation(code, msg, path, detail))

    if not isinstance(schema, dict):
        add("SCHEMA_INVALID", "スキーマ定義が dict ではない")
        return violations

    # 簡易形 {"field": "int" | {...}} を正規形へ変換
    if "type" not in schema and "properties" not in schema and schema:
        props = {}
        required = []
        for key, spec in schema.items():
            if isinstance(spec, str):
                props[key] = {"type": spec}
                required.append(key)
            elif isinstance(spec, dict):
                props[key] = spec
                if spec.get("required", True):
                    required.append(key)
            else:
                add("SCHEMA_INVALID", f"フィールド {key} の定義が不正")
                return violations
        schema = {"type": "dict", "properties": props, "required": required}

    expected_type = schema.get("type")
    if expected_type is not None:
        check = _TYPE_CHECKS.get(expected_type)
        if check is None:
            add("SCHEMA_INVALID", f"未知の型指定: {expected_type}")
            return violations
        if not check(data):
            add("SCHEMA_TYPE", f"{path} は {expected_type} 型であるべき",
                f"actual={type(data).__name__}")
            return violations  # 型が違えば配下は検査しない

    if isinstance(data, float) and not math.isfinite(data):
        add("SCHEMA_NON_FINITE", f"{path} が非有限値 (NaN/Infinity)")
        return violations
    if "enum" in schema and data not in schema["enum"]:
        add("SCHEMA_ENUM", f"{path} が許容値集合にない", f"actual={data!r}")
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "min" in schema and data < schema["min"]:
            add("SCHEMA_MIN", f"{path} が下限未満", f"{data} < {schema['min']}")
        if "max" in schema and data > schema["max"]:
            add("SCHEMA_MAX", f"{path} が上限超過", f"{data} > {schema['max']}")
    if isinstance(data, (str, list, dict)):
        if "min_length" in schema and len(data) < schema["min_length"]:
            add("SCHEMA_MIN_LENGTH", f"{path} の長さが不足",
                f"{len(data)} < {schema['min_length']}")
        if "max_length" in schema and len(data) > schema["max_length"]:
            add("SCHEMA_MAX_LENGTH", f"{path} の長さが超過",
                f"{len(data)} > {schema['max_length']}")
    if isinstance(data, str) and "pattern" in schema:
        if not re.search(schema["pattern"], data):
            add("SCHEMA_PATTERN", f"{path} がパターンに一致しない",
                schema["pattern"])

    if isinstance(data, dict):
        for key in schema.get("required", ()):
            if key not in data:
                violations.append(Violation(
                    "SCHEMA_REQUIRED", f"必須キー {key} がない", f"{path}.{key}"))
        for key, subschema in schema.get("properties", {}).items():
            if key in data:
                violations.extend(validate_schema(
                    data[key], subschema, f"{path}.{key}"))
    if isinstance(data, list) and "items" in schema:
        for i, item in enumerate(data):
            violations.extend(validate_schema(
                item, schema["items"], f"{path}[{i}]"))
    return violations


# ---------------------------------------------------------------- 本体
class EvidenceVerifier:
    """証拠仕様の集合を検査し verified / held / failed を判定する。

    - 仕様が空 (証拠なし) → failed (NO_EVIDENCE)。終了コード0でも完了にしない。
    - ファイル未実在 → held (まだ届いていない。失敗と区別して待てる)。
    - サイズ/SHA/スキーマ等の内容不一致 → failed。
    allowed_root を渡すと、その配下の外を指す証拠 (シンボリックリンク脱出含む)
    を PATH_ESCAPE で拒否する。
    """

    def __init__(self, allowed_root: Optional[str] = None):
        self.allowed_root = (Path(allowed_root).resolve()
                             if allowed_root else None)

    def verify(self, specs: Iterable[EvidenceSpec]) -> VerificationResult:
        specs = list(specs)
        result = VerificationResult(verdict=VERIFIED)
        if not specs:
            result.verdict = FAILED
            result.violations.append(Violation(
                "NO_EVIDENCE", "証拠仕様が空。証拠なし完了は認めない"))
            return result.seal()

        has_failure = has_held = False
        for spec in specs:
            ev, violations, state = self._verify_one(spec)
            if ev is not None:
                result.evidences.append(ev)
            result.violations.extend(violations)
            has_failure = has_failure or state == FAILED
            has_held = has_held or state == HELD

        result.verdict = FAILED if has_failure else (HELD if has_held else VERIFIED)
        # verified の証拠だけ verified=True にする
        for ev in result.evidences:
            ev.verified = result.verdict == VERIFIED
        return result.seal()

    def check_completion(self, exit_code: Optional[int],
                         specs: Iterable[EvidenceSpec]) -> VerificationResult:
        """実行結果の完了判定。終了コード0は必要条件ですらなく、証拠が全て。

        exit_code が非0なら証拠が揃っていても failed (実行自体が失敗)。
        exit_code が None (不明) なら証拠検査のみで判定するが、
        証拠なしはやはり failed。
        """
        result = self.verify(specs)
        if exit_code not in (0, None):
            result.verdict = FAILED
            for ev in result.evidences:
                ev.verified = False
            result.violations.append(Violation(
                "EXIT_NONZERO", f"終了コードが非0: {exit_code}"))
            result.seal()
        return result

    # ------------------------------------------------------------ 個別検査
    def _verify_one(self, spec: EvidenceSpec):
        violations: list = []
        path = Path(spec.path)

        if self.allowed_root is not None:
            try:
                resolved = path.resolve()
                resolved.relative_to(self.allowed_root)
            except (ValueError, RuntimeError):
                violations.append(Violation(
                    "PATH_ESCAPE", "証拠パスが許可ルート外を指している",
                    spec.path))
                return None, violations, FAILED

        if not path.exists():
            violations.append(Violation(
                "MISSING", "証拠ファイルが実在しない", spec.path))
            return None, violations, HELD
        if not path.is_file():
            violations.append(Violation(
                "NOT_A_FILE", "証拠パスが通常ファイルではない", spec.path))
            return None, violations, FAILED

        data = path.read_bytes()
        size = len(data)
        digest = hashlib.sha256(data).hexdigest()
        ev = Evidence(path=spec.path, sha256=digest, size=size, kind=spec.kind)

        def fail(code, msg, detail=""):
            violations.append(Violation(code, msg, spec.path, detail))

        if size < spec.min_size:
            fail("EMPTY" if size == 0 else "TOO_SMALL",
                 "証拠が空または小さすぎる", f"size={size} min={spec.min_size}")
        if spec.expected_size is not None and size != spec.expected_size:
            fail("SIZE_MISMATCH", "サイズが期待値と違う",
                 f"actual={size} expected={spec.expected_size}")
        if spec.expected_sha256 is not None \
                and digest != spec.expected_sha256.lower():
            fail("SHA_MISMATCH", "SHA-256が期待値と違う",
                 f"actual={digest} expected={spec.expected_sha256.lower()}")

        text = None
        if spec.kind in ("text", "json", "csv") or spec.required_substrings \
                or spec.min_lines is not None or spec.max_lines is not None:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                fail("DECODE_ERROR", "UTF-8として読めない")
        if text is not None:
            if spec.kind in ("text", "json", "csv") and not text.strip() \
                    and spec.min_size > 0:
                if not any(v.code in ("EMPTY", "TOO_SMALL") for v in violations):
                    fail("EMPTY", "証拠が空白のみで実質空")
            lines = text.splitlines()
            if spec.min_lines is not None and len(lines) < spec.min_lines:
                fail("TOO_FEW_LINES", "行数が不足",
                     f"actual={len(lines)} min={spec.min_lines}")
            if spec.max_lines is not None and len(lines) > spec.max_lines:
                fail("TOO_MANY_LINES", "行数が超過",
                     f"actual={len(lines)} max={spec.max_lines}")
            for needle in spec.required_substrings:
                if needle not in text:
                    fail("MISSING_SUBSTRING", "必須文字列がない", needle)

        if spec.kind == "json" and text is not None and text.strip():
            self._check_json(spec, text, fail, violations)
        if spec.kind == "csv" and text is not None and text.strip():
            self._check_csv(spec, text, fail)

        state = FAILED if violations else VERIFIED
        return ev, violations, state

    @staticmethod
    def _check_json(spec, text, fail, violations):
        def _reject_constant(name):
            raise ValueError(f"non-standard JSON constant: {name}")
        try:
            # NaN/Infinity/-Infinity は非標準定数として拒否する。
            # 1e999 のような範囲外指数は inf になるため下で有限性も検査する。
            data = json.loads(text, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            fail("JSON_PARSE", "JSONとして解析できない", str(exc))
            return
        def _finite(obj):
            if isinstance(obj, float):
                return math.isfinite(obj)
            if isinstance(obj, dict):
                return all(_finite(v) for v in obj.values())
            if isinstance(obj, list):
                return all(_finite(v) for v in obj)
            return True
        if not _finite(data):
            fail("JSON_NON_FINITE", "JSONに非有限値 (NaN/Infinity) が含まれる")
            return
        for key in spec.required_keys:
            if not isinstance(data, dict) or key not in data:
                fail("SCHEMA_REQUIRED", f"必須キー {key} がない")
        if spec.schema is not None:
            for v in validate_schema(data, spec.schema):
                v.path = spec.path
                violations.append(v)

    @staticmethod
    def _check_csv(spec, text, fail):
        try:
            rows = list(csv.reader(io.StringIO(text)))
        except csv.Error as exc:
            fail("CSV_PARSE", "CSVとして解析できない", str(exc))
            return
        if not rows:
            fail("EMPTY", "CSVにヘッダ行がない")
            return
        header, body = rows[0], [r for r in rows[1:] if r]
        for col in spec.required_columns:
            if col not in header:
                fail("CSV_MISSING_COLUMN", "必須列がない", col)
        if spec.min_rows is not None and len(body) < spec.min_rows:
            fail("CSV_TOO_FEW_ROWS", "データ行数が不足",
                 f"actual={len(body)} min={spec.min_rows}")
        for i, row in enumerate(body, start=2):
            if len(row) != len(header):
                fail("CSV_RAGGED", "列数がヘッダと違う行がある",
                     f"line={i} cols={len(row)} header={len(header)}")
                break
        if spec.unique_column and spec.unique_column in header:
            idx = header.index(spec.unique_column)
            seen, dups = set(), set()
            for row in body:
                if idx < len(row):
                    if row[idx] in seen:
                        dups.add(row[idx])
                    seen.add(row[idx])
            if dups:
                fail("CSV_DUPLICATE", f"{spec.unique_column} 列に重複がある",
                     ",".join(sorted(dups)[:10]))


# ---------------------------------------------------------------- 事前レビュー修正L
@dataclass
class ClosureDecision:
    status: str   # verified | awaiting_user | escalate | alternative_or_judge
    reason: str


def decide_closure(*, machine_verifiable: bool, verified: bool = False,
                   user_decision: Optional[bool] = None,
                   escalations: int = 0, max_escalations: int = 3
                   ) -> ClosureDecision:
    """「必ず正解へ収束する」の閉じ方 (事前レビュー修正L)。

    - 機械判定できるゴール: verified でのみ閉じる。ユーザーの感想では閉じない。
    - 機械判定できないゴール (文章の質など): ユーザーの採否でのみ閉じる。
      採否が未着なら awaiting_user (完了とは言わない)。
    - 格上げを max_escalations 周しても閉じなければ、同じ手の繰り返しを止め
      別仮説か判定連鎖へ移す (alternative_or_judge)。
    """
    if machine_verifiable and verified:
        return ClosureDecision("verified", "証拠検査合格で閉じた")
    if not machine_verifiable and user_decision is not None:
        return ClosureDecision(
            "verified" if user_decision else "alternative_or_judge",
            "ユーザーの採否で閉じた" if user_decision else "ユーザーが不採用。別仮説へ")
    if escalations >= max_escalations:
        return ClosureDecision(
            "alternative_or_judge",
            f"格上げ{escalations}周で未閉。別仮説か判定連鎖へ移す")
    if not machine_verifiable:
        return ClosureDecision("awaiting_user", "ユーザーの採否待ち。完了ではない")
    return ClosureDecision("escalate", "未検証。格上げして再試行する")
