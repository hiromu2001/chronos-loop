"""VRF-02 Domain Invariant Checker (分野別不変制約チェッカー).

設計 §C VRF-02: 分野固有ルール (予定違反0、提出整合性、絶対下限、
種目制限、市場価値ガードレール等) を設定駆動で機械検査し、違反0で PASS、
1件でもあれば理由コード付きで差し戻す。

制約はコードに埋め込まず設定 (dict のリスト) で注入する。Public Core に
固有の数値・固有名詞は持たない。欠けたフィールドは「合格」ではなく違反
(検査できていないものを PASS にしない)。未知の演算子は構築時に例外で
落とす (fail-closed)。

制約定義の例:
  {"id": "floor", "field": "amount", "op": ">=", "value": 100,
   "code": "BELOW_FLOOR", "message": "下限を割っている"}
  {"id": "no-violations", "field": "days[].violations", "op": "==", "value": 0}
  {"id": "total", "field": "items[].amount", "aggregate": "sum",
   "op": "<=", "value_field": "budget"}
  {"id": "banned", "field": "exercises", "op": "disjoint",
   "value": ["barbell_squat"]}
  {"id": "unique-ids", "field": "rows[].id", "op": "unique"}
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

PASS = "PASS"
FAIL = "FAIL"

_MISSING = object()


@dataclass
class InvariantViolation:
    constraint_id: str
    code: str
    message: str
    field_path: str = ""
    actual: Any = None
    expected: Any = None
    severity: str = "error"          # error | warning (warning は PASS を妨げない)


@dataclass
class InvariantReport:
    domain: str
    violations: list = field(default_factory=list)   # error のみ
    warnings: list = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.violations

    @property
    def verdict(self) -> str:
        return PASS if self.passed else FAIL

    def codes(self) -> list:
        return [v.code for v in self.violations]


def _resolve(data: Any, field_path: str) -> list:
    """ドット区切りパスを解決し [(具体パス, 値)] を返す。

    "days[].violations" の [] はリスト全要素へ展開する。
    途中で欠けたら値 _MISSING の1件を返す (黙って消えない)。
    """
    if field_path in ("", "$"):
        return [("$", data)]
    parts = field_path.split(".")
    current = [("$", data)]
    for part in parts:
        expand = part.endswith("[]")
        key = part[:-2] if expand else part
        nxt = []
        for path, value in current:
            if value is _MISSING:
                nxt.append((path, _MISSING))
                continue
            if key:
                if isinstance(value, dict) and key in value:
                    value = value[key]
                    path = f"{path}.{key}"
                elif isinstance(value, (list, tuple)) and key.lstrip("-").isdigit():
                    idx = int(key)
                    if -len(value) <= idx < len(value):
                        value = value[idx]
                        path = f"{path}[{idx}]"
                    else:
                        nxt.append((f"{path}[{idx}]", _MISSING))
                        continue
                else:
                    nxt.append((f"{path}.{key}", _MISSING))
                    continue
            if expand:
                if isinstance(value, (list, tuple)):
                    if not value:
                        nxt.append((f"{path}[]", _MISSING))
                    for i, item in enumerate(value):
                        nxt.append((f"{path}[{i}]", item))
                else:
                    nxt.append((f"{path}[]", _MISSING))
            else:
                nxt.append((path, value))
        current = nxt
    return current


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# 演算子: (actual, expected) -> bool。型が合わない場合は False (違反)。
def _cmp(fn):
    def check(actual, expected):
        if not (_is_number(actual) and _is_number(expected)):
            return False
        return fn(actual, expected)
    return check


_OPERATORS = {
    ">=": _cmp(lambda a, e: a >= e), "ge": _cmp(lambda a, e: a >= e),
    "min": _cmp(lambda a, e: a >= e),
    ">": _cmp(lambda a, e: a > e), "gt": _cmp(lambda a, e: a > e),
    "<=": _cmp(lambda a, e: a <= e), "le": _cmp(lambda a, e: a <= e),
    "max": _cmp(lambda a, e: a <= e),
    "<": _cmp(lambda a, e: a < e), "lt": _cmp(lambda a, e: a < e),
    "==": lambda a, e: a == e, "eq": lambda a, e: a == e,
    "!=": lambda a, e: a != e, "ne": lambda a, e: a != e,
    "in": lambda a, e: isinstance(e, (list, tuple, set)) and a in e,
    "not_in": lambda a, e: isinstance(e, (list, tuple, set)) and a not in e,
    # actual がリストで、禁止集合と交わらないこと (種目制限など)
    "disjoint": lambda a, e: (isinstance(a, (list, tuple, set))
                              and isinstance(e, (list, tuple, set))
                              and not (set(a) & set(e))),
    # actual がリストで、必須要素をすべて含むこと
    "contains_all": lambda a, e: (isinstance(a, (list, tuple, set))
                                  and isinstance(e, (list, tuple, set))
                                  and set(e) <= set(a)),
    "non_empty": lambda a, e: isinstance(a, (str, list, dict)) and len(a) > 0,
    "empty": lambda a, e: isinstance(a, (str, list, dict)) and len(a) == 0,
    "length_ge": lambda a, e: (isinstance(a, (str, list, dict))
                               and _is_number(e) and len(a) >= e),
    "length_le": lambda a, e: (isinstance(a, (str, list, dict))
                               and _is_number(e) and len(a) <= e),
    "length_eq": lambda a, e: (isinstance(a, (str, list, dict))
                               and _is_number(e) and len(a) == e),
}

# 集合全体に効く演算子 (展開された値のリストに対して1回だけ判定)
_COLLECTION_OPS = {"unique", "sum_ge", "sum_le", "sum_eq", "count_eq",
                   "count_ge", "count_le", "all_eq_zero"}
_AGGREGATES = {"sum", "count", "min", "max"}


@dataclass
class Constraint:
    id: str
    field: str
    op: str
    value: Any = None
    value_field: Optional[str] = None   # 比較相手をデータ内の別フィールドから取る
    aggregate: Optional[str] = None     # sum | count | min | max
    code: str = ""
    message: str = ""
    severity: str = "error"
    required: bool = True               # False なら欠落を許す

    @classmethod
    def from_dict(cls, raw: dict) -> "Constraint":
        if not isinstance(raw, dict):
            raise ValueError(f"制約定義が dict ではない: {raw!r}")
        unknown = set(raw) - {f for f in cls.__dataclass_fields__}
        if unknown:
            raise ValueError(f"制約定義に未知のキー: {sorted(unknown)}")
        for key in ("id", "field", "op"):
            if key not in raw:
                raise ValueError(f"制約定義に {key} がない: {raw!r}")
        return cls(**raw)

    def validate(self) -> None:
        if self.op not in _OPERATORS and self.op not in _COLLECTION_OPS:
            raise ValueError(f"未知の演算子: {self.op} (制約 {self.id})")
        if self.aggregate is not None and self.aggregate not in _AGGREGATES:
            raise ValueError(f"未知の集計: {self.aggregate} (制約 {self.id})")
        if self.severity not in ("error", "warning"):
            raise ValueError(f"未知の severity: {self.severity} (制約 {self.id})")
        if self.value is None and self.value_field is None \
                and self.op not in ("non_empty", "empty", "unique",
                                    "all_eq_zero"):
            raise ValueError(
                f"制約 {self.id} に value も value_field もない")


class DomainInvariantChecker:
    """設定駆動の分野別不変制約チェッカー。"""

    def __init__(self, domain: str, constraints):
        self.domain = domain
        self.constraints = []
        seen_ids = set()
        for raw in constraints:
            c = raw if isinstance(raw, Constraint) else Constraint.from_dict(raw)
            c.validate()
            if c.id in seen_ids:
                raise ValueError(f"制約IDが重複: {c.id}")
            seen_ids.add(c.id)
            self.constraints.append(c)

    @classmethod
    def from_config(cls, config: dict) -> "DomainInvariantChecker":
        """{"domain": "...", "constraints": [...]} 形式の設定から作る。"""
        if not isinstance(config, dict) or "constraints" not in config:
            raise ValueError("設定に constraints がない")
        return cls(config.get("domain", "default"), config["constraints"])

    def check(self, data: Any) -> InvariantReport:
        report = InvariantReport(domain=self.domain)
        for c in self.constraints:
            for v in self._check_one(c, data):
                (report.warnings if v.severity == "warning"
                 else report.violations).append(v)
        return report

    # ------------------------------------------------------------ 個別
    def _violation(self, c, code, message, path="", actual=None, expected=None):
        return InvariantViolation(
            constraint_id=c.id, code=code or c.code or "INVARIANT_VIOLATION",
            message=message or c.message or f"制約 {c.id} に違反",
            field_path=path, actual=actual, expected=expected,
            severity=c.severity)

    def _expected(self, c, data):
        if c.value_field is not None:
            resolved = _resolve(data, c.value_field)
            if len(resolved) == 1 and resolved[0][1] is not _MISSING:
                return resolved[0][1], True
            return None, False
        return c.value, True

    def _check_one(self, c: Constraint, data) -> list:
        resolved = _resolve(data, c.field)
        values = [v for _, v in resolved]
        missing = [p for p, v in resolved if v is _MISSING]
        expected, expected_ok = self._expected(c, data)
        if not expected_ok:
            return [self._violation(
                c, "MISSING_EXPECTED_FIELD",
                f"比較相手フィールド {c.value_field} がない",
                c.value_field or "")]
        if missing and c.required:
            # 空リスト展開 ([] の中身なし) も「検査対象なし」として違反にする。
            # 違反0必須の制約が、対象が消えたことで素通りするのを防ぐ。
            return [self._violation(
                c, "MISSING_FIELD", f"検査対象 {c.field} がない",
                p, actual=None, expected=expected) for p in missing]
        present = [(p, v) for p, v in resolved if v is not _MISSING]
        if not present:
            return []  # required=False で対象なし → 許す

        if c.op in _COLLECTION_OPS:
            return self._check_collection(c, present, expected)
        if c.aggregate is not None:
            return self._check_aggregate(c, present, expected)

        violations = []
        check = _OPERATORS[c.op]
        for path, value in present:
            if not check(value, expected):
                violations.append(self._violation(
                    c, c.code, c.message, path,
                    actual=value, expected=expected))
        return violations

    def _check_aggregate(self, c, present, expected) -> list:
        values = [v for _, v in present]
        if c.aggregate == "count":
            actual = len(values)
        elif all(_is_number(v) for v in values):
            actual = {"sum": sum(values), "min": min(values),
                      "max": max(values)}[c.aggregate]
        else:
            return [self._violation(
                c, "NON_NUMERIC_AGGREGATE",
                f"集計 {c.aggregate} の対象に数値でない値がある",
                c.field, actual=values, expected=expected)]
        if not _OPERATORS[c.op](actual, expected):
            return [self._violation(c, c.code, c.message, c.field,
                                    actual=actual, expected=expected)]
        return []

    def _check_collection(self, c, present, expected) -> list:
        # field がリストそのものを指す場合は要素へ展開する
        if len(present) == 1 and isinstance(present[0][1], (list, tuple)):
            path, seq = present[0]
            present = [(f"{path}[{i}]", v) for i, v in enumerate(seq)]
        values = [v for _, v in present]
        if c.op == "unique":
            seen, dups = set(), []
            for v in values:
                key = repr(v)
                if key in seen and v not in dups:
                    dups.append(v)
                seen.add(key)
            if dups:
                return [self._violation(
                    c, c.code or "DUPLICATE_VALUE",
                    c.message or "重複した値がある", c.field,
                    actual=dups, expected="unique")]
            return []
        if c.op == "all_eq_zero":
            bad = [(p, v) for p, v in present if v != 0]
            return [self._violation(c, c.code, c.message, p,
                                    actual=v, expected=0) for p, v in bad]
        if c.op.startswith("count_"):
            actual = len(values)
            op = {"count_eq": "==", "count_ge": ">=", "count_le": "<="}[c.op]
            if not _OPERATORS[op](actual, expected):
                return [self._violation(c, c.code, c.message, c.field,
                                        actual=actual, expected=expected)]
            return []
        # sum_*
        if not all(_is_number(v) for v in values):
            return [self._violation(
                c, "NON_NUMERIC_AGGREGATE", "合計の対象に数値でない値がある",
                c.field, actual=values, expected=expected)]
        actual = sum(values)
        op = {"sum_ge": ">=", "sum_le": "<=", "sum_eq": "=="}[c.op]
        if not _OPERATORS[op](actual, expected):
            return [self._violation(c, c.code, c.message, c.field,
                                    actual=actual, expected=expected)]
        return []
