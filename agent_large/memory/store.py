"""MEM-01 Four-Tier Memory Store.

Layers (physically separated so summaries cannot overwrite rules):
  1 episodic   - append-only raw log, hash-chained, never mutated/deleted
  2 canonical  - single source of truth per key, epoch-guarded
  3 semantic   - preference/goal nodes; superseding keeps history
  4 procedural - pointers only (canonical_path + rule_id), no rule body

Every record is addressable as a Pointer(canonical_path, record_id).
Public Core: callers inject data; this module ships no personal data.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..contracts.types import canonical, sha256_hex

LAYERS = ("episodic", "canonical", "semantic", "procedural")


class MemoryError_(Exception):
    pass


class ImmutableViolation(MemoryError_):
    pass


class StaleEpoch(MemoryError_):
    pass


class DuplicateRecord(MemoryError_):
    pass


@dataclass(frozen=True)
class Pointer:
    layer: str
    canonical_path: str
    record_id: str

    def __str__(self) -> str:
        return f"{self.canonical_path}#{self.record_id}"


@dataclass
class SearchHit:
    pointer: Pointer
    score: float
    snippet: str


@dataclass
class EpisodicRecord:
    record_id: str
    text: str
    source: str = ""
    ts: float = field(default_factory=time.time)
    prev_hash: str = ""
    hash: str = ""

    def compute_hash(self) -> str:
        body = {k: v for k, v in asdict(self).items() if k != "hash"}
        return sha256_hex(canonical(body))


@dataclass
class CanonicalRecord:
    key: str
    value: object
    epoch: int
    evidence_ids: tuple = ()
    ts: float = field(default_factory=time.time)


@dataclass
class SemanticNode:
    node_id: str
    kind: str            # preference / long_term_goal / context / tendency
    statement: str
    evidence_ids: tuple = ()
    status: str = "active"   # active / superseded
    superseded_by: str = ""
    ts: float = field(default_factory=time.time)


@dataclass
class ProceduralPointer:
    rule_id: str
    canonical_path: str
    trigger: str
    title: str = ""


_TOKEN = re.compile(r"[0-9A-Za-z]+|[^\s0-9A-Za-z_]")


def _tokens(text: str) -> set:
    return {t.lower() for t in _TOKEN.findall(text or "") if t.strip()}


class FourTierMemory:
    """In-memory store with optional JSON persistence under `root`.

    Persistence layout: episodic.jsonl (append-only), canonical.json,
    semantic.json, procedural.json. Episodic hash chain is verified on load;
    a tampered line raises ImmutableViolation instead of being trusted.
    """

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root else None
        self._episodic: list[EpisodicRecord] = []
        self._episodic_ids: set = set()
        self._canonical: dict[str, CanonicalRecord] = {}
        self._semantic: dict[str, SemanticNode] = {}
        self._procedural: dict[str, ProceduralPointer] = {}
        if self.root:
            self.root.mkdir(parents=True, exist_ok=True)
            self._load()

    # ---------- paths / pointers ----------
    def _path(self, layer: str) -> str:
        name = {"episodic": "episodic.jsonl", "canonical": "canonical.json",
                "semantic": "semantic.json", "procedural": "procedural.json"}[layer]
        return str(self.root / name) if self.root else f"memory://{name}"

    def pointer(self, layer: str, record_id: str) -> Pointer:
        if layer not in LAYERS:
            raise MemoryError_(f"unknown layer: {layer}")
        return Pointer(layer, self._path(layer), record_id)

    # ---------- Layer 1: episodic (immutable) ----------
    def append_episode(self, text: str, source: str = "",
                       record_id: str | None = None) -> Pointer:
        if not text or not text.strip():
            raise MemoryError_("episode text must be non-empty")
        rid = record_id or uuid.uuid4().hex
        if rid in self._episodic_ids:
            raise DuplicateRecord(f"episode id already exists: {rid}")
        prev = self._episodic[-1].hash if self._episodic else ""
        rec = EpisodicRecord(rid, text, source, prev_hash=prev)
        rec.hash = rec.compute_hash()
        self._episodic.append(rec)
        self._episodic_ids.add(rid)
        if self.root:
            with open(self.root / "episodic.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
        return self.pointer("episodic", rid)

    def get_episode(self, record_id: str) -> EpisodicRecord:
        for rec in self._episodic:
            if rec.record_id == record_id:
                return rec
        raise KeyError(record_id)

    def verify_episodic_chain(self) -> bool:
        prev = ""
        for rec in self._episodic:
            if rec.prev_hash != prev or rec.hash != rec.compute_hash():
                return False
            prev = rec.hash
        return True

    # No update/delete API for episodes by design; these guards make the
    # immutability explicit for callers that try generic mutation.
    def update_episode(self, *a, **k):
        raise ImmutableViolation("episodic layer is append-only")

    def delete_episode(self, *a, **k):
        raise ImmutableViolation("episodic layer is append-only")

    # ---------- Layer 2: canonical state (one source per key) ----------
    def set_canonical(self, key: str, value, epoch: int,
                      evidence_ids=()) -> Pointer:
        cur = self._canonical.get(key)
        if cur is not None and epoch <= cur.epoch:
            raise StaleEpoch(
                f"key {key}: epoch {epoch} <= current {cur.epoch}; write refused")
        self._canonical[key] = CanonicalRecord(
            key, value, epoch, tuple(evidence_ids))
        self._save_json("canonical.json",
                        {k: asdict(v) for k, v in self._canonical.items()})
        return self.pointer("canonical", key)

    def get_canonical(self, key: str, default=None):
        rec = self._canonical.get(key)
        return rec.value if rec else default

    # ---------- Layer 3: semantic (supersede, never erase) ----------
    def add_semantic(self, kind: str, statement: str, evidence_ids=(),
                     node_id: str | None = None) -> Pointer:
        if not evidence_ids:
            raise MemoryError_("semantic node requires evidence_ids (provenance)")
        nid = node_id or uuid.uuid4().hex
        if nid in self._semantic:
            raise DuplicateRecord(nid)
        self._semantic[nid] = SemanticNode(
            nid, kind, statement, tuple(evidence_ids))
        self._save_semantic()
        return self.pointer("semantic", nid)

    def supersede_semantic(self, old_id: str, kind: str, statement: str,
                           evidence_ids=()) -> Pointer:
        old = self._semantic.get(old_id)
        if old is None:
            raise KeyError(old_id)
        if old.status != "active":
            raise MemoryError_(f"node {old_id} already {old.status}")
        ptr = self.add_semantic(kind, statement, evidence_ids)
        old.status = "superseded"
        old.superseded_by = ptr.record_id
        self._save_semantic()
        return ptr

    def semantic_nodes(self, active_only: bool = True) -> list[SemanticNode]:
        return [n for n in self._semantic.values()
                if not active_only or n.status == "active"]

    # ---------- Layer 4: procedural (pointer only, no body) ----------
    def add_procedural(self, rule_id: str, canonical_path: str,
                       trigger: str, title: str = "", **kw) -> Pointer:
        if "body" in kw or "text" in kw:
            raise MemoryError_(
                "procedural layer stores pointers only; rule body stays in "
                "the canonical file and is read at execution time")
        if rule_id in self._procedural:
            raise DuplicateRecord(rule_id)
        self._procedural[rule_id] = ProceduralPointer(
            rule_id, canonical_path, trigger, title)
        self._save_json("procedural.json",
                        {k: asdict(v) for k, v in self._procedural.items()})
        return Pointer("procedural", canonical_path, rule_id)

    def resolve_procedural(self, rule_id: str, reader=None) -> str:
        """Read the rule from its canonical file at execution time."""
        p = self._procedural.get(rule_id)
        if p is None:
            raise KeyError(rule_id)
        if reader is not None:
            return reader(p.canonical_path, p.rule_id)
        return Path(p.canonical_path).read_text(encoding="utf-8")

    # ---------- search across layers ----------
    def search(self, query: str, layers=LAYERS, limit: int = 20,
               include_superseded: bool = False) -> list[SearchHit]:
        qt = _tokens(query)
        if not qt:
            return []
        hits: list[SearchHit] = []

        def consider(layer, rid, text):
            tt = _tokens(text)
            overlap = len(qt & tt)
            if overlap:
                hits.append(SearchHit(self.pointer(layer, rid),
                                      overlap / len(qt), text[:160]))

        if "episodic" in layers:
            for r in self._episodic:
                consider("episodic", r.record_id, r.text)
        if "canonical" in layers:
            for r in self._canonical.values():
                consider("canonical", r.key, f"{r.key} {r.value}")
        if "semantic" in layers:
            for n in self.semantic_nodes(active_only=not include_superseded):
                consider("semantic", n.node_id, f"{n.kind} {n.statement}")
        if "procedural" in layers:
            for p in self._procedural.values():
                consider("procedural", p.rule_id,
                         f"{p.rule_id} {p.trigger} {p.title}")
        hits.sort(key=lambda h: (-h.score, h.pointer.layer, h.pointer.record_id))
        return hits[:limit]

    def context_pack(self, query: str, limit: int = 20) -> list[dict]:
        """Pointers (canonical path + ID) for injection, not copied bodies
        for the procedural layer."""
        return [{"layer": h.pointer.layer, "path": h.pointer.canonical_path,
                 "id": h.pointer.record_id, "score": round(h.score, 4)}
                for h in self.search(query, limit=limit)]

    # ---------- persistence ----------
    def _save_json(self, name, obj):
        if self.root:
            (self.root / name).write_text(
                json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")

    def _save_semantic(self):
        self._save_json("semantic.json",
                        {k: asdict(v) for k, v in self._semantic.items()})

    def _load(self):
        ep = self.root / "episodic.jsonl"
        if ep.exists():
            prev = ""
            for line in ep.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = EpisodicRecord(**json.loads(line))
                if rec.prev_hash != prev or rec.hash != rec.compute_hash():
                    raise ImmutableViolation(
                        f"episodic chain broken at {rec.record_id}")
                prev = rec.hash
                self._episodic.append(rec)
                self._episodic_ids.add(rec.record_id)
        for name, cls, attr, key in (
                ("canonical.json", CanonicalRecord, "_canonical", "key"),
                ("semantic.json", SemanticNode, "_semantic", "node_id"),
                ("procedural.json", ProceduralPointer, "_procedural", "rule_id")):
            f = self.root / name
            if f.exists():
                data = json.loads(f.read_text(encoding="utf-8"))
                store = {}
                for v in data.values():
                    if "evidence_ids" in v:
                        v["evidence_ids"] = tuple(v["evidence_ids"])
                    store[v[key]] = cls(**v)
                setattr(self, attr, store)
