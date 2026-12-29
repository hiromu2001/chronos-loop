"""INIT-13 統合基盤: 所有権検査。

- 28部品が INIT 番号へ重複・欠落なく1つずつ割り当てられているか検査する。
- 変更パスが担当トラックの所有範囲内かを検査し、所有外差分を検出する。
  他担当領域への直接書込みは統合検査で拒否する。
- 契約は INIT-00 だけが変更でき、統合候補は INIT-13 だけが確定できる。

Public Core: 個人情報を含まない。
"""
from __future__ import annotations

import posixpath

# INIT番号 -> 所有パス接頭辞 (リポジトリルートからの相対)。末尾 / はディレクトリ。
# 契約v1のトラック所有 (contracts/CONTRACTS.md) をINIT番号へ対応付けたもの。
# テストは各トラックの対応ファイルのみ。
TRACK_PATHS = {
    "00": ("agent_large/contracts/",),
    "01": ("agent_large/kernel/ledger.py", "agent_large/kernel/__init__.py"),
    "02": ("agent_large/kernel/runner.py",),
    "03": ("agent_large/airoute/", "tests/test_airoute.py"),
    "04": ("agent_large/observe/intake.py", "agent_large/observe/poller.py"),
    "05": ("agent_large/kernel/dag.py", "agent_large/kernel/priority.py",
           "agent_large/observe/frontload.py"),
    "06": ("agent_large/observe/nocturnal.py", "tests/test_observe.py"),
    "07": ("agent_large/safety/", "tests/test_safety.py"),
    "08": ("agent_large/skill/", "tests/test_skill.py"),
    "09": ("agent_large/ui/", "tests/test_ui.py"),
    "10": ("agent_large/publish/",),
    "14": ("agent_large/verify/",),
    "15": ("agent_large/memory/", "tests/test_memory.py"),
    "16": ("agent_large/domains/", "tests/test_domains.py"),
    # INIT-13 は統合基盤と統合テストのみ。統合候補の確定権を持つ。
    "13": ("agent_large/integration/",
           "tests/test_integration_contracts.py",
           # ローカル統合CLI・移行・初回導入（レビューR14-R16/第6・7節）
           "agent_large/__main__.py", "agent_large/cli.py",
           "agent_large/local_loop.py", "agent_large/migration.py",
           "agent_large/prodshadow/", "tests/test_local_cli.py",
           "tests/test_prodshadow.py", "pyproject.toml"),
}

# 契約変更権・統合確定権
CONTRACT_OWNER = "00"
INTEGRATION_OWNER = "13"


def check_component_ownership(manifest):
    """manifest の所有権割当を検査し、問題の一覧を返す (空なら合格)。"""
    problems = []
    components = manifest.get("components", [])
    owners = manifest.get("owners", {})
    if len(components) != len(set(components)):
        problems.append("components list has duplicates")
    assigned = [c for comps in owners.values() for c in comps]
    seen, duplicated = set(), set()
    for comp in assigned:
        if comp in seen:
            duplicated.add(comp)
        seen.add(comp)
    for comp in sorted(duplicated):
        problems.append(f"component assigned more than once: {comp}")
    for comp in sorted(set(components) - seen):
        problems.append(f"component not assigned to any owner: {comp}")
    for comp in sorted(seen - set(components)):
        problems.append(f"assigned component not in components list: {comp}")
    if len(components) != 28:
        problems.append(f"expected 28 components, got {len(components)}")
    domains = manifest.get("domains", [])
    if len(domains) != 7 or len(set(domains)) != 7:
        problems.append(f"expected 7 unique domains, got {domains!r}")
    return problems


def _normalize_path(path):
    path = path.replace("\\", "/")
    path = posixpath.normpath(path)
    return "" if path == "." else path.lstrip("./")


def path_owner(path):
    """パスを所有する INIT番号。所有者がいなければ None。

    最も長い接頭辞一致を優先する (ファイル指定 > ディレクトリ指定)。
    """
    normalized = _normalize_path(path)
    best, best_len = None, -1
    for track, prefixes in TRACK_PATHS.items():
        for prefix in prefixes:
            if prefix.endswith("/"):
                matched = normalized.startswith(prefix)
            else:
                matched = normalized == prefix
            if matched and len(prefix) > best_len:
                best, best_len = track, len(prefix)
    return best


def check_changed_paths(track, changed_paths):
    """担当トラックの所有外差分を検出する。

    戻り値は違反の一覧。各要素は dict(path, owner, reason)。
    空なら所有外差分0で合格。
    """
    if track not in TRACK_PATHS:
        return [{"path": None, "owner": None,
                 "reason": f"unknown track: {track!r}"}]
    violations = []
    for path in changed_paths:
        owner = path_owner(path)
        if owner is None:
            violations.append({"path": path, "owner": None,
                               "reason": "path has no registered owner"})
        elif owner != track:
            violations.append({"path": path, "owner": owner,
                               "reason": f"owned by INIT-{owner}, not INIT-{track}"})
    return violations
