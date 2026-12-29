"""PUB-01 公開パッケージ生成と公開ゲート。

クリーン抽出の上に README / アーキテクチャ / ADR雛形 / 試験結果集計を
生成し、全体を再走査する。ライセンス未確定の間は公開ロック
（LICENSE_UNDECIDED で HARD_DENY）を物理的に置く。

このモジュールは公開・push・外部送信を一切行わない。publish() は
常に拒否する。実際の公開はユーザー承認と最終走査を経た別工程の仕事。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..contracts.types import GATE_ALLOW, GATE_DENY, GATE_HOLD, GateResult
from .extractor import ExtractionRefused, extract_clean, rollback_extraction
from .scanner import PublishConfig, ScanReport, scan_tree

LOCK_FILE = "PUBLISH_LOCK.md"
PACKAGE_MANIFEST = "PACKAGE_MANIFEST.json"


class PublishRefused(RuntimeError):
    """この基盤からは公開しない（外部送信経路を持たない）。"""


@dataclass(frozen=True)
class TestSuiteResult:
    name: str
    passed: int
    failed: int = 0
    skipped: int = 0

    def __post_init__(self) -> None:
        for label, value in (("passed", self.passed), ("failed", self.failed),
                             ("skipped", self.skipped)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{label} must be a non-negative int: {value!r}")
        if not self.name.strip():
            raise ValueError("test suite name must not be empty")

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.skipped


@dataclass
class PackageResult:
    dest: Path
    generated_files: list[str] = field(default_factory=list)
    scan: ScanReport | None = None
    license_name: str | None = None
    gate: GateResult | None = None

    @property
    def publish_locked(self) -> bool:
        return self.license_name is None or not (self.scan and self.scan.is_clean)


def aggregate_test_results(suites: list[TestSuiteResult]) -> dict:
    totals = {"passed": sum(s.passed for s in suites),
              "failed": sum(s.failed for s in suites),
              "skipped": sum(s.skipped for s in suites)}
    totals["total"] = totals["passed"] + totals["failed"] + totals["skipped"]
    decided = totals["passed"] + totals["failed"]
    totals["pass_rate"] = (totals["passed"] / decided) if decided else None
    return totals


def render_test_results(suites: list[TestSuiteResult]) -> str:
    totals = aggregate_test_results(suites)
    lines = ["# Test Results", "",
             "| Suite | Passed | Failed | Skipped | Total |",
             "|---|---:|---:|---:|---:|"]
    for s in suites:
        lines.append(f"| {s.name} | {s.passed} | {s.failed} | "
                     f"{s.skipped} | {s.total} |")
    lines.append(f"| **Total** | **{totals['passed']}** | "
                 f"**{totals['failed']}** | **{totals['skipped']}** | "
                 f"**{totals['total']}** |")
    lines.append("")
    if totals["pass_rate"] is None:
        lines.append("Pass rate: n/a (no decided tests)")
    else:
        lines.append(f"Pass rate (passed / (passed + failed)): "
                     f"{totals['pass_rate']:.1%}")
    return "\n".join(lines) + "\n"


def render_readme(project_name: str, description: str,
                  components: list[str]) -> str:
    lines = [f"# {project_name}", "", description, ""]
    if components:
        lines += ["## Components", ""]
        lines += [f"- {c}" for c in components]
        lines.append("")
    lines += ["## Status", "",
              "Clean-room public export. Personal data, credentials and "
              "private overlay material are excluded and verified by an "
              "automated leak scan (0 findings required).", ""]
    return "\n".join(lines)


def render_architecture(project_name: str, components: list[str]) -> str:
    lines = [f"# Architecture: {project_name}", "",
             "## Boundary", "",
             "- Public Core: reusable engine code, no personal data.",
             "- Private Overlay: personal configuration injected at "
             "runtime; never exported.", ""]
    if components:
        lines += ["## Components", ""]
        lines += [f"- {c}" for c in components]
        lines.append("")
    lines += ["## Export", "",
              "Exports are history-free copies, re-scanned after copying. "
              "Existing output directories are never overwritten.", ""]
    return "\n".join(lines)


def render_adr_template() -> str:
    return ("# ADR-0001: <title>\n\n"
            "## Status\n\nProposed\n\n"
            "## Context\n\n<what forces are at play>\n\n"
            "## Decision\n\n<what was decided>\n\n"
            "## Consequences\n\n<what becomes easier or harder>\n")


def publish_gate(license_name: str | None, scan: ScanReport | None,
                 user_approved: bool = False) -> GateResult:
    """公開可否の判定だけを行う。実行はしない。"""
    if not license_name:
        return GateResult(GATE_DENY, "license undecided", "LICENSE_UNDECIDED")
    if scan is None or not scan.is_clean:
        return GateResult(GATE_DENY, "leak scan not clean", "LEAK_SCAN")
    if not user_approved:
        return GateResult(GATE_HOLD, "waiting for owner approval",
                          "OWNER_APPROVAL")
    return GateResult(GATE_ALLOW, "license set, scan clean, owner approved",
                      "PUBLISH")


def publish(*_args, **_kwargs):
    """公開経路は持たない。誤って呼ばれても外部へ何も送らない。"""
    raise PublishRefused(
        "publishing is out of scope for this module; owner approval and a "
        "separate final scan are required")


def build_public_package(source: str | Path, dest: str | Path,
                         config: PublishConfig | None = None,
                         project_name: str = "Public Core",
                         description: str = "Reusable agent core.",
                         components: list[str] | None = None,
                         test_suites: list[TestSuiteResult] | None = None,
                         license_name: str | None = None) -> PackageResult:
    """クリーン抽出＋公開文書生成＋全体再走査。再走査で漏洩が出たら
    抽出ごとロールバック（退避）して失敗を返す。"""
    cfg = config or PublishConfig()
    components = components or []
    test_suites = test_suites or []
    extraction = extract_clean(source, dest, cfg)
    dest_path = extraction.dest
    docs = {
        "README.md": render_readme(project_name, description, components),
        "ARCHITECTURE.md": render_architecture(project_name, components),
        "docs/adr/0001-template.md": render_adr_template(),
        "TEST_RESULTS.md": render_test_results(test_suites),
    }
    if license_name:
        docs["LICENSE"] = f"SPDX-License-Identifier: {license_name}\n"
    else:
        docs[LOCK_FILE] = (
            "# Publish Lock\n\n"
            "License is undecided (LICENSE_UNDECIDED). Publishing is "
            "hard-denied until the owner chooses a license and approves "
            "the final scan.\n")
    generated: list[str] = []
    preserved: list[str] = []
    try:
        for rel, content in docs.items():
            target = dest_path / rel
            if target.exists():
                # 既存 README/LICENSE 等は保持し、不足分だけ生成する
                preserved.append(rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            generated.append(rel)
        totals = aggregate_test_results(test_suites)
        manifest = {
            "kind": "public_package",
            "project_name": project_name,
            "license": license_name,
            "publish_locked": license_name is None,
            "generated_files": generated,
            "preserved_files": preserved,
            "extracted_file_count": extraction.file_count,
            "excluded_count": len(extraction.excluded),
            "test_totals": totals,
        }
        if (dest_path / PACKAGE_MANIFEST).exists():
            raise ExtractionRefused(
                "generated manifest would overwrite existing file: "
                + PACKAGE_MANIFEST)
        (dest_path / PACKAGE_MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        generated.append(PACKAGE_MANIFEST)
        scan = scan_tree(dest_path, cfg)
        if not scan.is_clean:
            raise ExtractionRefused(
                f"package scan found {scan.leak_count} leak(s): "
                f"{scan.by_category()}")
    except BaseException:
        rollback_extraction(dest_path)  # 削除せず退避してから失敗を伝える
        raise
    return PackageResult(dest=dest_path, generated_files=generated,
                         scan=scan, license_name=license_name,
                         gate=publish_gate(license_name, scan))
