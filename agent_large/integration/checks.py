"""INIT-13 統合基盤: 契約v2 の統合検査 (レビュー判定 §7, §11)。

manifest・28部品契約ファイル・生成物ドリフト・状態遷移表を一括検査し、
問題の一覧を返す。INIT-13 だけが統合候補を確定できるため、確定前に
この検査が空 (問題0) であることを条件にする。

Public Core: 個人情報を含まない。
"""
from __future__ import annotations

import json
import os

from ..contracts import generate_v2
from ..contracts.transitions import transition_counts
from .ownership import check_component_ownership

_CONTRACTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "..", "contracts")
V2_DIR = os.path.normpath(os.path.join(_CONTRACTS_DIR, "v2"))


def load_manifest(v2_dir=None):
    """機械可読 manifest (manifest.json) を読む。"""
    path = os.path.join(v2_dir or V2_DIR, "manifest.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def check_contract_files(manifest, v2_dir=None):
    """28部品 × 契約7ファイルの実在と JSON 妥当性を検査する。"""
    root = v2_dir or V2_DIR
    problems = []
    for component in manifest.get("components", []):
        for filename in manifest.get("component_contract_files", []):
            path = os.path.join(root, "components", component, filename)
            if not os.path.isfile(path):
                problems.append(f"missing contract file: {component}/{filename}")
            elif filename.endswith(".json"):
                try:
                    with open(path, encoding="utf-8") as fh:
                        json.load(fh)
                except (OSError, ValueError) as exc:
                    problems.append(f"invalid JSON: {component}/{filename}: {exc}")
    return problems


def check_generated_drift(v2_dir=None):
    """生成物が生成器の正本と一致するか検査する (手編集ドリフト検出)。"""
    root = v2_dir or V2_DIR
    problems = []
    for relpath, expected in sorted(generate_v2.build_artifacts().items()):
        path = os.path.join(root, relpath)
        if not os.path.isfile(path):
            problems.append(f"generated file missing: {relpath}")
            continue
        with open(path, encoding="utf-8") as fh:
            if fh.read() != expected:
                problems.append(f"generated file drifted: {relpath}")
    return problems


def check_transition_tables():
    """工程121組・操作25組、許可27組・7組であることを検査する。"""
    step_total, step_allowed, eff_total, eff_allowed = transition_counts()
    problems = []
    if (step_total, step_allowed) != (121, 27):
        problems.append(
            f"step transitions: expected 121 pairs / 27 allowed, "
            f"got {step_total} / {step_allowed}")
    if (eff_total, eff_allowed) != (25, 7):
        problems.append(
            f"effect transitions: expected 25 pairs / 7 allowed, "
            f"got {eff_total} / {eff_allowed}")
    return problems


def run_integration_checks(v2_dir=None):
    """全統合検査を実行し、問題の一覧を返す (空なら統合候補確定可)。"""
    manifest = load_manifest(v2_dir)
    problems = []
    problems += check_component_ownership(manifest)
    problems += check_contract_files(manifest, v2_dir)
    problems += check_generated_drift(v2_dir)
    problems += check_transition_tables()
    return problems
