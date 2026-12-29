"""MEM-04 Self-Improvement & Rule Upgrader (proposal generation only).

Generates the 3-point set -- (1) canonical-file patch proposal,
(2) trigger definition, (3) execution-path patch proposal -- plus a firing
test, from a feedback/audit finding. It NEVER auto-applies: bundles are
born `proposed`, require explicit approval, and this module contains no
code path that writes the patch anywhere.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field


@dataclass
class Finding:
    rule_id: str              # e.g. "R-EXAMPLE"
    summary: str              # what went wrong
    example: str              # concrete failing example (fictional in tests)
    slipped_because: str      # why existing checks missed it
    trigger: str              # when the rule should fire
    check_name: str           # machine-check name to add
    forbidden_pattern: str    # regex the new check should flag
    evidence_ids: tuple = ()


@dataclass
class ImprovementBundle:
    rule_id: str
    canonical_patch: str      # (1) proposal text for the canonical file
    trigger_definition: str   # (2) trigger-table row proposal
    execution_patch: str      # (3) lint/check code proposal (text only)
    firing_test: str          # generated test code (text only)
    diagnosis: str
    evidence_ids: tuple = ()
    status: str = "proposed"          # proposed -> approved/rejected (elsewhere)
    auto_applied: bool = False
    requires_approval: bool = True
    bundle_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)

    def validate(self) -> list[str]:
        problems = []
        for name in ("canonical_patch", "trigger_definition",
                     "execution_patch", "firing_test", "diagnosis"):
            if not getattr(self, name).strip():
                problems.append(f"empty {name}")
        if self.auto_applied:
            problems.append("auto_applied must stay False")
        if self.status != "proposed":
            problems.append(f"unexpected status {self.status}")
        return problems

    def apply(self, *a, **k):
        raise PermissionError(
            "MEM-04 never auto-applies; a human/approver gate must review "
            "the bundle and apply it through the normal change path")


def generate_bundle(finding: Finding) -> ImprovementBundle:
    for name in ("rule_id", "summary", "example", "slipped_because",
                 "trigger", "check_name", "forbidden_pattern"):
        if not getattr(finding, name).strip():
            raise ValueError(f"finding.{name} is required")
    try:
        re.compile(finding.forbidden_pattern)
    except re.error as exc:
        raise ValueError(f"forbidden_pattern is not a valid regex: {exc}") from exc
    if not re.search(finding.forbidden_pattern, finding.example):
        raise ValueError(
            "forbidden_pattern does not match the failing example; "
            "the generated check would not have caught it")

    canonical_patch = (
        f"## {finding.rule_id}\n"
        f"- Rule: {finding.summary}\n"
        f"- Failing example: {finding.example}\n"
        f"- Enforcement: machine check `{finding.check_name}` (see execution path)\n")
    trigger_definition = (
        f"| {finding.rule_id} | {finding.trigger} | "
        f"run check `{finding.check_name}`; block on match | - |")
    execution_patch = (
        "import re\n\n"
        f"def check_{finding.check_name}(text: str) -> bool:\n"
        f"    \"\"\"{finding.rule_id}: return True when the violation is present.\"\"\"\n"
        f"    return re.search({finding.forbidden_pattern!r}, text) is not None\n")
    firing_test = (
        "import unittest\n\n"
        f"class Test{finding.check_name.title().replace('_', '')}Firing(unittest.TestCase):\n"
        "    def test_fires_on_known_bad_example(self):\n"
        f"        self.assertTrue(check_{finding.check_name}({finding.example!r}))\n"
        "    def test_silent_on_clean_text(self):\n"
        f"        self.assertFalse(check_{finding.check_name}('clean example text'))\n")
    bundle = ImprovementBundle(
        rule_id=finding.rule_id,
        canonical_patch=canonical_patch,
        trigger_definition=trigger_definition,
        execution_patch=execution_patch,
        firing_test=firing_test,
        diagnosis=(f"Existing checks missed it because: "
                   f"{finding.slipped_because}"),
        evidence_ids=tuple(finding.evidence_ids))
    problems = bundle.validate()
    if problems:
        raise ValueError(f"generated bundle incomplete: {problems}")
    return bundle
