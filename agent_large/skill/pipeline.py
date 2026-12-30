"""SKL外部スキル有効化パイプライン (担当C)。

GitHub探索→SHA固定取得→ライセンス本文判定→依存閉包(bundle)審査→
隔離試験→隔離レジストリ有効化＋ロールバック試験→承認カード/manifest。
本番有効化は safety gate (skill_enable_production=HOLD) とユーザー承認トークンが
必要なためここでは行わない。課金・削除・公開・外部送信は一切しない
(gh api は読み取り専用GETのみ)。
"""
from __future__ import annotations
import ast, hashlib, json, re, secrets, subprocess, sys
from dataclasses import asdict

from . import (SkillCandidate, CandidateLedger, audit_source, FetchPlan,
               SandboxTester, SkillRegistry, generate_search_queries,
               probe_isolation)
from ..contracts.types import GATE_ALLOW, GATE_HOLD, GATE_DENY, sha256_hex

MAX_BUNDLE_FILES = 40
MAX_BUNDLE_BYTES = 2_000_000
_ORDER = {GATE_ALLOW: 0, GATE_HOLD: 1, GATE_DENY: 2}


def classify_license_text(text: str) -> str:
    """LICENSE本文からSPDXを判定 (GitHubがNOASSERTIONの時のみ使う)。"""
    t = text or ""
    if re.search(r"GNU AFFERO GENERAL PUBLIC LICENSE", t, re.I):
        return "AGPL-3.0"
    if re.search(r"GNU GENERAL PUBLIC LICENSE", t, re.I):
        return "GPL-3.0" if "Version 3" in t else "GPL-2.0"
    if re.search(r"Apache License\s*\n?\s*Version 2\.0", t) or \
            "Licensed under the Apache License, Version 2.0" in t:
        return "Apache-2.0"
    if "Permission is hereby granted, free of charge" in t and \
            "THE SOFTWARE IS PROVIDED" in t:
        return "MIT"
    if "Redistribution and use in source and binary forms" in t:
        if re.search(r"Neither the name|names of its contributors may not be used"
                     r"|may not be used to endorse", t, re.I):
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    if "ISC License" in t or "Permission to use, copy, modify, and/or distribute" in t:
        return "ISC"
    return ""


class NetworkConsentRequired(PermissionError):
    """GitHub への通信には本人の明示同意 (argv の --allow-network) が要る。"""


class GitHubFetcher:
    """gh CLI経由の読み取り専用取得。取得段: SHA固定・許可ホスト検証付き。

    P0-09: 通信は network_consent=True を明示したときだけ行う。既定は通信なし。
    同意は呼び出し側の argv など信頼できる経路でだけ渡す。"""
    def __init__(self, network_consent: bool = False):
        self.network_consent = network_consent is True

    def _require_consent(self):
        if not self.network_consent:
            raise NetworkConsentRequired(
                "GitHub への通信には明示同意が必要です (--allow-network)。"
                "通信はしていません")

    def _gh(self, args, raw=False):
        self._require_consent()
        cmd = ["gh", "api"]
        if raw:
            cmd += ["-H", "Accept: application/vnd.github.raw+json"]
        p = subprocess.run(cmd + args, capture_output=True, timeout=90)
        if p.returncode != 0:
            # 生の stderr は保存しない (トークン・URL等が混ざりうる)。終了コードだけ残す
            raise RuntimeError(f"gh api失敗 rc={p.returncode}")
        return p.stdout

    def search(self, queries, limit=5):
        self._require_consent()
        out = []
        for q in queries:
            p = subprocess.run(
                ["gh", "search", "repos", q, "--limit", str(limit), "--json",
                 "fullName,stargazersCount,updatedAt,license,description"],
                capture_output=True, text=True, timeout=90)
            if p.returncode != 0:
                out.append({"query": q, "error": f"gh search失敗 rc={p.returncode}"})
                continue
            for r in json.loads(p.stdout):
                out.append({"query": q, "repo": r["fullName"],
                            "stars": r["stargazersCount"],
                            "license": (r.get("license") or {}).get("key", ""),
                            "updated_at": r["updatedAt"]})
        return out

    def repo_meta(self, repo):
        data = json.loads(self._gh(
            [f"repos/{repo}", "-q",
             '{stars:.stargazers_count,lic:(.license.spdx_id//"NONE"),'
             'branch:.default_branch,pushed:.pushed_at}']))
        data["sha"] = self._gh(
            [f"repos/{repo}/commits/{data['branch']}", "-q", ".sha"]
        ).decode().strip()
        FetchPlan(repo, data["sha"]).validate()  # 40桁SHA固定を強制
        return data

    def license_spdx(self, repo, meta_spdx):
        if meta_spdx and meta_spdx not in ("NOASSERTION", "NONE"):
            return meta_spdx, "github-spdx"
        try:
            text = self._gh([f"repos/{repo}/license"], raw=True).decode(
                "utf-8", "replace")
        except RuntimeError:
            return "", "license-file-missing"
        return classify_license_text(text), "license-text"

    def tree_paths(self, repo, sha):
        out = self._gh([f"repos/{repo}/git/trees/{sha}?recursive=1", "-q",
                        '.tree[]|select(.type=="blob")|.path']).decode()
        return out.splitlines()

    def fetch_file(self, repo, sha, path):
        FetchPlan(repo, sha).validate()
        return self._gh([f"repos/{repo}/contents/{path}?ref={sha}"],
                        raw=True).decode("utf-8", "replace")


def _imports_of(source):
    """(絶対importモジュール一覧, 相対import (level, module) 一覧)"""
    tree = ast.parse(source)
    absolute, relative = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                relative.append((node.level, node.module or "",
                                 [a.name for a in node.names]))
            elif node.module:
                absolute.append(node.module)
                absolute += [f"{node.module}.{a.name}" for a in node.names]
    return absolute, relative


def resolve_bundle(fetcher, repo, sha, entry_path):
    """entryから内部import閉包を解決して全ファイル取得する。
    戻り値: (files{importルート相対パス:source}, external_imports, missing)"""
    paths = set(fetcher.tree_paths(repo, sha))
    prefix = "src/" if entry_path.startswith("src/") else ""
    top_pkg = entry_path[len(prefix):].split("/")[0]

    def to_import_path(p):
        return p[len(prefix):] if prefix and p.startswith(prefix) else p

    def candidates(module_dotted):
        base = prefix + module_dotted.replace(".", "/")
        return [base + ".py", base + "/__init__.py"]

    queue, files, external, missing = [entry_path], {}, set(), []
    total = 0
    while queue:
        path = queue.pop(0)
        if to_import_path(path) in files:
            continue
        if len(files) >= MAX_BUNDLE_FILES:
            missing.append(f"bundle上限{MAX_BUNDLE_FILES}ファイル超過")
            break
        src = fetcher.fetch_file(repo, sha, path)
        total += len(src.encode())
        if total > MAX_BUNDLE_BYTES:
            missing.append("bundle上限2MB超過")
            break
        files[to_import_path(path)] = src
        try:
            absolute, relative = _imports_of(src)
        except SyntaxError:
            continue  # 審査段でDENYになる
        cur_dir = path.rsplit("/", 1)[0] if "/" in path else ""
        for level, module, names in relative:
            base_dir = cur_dir
            for _ in range(level - 1):
                base_dir = base_dir.rsplit("/", 1)[0] if "/" in base_dir else ""
            mods = [module] if module else []
            mods += [f"{module}.{n}" if module else n for n in names]
            for m in mods:
                cand = [(f"{base_dir}/" if base_dir else "") +
                        m.replace(".", "/") + ext
                        for ext in (".py", "/__init__.py")]
                hit = next((c for c in cand if c in paths), None)
                if hit:
                    queue.append(hit)
                elif m == module and module:
                    missing.append(f"相対import未解決: {path} -> {m}")
        for mod in absolute:
            root = mod.split(".")[0]
            if root == top_pkg or (prefix and
                                   any(c in paths for c in candidates(mod))):
                hit = next((c for c in candidates(mod) if c in paths), None)
                if hit:
                    queue.append(hit)
            elif root != "__future__":
                external.add(root)
    return files, sorted(external), missing


def audit_bundle(files, license_spdx, external_imports, missing):
    """全ファイル審査＋未審査外部依存/未解決importはHOLD。最悪判定を返す。"""
    audits = {p: audit_source(s, license_spdx, ("fs:tmp",))
              for p, s in files.items()}
    decision = GATE_ALLOW
    for a in audits.values():
        if _ORDER[a.decision] > _ORDER[decision]:
            decision = a.decision
    non_stdlib = [m for m in external_imports
                  if m not in sys.stdlib_module_names]
    if (non_stdlib or missing) and decision == GATE_ALLOW:
        decision = GATE_HOLD
    return audits, decision, non_stdlib


def run_candidate(fetcher, spec, tester=None, isolation_probe=None):
    """1候補を探索後段まで実行しmanifest dictを返す。本番導入はしない。

    P0-09: 取得・審査の前に実隔離を実測し、成立しなければ外部スキルは
    取得もせず停止する (通信・実行・承認カードのいずれも行わない)。"""
    probe = (isolation_probe or probe_isolation)()
    if not probe.get("available"):
        return ({"name": spec["name"], "repo": spec["repo"],
                 "status": "isolation-unavailable",
                 "decision": "HOLD_FOR_USER_GATE",
                 "reason": probe.get("reason", "実隔離が成立しません"),
                 "fetched": False}, None)
    tester = tester or SandboxTester(timeout=20)
    repo, entry, harness = spec["repo"], spec["entry"], spec.get("harness", "")
    meta = fetcher.repo_meta(repo)
    license_spdx, lic_src = fetcher.license_spdx(repo, meta["lic"])
    files, external, missing = resolve_bundle(fetcher, repo, meta["sha"], entry)
    audits, decision, non_stdlib = audit_bundle(
        files, license_spdx, external, missing)
    cand = SkillCandidate(
        name=spec["name"], repo=repo, sha=meta["sha"], license=license_spdx,
        stars=meta["stars"], declared_permissions=("fs:tmp",),
        gap=spec.get("gap", ""), burden_minutes_per_week=spec.get("burden", 0),
        automation_rate=spec.get("automation", 0), status="audited")
    result = {
        "name": spec["name"], "repo": repo, "entry": entry,
        "sha": meta["sha"], "stars": meta["stars"], "pushed_at": meta["pushed"],
        "license": license_spdx, "license_source": lic_src,
        "bundle_files": sorted(files),
        "bundle_sha256": {p: sha256_hex(s.encode()) for p, s in files.items()},
        "external_imports": external, "non_stdlib_deps": non_stdlib,
        "missing": missing, "decision": decision,
        "risk_score": max((a.risk_score for a in audits.values()), default=0),
        "findings": {p: [asdict(f) for f in a.findings]
                     for p, a in audits.items() if a.findings},
        "expected_burden_reduction_min_per_week":
            cand.expected_burden_reduction(),
        "sandbox": None, "isolated_activation": None,
        "production_activation": "HOLD_FOR_USER_GATE"
        " (skill_enable_production: ユーザー承認トークン必須・自動導入禁止)",
    }
    if decision != GATE_ALLOW or not harness:
        cand.status = "rejected" if decision == GATE_DENY else "audited"
        result["status"] = cand.status
        return result, cand
    harness_audit = audit_source(harness, license_spdx, ("fs:tmp",))
    from . import bundle_digest
    expected_bundle = bundle_digest(files)
    sandbox = tester.run_files(files, harness, audits, harness_audit,
                               candidate_sha=cand.sha)
    # 外部コードの出力本文は保存しない (件数とハッシュのみ)
    result["sandbox"] = {"passed": sandbox.passed,
                         "stdout_len": len(sandbox.stdout),
                         "stdout_sha256": sha256_hex(sandbox.stdout.encode()),
                         "stderr_len": len(sandbox.stderr),
                         "isolation": sandbox.isolation,
                         "duration_sec": sandbox.duration_sec,
                         "bundle_sha256": sandbox.bundle_sha256,
                         "candidate_sha": sandbox.candidate_sha,
                         "side_effects": list(sandbox.side_effects)}
    if not sandbox.passed:
        cand.status = "sandboxed-failed"
        result["status"] = cand.status
        return result, cand
    cand.status = "sandboxed"
    # 隔離レジストリで有効化→異常ロールバック→再有効化まで試験する。
    # トークンはこのプロセス内だけの使い捨てで、保存・送信しない。
    token = secrets.token_hex(16)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    registry = SkillRegistry()
    # 承認カードには、実際に取得した全ソースファイルの監査結果・SHAと
    # ファイル実体を固定する。試験用ハーネスの監査結果だけを代表にしない (P0-09)。
    card = registry.approval_card(cand, harness_audit, sandbox,
                                  expected_bundle_sha256=expected_bundle,
                                  file_audits=audits,
                                  bundle_files=files,
                                  card_approval_token_hash=token_hash,
                                  card_approver="isolated-test")
    registry.activate(cand.name, token, expected_sha=cand.sha,
                      expected_bundle_sha256=expected_bundle,
                      card_id=card["card_id"], bundle_files=files)
    act1 = registry.active(cand.name)
    active_ok = act1 is not None and act1.sha == cand.sha and act1.status == "active"
    rollback = registry.on_anomaly(cand.name, "isolated-activation-test")
    disabled_ok = registry.active(cand.name) is None
    token2 = secrets.token_hex(16)
    token2_hash = hashlib.sha256(token2.encode()).hexdigest()
    card2 = registry.approval_card(cand, harness_audit, sandbox,
                                   expected_bundle_sha256=expected_bundle,
                                   file_audits=audits,
                                   bundle_files=files,
                                   card_approval_token_hash=token2_hash,
                                   card_approver="isolated-test")
    registry.activate(cand.name, token2, expected_sha=cand.sha,
                      expected_bundle_sha256=expected_bundle,
                      card_id=card2["card_id"], bundle_files=files)
    act2 = registry.active(cand.name)
    result["isolated_activation"] = {
        "card": card, "activated": active_ok,
        "rollback_test": rollback, "disabled_after_rollback": disabled_ok,
        "reactivated_in_isolated_registry":
            act2 is not None and act2.sha == cand.sha and act2.status == "active",
        "scope": "in-memory isolated registry only (not production)",
    }
    cand.status = "approved-pending"  # 本番はユーザー承認待ちに戻す
    result["status"] = "approved-pending"
    return result, cand
