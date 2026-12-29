"""INIT-00 契約v2: 状態遷移表 (レビュー判定 §5-5, §11-1)。

既存台帳 (harness/ledger.py) の工程11状態・操作5状態と許可遷移を継承する。
期待結果は全組合せ (工程121組・操作25組) を明示データとして持つ。
許可は工程27組・操作7組で、それ以外は全て拒否。
``unknown`` から実行状態への直接遷移は禁止 (成否不明は照合を経る)。
新設計で追加する場合はこの表を明示的に改訂し、ADR を残す。

Public Core: 個人情報を含まない。
"""
from __future__ import annotations

STEP_STATES = ('planned', 'claimed', 'executing', 'verifying', 'verified', 'applied', 'failed', 'retry_wait', 'unknown', 'reconciling', 'blocked')

EFFECT_STATES = ('intent', 'dispatching', 'unknown', 'confirmed', 'failed')

# 工程遷移の期待結果: STEP_TRANSITIONS[遷移元][遷移先] = 許可なら True (121組)
STEP_TRANSITIONS = {'planned': {'planned': False,
             'claimed': True,
             'executing': False,
             'verifying': False,
             'verified': False,
             'applied': False,
             'failed': True,
             'retry_wait': False,
             'unknown': False,
             'reconciling': False,
             'blocked': True},
 'claimed': {'planned': True,
             'claimed': False,
             'executing': True,
             'verifying': False,
             'verified': False,
             'applied': False,
             'failed': True,
             'retry_wait': False,
             'unknown': False,
             'reconciling': False,
             'blocked': True},
 'executing': {'planned': False,
               'claimed': False,
               'executing': False,
               'verifying': True,
               'verified': False,
               'applied': False,
               'failed': True,
               'retry_wait': False,
               'unknown': True,
               'reconciling': False,
               'blocked': True},
 'verifying': {'planned': False,
               'claimed': False,
               'executing': False,
               'verifying': False,
               'verified': True,
               'applied': False,
               'failed': True,
               'retry_wait': False,
               'unknown': True,
               'reconciling': False,
               'blocked': True},
 'verified': {'planned': False,
              'claimed': False,
              'executing': False,
              'verifying': False,
              'verified': False,
              'applied': True,
              'failed': False,
              'retry_wait': False,
              'unknown': False,
              'reconciling': False,
              'blocked': True},
 'applied': {'planned': False,
             'claimed': False,
             'executing': False,
             'verifying': False,
             'verified': False,
             'applied': False,
             'failed': False,
             'retry_wait': False,
             'unknown': False,
             'reconciling': False,
             'blocked': False},
 'failed': {'planned': False,
            'claimed': False,
            'executing': False,
            'verifying': False,
            'verified': False,
            'applied': False,
            'failed': False,
            'retry_wait': True,
            'unknown': False,
            'reconciling': False,
            'blocked': True},
 'retry_wait': {'planned': False,
                'claimed': True,
                'executing': False,
                'verifying': False,
                'verified': False,
                'applied': False,
                'failed': False,
                'retry_wait': False,
                'unknown': False,
                'reconciling': False,
                'blocked': True},
 'unknown': {'planned': False,
             'claimed': False,
             'executing': False,
             'verifying': False,
             'verified': False,
             'applied': False,
             'failed': False,
             'retry_wait': False,
             'unknown': False,
             'reconciling': True,
             'blocked': False},
 'reconciling': {'planned': False,
                 'claimed': False,
                 'executing': False,
                 'verifying': True,
                 'verified': False,
                 'applied': False,
                 'failed': True,
                 'retry_wait': False,
                 'unknown': True,
                 'reconciling': False,
                 'blocked': True},
 'blocked': {'planned': True,
             'claimed': False,
             'executing': False,
             'verifying': False,
             'verified': False,
             'applied': False,
             'failed': False,
             'retry_wait': False,
             'unknown': False,
             'reconciling': False,
             'blocked': False}}

# 操作遷移の期待結果: EFFECT_TRANSITIONS[遷移元][遷移先] = 許可なら True (25組)
EFFECT_TRANSITIONS = {'intent': {'intent': False,
            'dispatching': True,
            'unknown': False,
            'confirmed': False,
            'failed': True},
 'dispatching': {'intent': False,
                 'dispatching': False,
                 'unknown': True,
                 'confirmed': True,
                 'failed': True},
 'unknown': {'intent': False,
             'dispatching': False,
             'unknown': False,
             'confirmed': True,
             'failed': True},
 'confirmed': {'intent': False,
               'dispatching': False,
               'unknown': False,
               'confirmed': False,
               'failed': False},
 'failed': {'intent': False,
            'dispatching': False,
            'unknown': False,
            'confirmed': False,
            'failed': False}}


_TABLES = {"step": (STEP_STATES, STEP_TRANSITIONS),
           "effect": (EFFECT_STATES, EFFECT_TRANSITIONS)}


class UnknownStateError(ValueError):
    """遷移表にない状態名・種別。"""


def can_transition(kind, from_state, to_state) -> bool:
    """kind は "step" (工程) か "effect" (操作)。未知の状態は例外。"""
    if kind not in _TABLES:
        raise UnknownStateError(f"unknown transition kind: {kind!r}")
    states, table = _TABLES[kind]
    for state in (from_state, to_state):
        if state not in states:
            raise UnknownStateError(f"unknown {kind} state: {state!r}")
    return table[from_state][to_state]


def allowed_targets(kind, from_state):
    """遷移元から許可される遷移先の一覧 (状態定義順)。"""
    if kind not in _TABLES:
        raise UnknownStateError(f"unknown transition kind: {kind!r}")
    states, table = _TABLES[kind]
    if from_state not in states:
        raise UnknownStateError(f"unknown {kind} state: {from_state!r}")
    return [s for s in states if table[from_state][s]]


def transition_counts():
    """(工程の総組数, 工程の許可組数, 操作の総組数, 操作の許可組数)。"""
    def count(table):
        pairs = [(f, t) for f, row in table.items() for t in row]
        return len(pairs), sum(1 for f, t in pairs if table[f][t])
    step_total, step_allowed = count(STEP_TRANSITIONS)
    eff_total, eff_allowed = count(EFFECT_TRANSITIONS)
    return step_total, step_allowed, eff_total, eff_allowed
