"""INIT-00 共通型。Public Core: 個人情報を含まない。"""
from __future__ import annotations
import hashlib, json, time, uuid
from dataclasses import dataclass, field, asdict

TASK_STATES = ("ready","running","scheduled","blocked-judge","blocked-limit",
               "blocked-gate","blocked-user-fact","done","failed","held")
GATE_ALLOW, GATE_HOLD, GATE_DENY = "ALLOW", "HOLD_FOR_USER_GATE", "HARD_DENY"

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()

@dataclass
class Event:
    component: str
    type: str
    task_id: str = ""
    epoch: int = 0
    payload: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    prev_hash: str = ""
    hash: str = ""
    def compute_hash(self) -> str:
        body = {k: v for k, v in asdict(self).items() if k != "hash"}
        return sha256_hex(canonical(body))
    def seal(self, prev_hash: str) -> "Event":
        self.prev_hash = prev_hash
        self.hash = self.compute_hash()
        return self
    def verify(self) -> bool:
        return bool(self.hash) and self.hash == self.compute_hash()

@dataclass
class Evidence:
    path: str
    sha256: str
    size: int
    kind: str = "file"
    verified: bool = False

@dataclass
class GateResult:
    decision: str
    reason: str = ""
    category: str = ""
