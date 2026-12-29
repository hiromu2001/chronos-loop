"""契約v2 模擬実装: KRN-04 分野横断優先度調停。

他部品の完成を待たずに単体テストするための契約準拠モック。
入力が input.schema.json に適合しない場合は ValueError。
生成物: 手で編集しない (contracts/generate_v2.py が正本)。
"""
from __future__ import annotations

SPEC = {'component': 'KRN-04', 'inputs': {'candidates': 'array', 'resource_budget': 'object'}, 'outputs': {'ranked_task_ids': ['task-example-1'], 'scores': {'task-example-1': 1.5}}}

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def run(payload):
    if not isinstance(payload, dict):
        raise ValueError("invalid_input: payload must be an object")
    for field, typ in SPEC['inputs'].items():
        if field not in payload:
            raise ValueError(f'invalid_input: missing {field}')
        if not _TYPE_CHECKS[typ](payload[field]):
            raise ValueError(f'invalid_input: {field} must be {typ}')
    extra = sorted(set(payload) - set(SPEC['inputs']))
    if extra:
        raise ValueError(f'invalid_input: unexpected {extra}')
    return {'component': SPEC['component'], 'status': 'ok',
            'outputs': dict(SPEC['outputs'])}
