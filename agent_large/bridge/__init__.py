"""INIT-12 移行ブリッジ: 棚卸し・共通読取・一方向複製・照合・隔離切替。

独立二重書きは禁止（レビュー修正B）。本番キューには書かない。
"""
from .inventory import (
    QUEUE_ROUTES, ExistenceResult, RouteEntry, RouteKind, check_existence,
    missing_routes, with_indirect_routes,
)
from .ledger_read import (
    Snapshot, StaleRevisionError, default_is_target, snapshot,
)
from .replicate import (
    OutsideSandboxError, Reconciliation, ReplicationReceipt,
    ensure_inside_sandbox, one_way_replicate, reconcile,
)
from .switch import (
    DualWriteError, IsolatedSwitch, StaleGenerationError, SwitchResult,
    WriterLockError,
)

__all__ = [
    "QUEUE_ROUTES", "ExistenceResult", "RouteEntry", "RouteKind",
    "check_existence", "missing_routes", "with_indirect_routes",
    "Snapshot", "StaleRevisionError", "default_is_target", "snapshot",
    "OutsideSandboxError", "Reconciliation", "ReplicationReceipt",
    "ensure_inside_sandbox", "one_way_replicate", "reconcile",
    "DualWriteError", "IsolatedSwitch", "StaleGenerationError",
    "SwitchResult", "WriterLockError",
]
