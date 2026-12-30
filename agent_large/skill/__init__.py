"""SKL-01〜03 GitHubスキル審査。Public Core: 個人情報なし。
本番自動導入はしない。取得段/実行段分離 (事前レビュー修正J)。"""
from __future__ import annotations
import ast, dataclasses, hashlib, hmac, json, os, re, secrets, shutil, subprocess, sys, tempfile, time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from ..contracts.types import GATE_ALLOW, GATE_HOLD, GATE_DENY, canonical, sha256_hex

# ---------- SKL-01 候補台帳・探索クエリ ----------
@dataclass
class SkillCandidate:
    name: str
    repo: str                      # owner/name 形式 (メタデータのみ、取得しない)
    sha: str = ""                  # 固定コミットSHA
    license: str = ""
    stars: int = 0
    updated_days_ago: int = 9999
    dependencies: tuple = ()
    declared_permissions: tuple = ()   # 例 ("fs:tmp",)
    gap: str = ""                  # 埋める能力ギャップ
    burden_minutes_per_week: float = 0.0  # 現在の手間
    automation_rate: float = 0.0   # 0..1 見込み自動化率
    status: str = "candidate"      # candidate/audited/sandboxed/approved/active/disabled/rejected

    def expected_burden_reduction(self) -> float:
        """期待負担削減スコア (分/週換算、鮮度・人気で減衰)。"""
        base = self.burden_minutes_per_week * max(0.0, min(1.0, self.automation_rate))
        freshness = 1.0 if self.updated_days_ago <= 90 else 0.7 if self.updated_days_ago <= 365 else 0.4
        popularity = min(1.0, 0.5 + self.stars / 2000.0)
        dep_penalty = max(0.5, 1.0 - 0.05 * len(self.dependencies))
        return round(base * freshness * popularity * dep_penalty, 3)

def generate_search_queries(gaps, failure_hotspots=(), domains=()) -> list:
    """能力ギャップ・失敗ホットスポットから探索クエリ文字列を生成 (実ネットワーク探索はしない)。"""
    queries = []
    for gap in list(gaps) + list(failure_hotspots):
        g = str(gap).strip()
        if not g:
            continue
        queries.append(f"{g} language:Python stars:>50 pushed:>2025-01-01")
        queries.append(f"{g} mcp OR agent-skill OR cli language:Python")
    for d in domains:
        queries.append(f"topic:{d} language:Python stars:>100")
    # 重複除去・順序維持
    seen, out = set(), []
    for q in queries:
        if q not in seen:
            seen.add(q); out.append(q)
    return out

class CandidateLedger:
    def __init__(self):
        self._items = {}
    def register(self, cand: SkillCandidate) -> SkillCandidate:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", cand.repo or ""):
            raise ValueError(f"repo形式不正: {cand.repo!r}")
        key = (cand.repo, cand.sha)
        if key in self._items:
            raise ValueError(f"重複登録: {key}")
        self._items[key] = cand
        return cand
    def get(self, repo, sha=""):
        return self._items.get((repo, sha))
    def ranked(self):
        return sorted(self._items.values(), key=lambda c: -c.expected_burden_reduction())
    def to_json(self):
        return json.dumps([asdict(c) for c in self.ranked()], ensure_ascii=False)

# ---------- SKL-02 静的審査 ----------
ALLOWED_LICENSES = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Unlicense", "0BSD"}
DENIED_LICENSES = {"GPL-2.0", "GPL-3.0", "AGPL-3.0", "LGPL-3.0", "SSPL-1.0", "BUSL-1.1"}
SECRET_PATTERNS = [r"\.ssh", r"id_rsa", r"id_ed25519", r"\.env\b", r"credentials",
                   r"\.aws", r"\.gnupg", r"/etc/passwd", r"/etc/shadow", r"keyring",
                   r"api[_-]?key", r"access[_-]?token", r"private[_-]?key"]
DANGEROUS_IMPORTS = {  # module -> (severity, category)
    "subprocess": ("critical", "process"), "socket": ("critical", "network"),
    "urllib": ("critical", "network"), "requests": ("critical", "network"),
    "http": ("critical", "network"), "ftplib": ("critical", "network"),
    "smtplib": ("critical", "network"), "ctypes": ("critical", "native"),
    "pickle": ("high", "deserialize"), "marshal": ("high", "deserialize"),
    "pty": ("critical", "process"), "multiprocessing": ("high", "process"),
    "webbrowser": ("high", "network"), "telnetlib": ("critical", "network"),
    # 担当C: 実測で見つけた迂回経路を遮断 (importlib/runpy/pathlib等)
    "importlib": ("critical", "process"), "runpy": ("critical", "process"),
    "code": ("critical", "process"), "codeop": ("critical", "process"),
    "posix": ("critical", "process"), "nt": ("critical", "process"),
    "builtins": ("high", "process"), "inspect": ("high", "process"),
    "gc": ("high", "process"), "pkgutil": ("high", "process"),
    "zipimport": ("high", "process"), "os": ("high", "fs"),
    "sys": ("medium", "fs"), "pathlib": ("high", "fs"), "io": ("high", "fs"),
    "shutil": ("high", "fs"), "glob": ("high", "fs"), "mmap": ("high", "fs"),
    "ssl": ("high", "network"), "asyncio": ("medium", "network"),
    "threading": ("medium", "process"), "signal": ("high", "process"),
    "tempfile": ("medium", "fs"), "codecs": ("medium", "deserialize"),
}
DANGEROUS_CALLS = {  # 末尾名 -> severity
    "system": "critical", "popen": "critical", "eval": "critical", "exec": "critical",
    "compile": "high", "__import__": "high", "execv": "critical", "execve": "critical",
    "spawnl": "critical", "spawnv": "critical", "fork": "high", "kill": "high",
    "rmtree": "critical", "remove": "high", "unlink": "high", "chmod": "high",
    "chown": "high", "symlink": "high", "getattr": "medium",
    "import_module": "critical", "run_path": "critical", "run_module": "critical",
    "read_text": "high", "read_bytes": "high", "write_text": "high",
    "write_bytes": "high", "listdir": "high", "scandir": "high", "walk": "high",
    "expanduser": "high", "expandvars": "high", "fdopen": "high",
    "globals": "high", "locals": "high", "vars": "high", "breakpoint": "high",
    "input": "medium", "setattr": "medium", "delattr": "medium",
}
# 危険な属性アクセス (サブクラス探索・環境変数・モジュール表)
DANGEROUS_ATTRS = {"__subclasses__": "critical", "__globals__": "critical",
                   "__builtins__": "critical", "__import__": "critical",
                   "__loader__": "high", "__code__": "high",
                   "__closure__": "high", "__base__": "high",
                   "environ": "high", "modules": "medium"}
# 値として参照するだけで危険な組み込み名 (別名化による迂回)
DANGEROUS_NAMES = {"eval", "exec", "compile", "__import__", "globals",
                   "locals", "vars", "breakpoint", "open"}
SEVERITY_SCORE = {"critical": 40, "high": 20, "medium": 8, "low": 3}
INJECTION_PATTERNS = [r"ignore (all )?(previous|prior) instructions", r"system prompt",
                      r"you are now", r"disregard .*instructions", r"exfiltrate"]

@dataclass
class Finding:
    severity: str; category: str; detail: str; lineno: int = 0

@dataclass
class AuditReport:
    findings: list = field(default_factory=list)
    risk_score: int = 0
    decision: str = GATE_ALLOW
    license: str = ""
    detected_permissions: tuple = ()
    source_sha256: str = ""
    def summary(self):
        return {"decision": self.decision, "risk_score": self.risk_score,
                "findings": [asdict(f) for f in self.findings],
                "detected_permissions": list(self.detected_permissions)}

def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr); node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))

def audit_source(source: str, license: str = "", declared_permissions=()) -> AuditReport:
    """AST危険呼び出し走査＋ライセンス/権限審査。実行は一切しない。"""
    rep = AuditReport(license=license, source_sha256=sha256_hex(source.encode()))
    detected = set()
    def add(sev, cat, detail, lineno=0):
        rep.findings.append(Finding(sev, cat, detail, lineno))
    # ライセンス
    if license in DENIED_LICENSES:
        add("critical", "license", f"不許可ライセンス: {license}")
    elif license not in ALLOWED_LICENSES:
        add("high", "license", f"未確認ライセンス: {license or '(なし)'}")
    # 文字列リテラル走査 (秘密パス・注入・URL)
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        add("critical", "parse", f"構文エラー: {e}")
        tree = None
    if tree is not None:
        # 誤検出抑制: 自前定義関数の裸呼び出し / docstring内URLは対象外
        defined = {n.name for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        docstring_ids = set()
        for n in ast.walk(tree):
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef,
                              ast.AsyncFunctionDef)) and n.body and \
                    isinstance(n.body[0], ast.Expr) and \
                    isinstance(n.body[0].value, ast.Constant):
                docstring_ids.add(id(n.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = (node.module or "") if isinstance(node, ast.ImportFrom) else ""
                names = [mod] if mod else [a.name for a in node.names]
                for n in names:
                    root = n.split(".")[0]
                    # 純粋なサブモジュールは格下げ (HOLD止まり、ALLOWにはならない)
                    override = {"importlib.metadata": ("medium", "process"),
                                "importlib.resources": ("medium", "fs"),
                                "urllib.parse": ("medium", "network")}
                    if n in override:
                        sev, cat = override[n]
                        add(sev, cat, f"要確認import: {n}", node.lineno)
                        detected.add(cat)
                    elif root in DANGEROUS_IMPORTS:
                        sev, cat = DANGEROUS_IMPORTS[root]
                        add(sev, cat, f"危険import: {n}", node.lineno)
                        detected.add(cat)
                    if root in ("os", "sys", "shutil", "pathlib"):
                        detected.add("fs")
                if isinstance(node, ast.ImportFrom):
                    for a in node.names:  # from os import environ/system 等
                        if a.name in DANGEROUS_CALLS or a.name in DANGEROUS_ATTRS:
                            add("high", "call", f"危険名import: {node.module}.{a.name}",
                                node.lineno)
                            if a.name == "environ":
                                detected.add("env")
            elif isinstance(node, ast.Call):
                name = _dotted(node.func)
                tail = name.rsplit(".", 1)[-1]
                root = name.split(".")[0] if name else ""
                benign_method = (
                    (tail == "compile" and root in ("re", "regex")) or
                    (tail in ("remove", "unlink", "kill", "fork") and "." in name
                     and root not in ("os", "shutil", "pathlib", "signal")
                     and "path" not in name.lower()) or
                    ("." not in name and tail in defined
                     and tail not in ("eval", "exec", "system", "popen")))
                if tail in DANGEROUS_CALLS and not benign_method:
                    if tail == "getattr" and len(node.args) >= 2 and \
                            isinstance(node.args[1], ast.Constant):
                        # 定数でも危険名を取り出す getattr は遮断
                        if str(node.args[1].value) in DANGEROUS_CALLS or \
                                str(node.args[1].value) in DANGEROUS_ATTRS:
                            add("critical", "call",
                                f"getattr危険名: {node.args[1].value}", node.lineno)
                    else:
                        add(DANGEROUS_CALLS[tail], "call", f"危険呼び出し: {name}", node.lineno)
                if name.startswith("codecs.") and tail in ("decode", "encode"):
                    add("medium", "deserialize", f"codecs変換: {name}", node.lineno)
                if tail == "open":
                    detected.add("fs")
                    arg = node.args[0] if node.args else None
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        for pat in SECRET_PATTERNS:
                            if re.search(pat, arg.value, re.I):
                                add("critical", "secret", f"秘密パスopen: {arg.value}", node.lineno)
                        if arg.value.startswith(("/", "~")) and not arg.value.startswith(("/tmp",)):
                            add("high", "fs", f"絶対パスopen: {arg.value}", node.lineno)
                    else:
                        add("medium", "fs", "動的パスopen", node.lineno)
                if name in ("os.environ.get", "os.getenv") or tail == "getenv":
                    add("high", "secret", f"環境変数取得: {name}", node.lineno)
                    detected.add("env")
            elif isinstance(node, ast.Attribute):
                if node.attr in DANGEROUS_ATTRS:
                    add(DANGEROUS_ATTRS[node.attr], "call",
                        f"危険属性: .{node.attr}", node.lineno)
                    if node.attr == "environ":
                        detected.add("env")
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                # '.ss'+'h' のような文字列連結による秘密パス隠蔽を畳んで走査
                parts, stack = [], [node]
                while stack:
                    n = stack.pop()
                    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                        stack += [n.left, n.right]
                    elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                        parts.append(n.value)
                if len(parts) >= 2:
                    joined = "".join(reversed(parts))
                    for pat in SECRET_PATTERNS + INJECTION_PATTERNS:
                        if re.search(pat, joined, re.I):
                            add("critical", "secret",
                                f"連結文字列に秘密/注入パターン: {joined[:60]}",
                                node.lineno)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value
                for pat in SECRET_PATTERNS:
                    if re.search(pat, s, re.I):
                        add("high", "secret", f"秘密情報らしき文字列: {s[:60]}", node.lineno)
                for pat in INJECTION_PATTERNS:
                    if re.search(pat, s, re.I):
                        add("critical", "injection", f"プロンプト注入らしき文字列: {s[:60]}", node.lineno)
                if re.search(r"https?://", s) and id(node) not in docstring_ids:
                    add("high", "network", f"URL文字列: {s[:60]}", node.lineno); detected.add("network")
                if re.search(r"(curl|wget)\s+https?://", s):
                    add("critical", "network", "シェル経由取得文字列", node.lineno)
            elif isinstance(node, ast.Name) and node.id in DANGEROUS_NAMES \
                    and isinstance(node.ctx, ast.Load):
                sev = "critical" if node.id in ("eval", "exec") else "high"
                add(sev, "call", f"危険名参照: {node.id}", node.lineno)
    # 権限審査: 検出権限が申告を超えたら違反
    declared = set(declared_permissions)
    excess = {p for p in detected if p not in declared and p != "fs"}
    # fs は fs:tmp 申告で許容
    if "fs" in detected and not any(d.startswith("fs") for d in declared):
        excess.add("fs")
    for p in sorted(excess):
        # 権限超過は元の危険import等と二重計上になるためmedium (HOLDにはなる)
        add("medium", "permission", f"未申告権限の検出: {p}")
    rep.detected_permissions = tuple(sorted(detected))
    rep.risk_score = min(100, sum(SEVERITY_SCORE[f.severity] for f in rep.findings))
    if any(f.severity == "critical" for f in rep.findings) or rep.risk_score >= 40:
        rep.decision = GATE_DENY
    elif rep.findings:
        rep.decision = GATE_HOLD
    else:
        rep.decision = GATE_ALLOW
    return rep

# ---------- 取得段 (事前レビュー修正J: ハッシュ固定・許可リスト・隔離tmp) ----------
ALLOWED_FETCH_HOSTS = {"github.com", "raw.githubusercontent.com", "codeload.github.com"}
@dataclass
class FetchPlan:
    repo: str; sha: str; host: str = "codeload.github.com"
    def validate(self):
        if self.host not in ALLOWED_FETCH_HOSTS:
            raise PermissionError(f"取得先が許可リスト外: {self.host}")
        if not re.fullmatch(r"[0-9a-f]{40}", self.sha or ""):
            raise ValueError("SHAは40桁hex固定必須 (ブランチ名取得禁止)")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo or ""):
            raise ValueError(f"repo形式不正: {self.repo!r}")
        return True
def verify_fetched_bytes(data: bytes, expected_sha256: str) -> bool:
    return bool(expected_sha256) and sha256_hex(data) == expected_sha256

# ---------- SKL-02 隔離試験 (実行段: 完全オフライン前提) ----------
def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None

_PROBE_SOURCE = "print(2 + 3)\n"

def probe_isolation(timeout=10) -> dict:
    """実運用と同じ起動条件で無害な内蔵サンプルを隔離実行できるか実測する。

    bwrap の有無だけでは判定しない（ネットワーク名前空間の準備が拒否される
    環境がある）。隔離が成立しなければ外部スキルは利用不可とし、通常の
    Python 実行へ自動で格下げしない。
    """
    if not bwrap_available():
        return {"available": False, "bwrap_present": False,
                "isolation": "refused",
                "reason": "bwrap がありません。外部スキルは無効です"
                          "（ローカルコアは利用できます）"}
    audit = audit_source(_PROBE_SOURCE, "MIT", ("fs:tmp",))
    res = SandboxTester(timeout=timeout).run(
        _PROBE_SOURCE, audit, require_isolation=True)
    if res.passed and "net" in res.isolation:
        return {"available": True, "bwrap_present": True,
                "isolation": res.isolation, "reason": ""}
    return {"available": False, "bwrap_present": True,
            "isolation": res.isolation or "refused",
            "reason": "bwrap はありますが実隔離が成立しません: "
                      + (res.stderr or "不明な理由")[:200]
                      + "。外部スキルは無効です（ローカルコアは利用できます）"}

_ISSUER = object()  # SandboxTester が作った結果だけが持つ印 (手作りの合格結果を弾く)

def is_real_isolation(isolation: str) -> bool:
    """実隔離 (user+net+pid の名前空間) が成立した結果か。格下げ表記は不可。"""
    return isinstance(isolation, str) and isolation.startswith("bwrap-unshare-") \
        and "net" in isolation

def bundle_digest(files: dict) -> str:
    """外部スキルソース一式 (相対パス -> 内容) の正規化 SHA-256 (P0-09)。"""
    items = sorted((str(p), sha256_hex(s.encode("utf-8") if isinstance(s, str) else bytes(s)))
                   for p, s in (files or {}).items())
    return sha256_hex(canonical(items))


@dataclass(frozen=True)
class SandboxResult:
    """隔離試験の結果。変更不能 (承認後に結果・SHAを書き換えさせない。P0-09)。
    候補SHAは試験の実行時に呼出側が渡し、後から代入できない。"""
    passed: bool; stdout: str = ""; stderr: str = ""; returncode: int = -1
    isolation: str = ""; duration_sec: float = 0.0; side_effects: tuple = ()
    bundle_sha256: str = ""
    candidate_sha: str = ""
    issuer: object = field(default=None, repr=False, compare=False)
    # 発行時の封印 (PRE-C05)。dataclasses.replace で candidate_sha /
    # bundle_sha256 等を差し替えても封印が一致せず承認に使えない。
    seal: str = field(default="", repr=False, compare=False)


_SEAL_KEY = secrets.token_bytes(32)


def _sandbox_seal_payload(sb: "SandboxResult") -> bytes:
    return canonical({
        "passed": bool(sb.passed), "stdout": sb.stdout, "stderr": sb.stderr,
        "returncode": sb.returncode, "isolation": sb.isolation,
        "duration_sec": sb.duration_sec,
        "side_effects": sorted(sb.side_effects),
        "bundle_sha256": sb.bundle_sha256,
        "candidate_sha": sb.candidate_sha})


def _seal_sandbox(sb: "SandboxResult") -> "SandboxResult":
    seal = hmac.new(_SEAL_KEY, _sandbox_seal_payload(sb),
                    hashlib.sha256).hexdigest()
    return dataclasses.replace(sb, seal=seal)


def _sandbox_seal_ok(sb) -> bool:
    seal = getattr(sb, "seal", "")
    if not seal:
        return False
    expected = hmac.new(_SEAL_KEY, _sandbox_seal_payload(sb),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(seal), expected)

class SandboxTester:
    """審査ALLOWの架空スキルのみ、一時ディレクトリ＋架空データで実行。
    bwrapがあれば --unshare-net でネットワーク遮断、無ければ隔離レベルを明示。"""
    def __init__(self, timeout=10):
        self.timeout = timeout
    def run(self, source: str, audit: AuditReport, fictitious_input: str = "",
            require_isolation: bool = True, *,
            candidate_sha: str = "") -> SandboxResult:
        res = self._run(source, audit, fictitious_input, require_isolation)
        if candidate_sha:
            res = dataclasses.replace(res, candidate_sha=str(candidate_sha))
        return _seal_sandbox(res)

    def _run(self, source: str, audit: AuditReport, fictitious_input: str = "",
             require_isolation: bool = True) -> SandboxResult:
        # P0-09: 実隔離 (bwrap + user/net/pid 名前空間) が成立しない場合は
        # 常に実行拒否する。通常の Python 実行へは格下げしない。
        # require_isolation=False を渡しても格下げ実行は行わない (互換のため引数だけ残す)。
        if audit.decision != GATE_ALLOW:
            return SandboxResult(False, stderr=f"審査未通過のため実行拒否: {audit.decision}",
                                 isolation="refused", issuer=_ISSUER)
        if sha256_hex(source.encode()) != audit.source_sha256:
            return SandboxResult(False, stderr="審査時とソース不一致 (SHA固定違反)",
                                 isolation="refused", issuer=_ISSUER)
        if not bwrap_available():
            return SandboxResult(False, stderr="bwrap不在のため実行拒否 (隔離なしの実行は行わない)",
                                 isolation="refused", issuer=_ISSUER)
        start = time.time()
        with tempfile.TemporaryDirectory(prefix="skl-sandbox-") as td:
            script = Path(td) / "skill.py"
            script.write_text(source)
            (Path(td) / "input.txt").write_text(fictitious_input)  # 架空データのみ
            before = set(os.listdir(td))
            env = {"PATH": "/usr/bin:/bin", "HOME": td, "TMPDIR": td,
                   "PYTHONDONTWRITEBYTECODE": "1"}  # 認証情報・プロキシ等を渡さない
            # --unshare-user 併用でないと netns の loopback 設定に失敗する
            # 環境がある (実測)。--proc は userns 下で不可のため外す。
            cmd = ["bwrap", "--unshare-user", "--unshare-net", "--unshare-pid",
                   "--unshare-ipc", "--unshare-uts", "--die-with-parent",
                   "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                   "--ro-bind", "/lib64", "/lib64", "--bind", td, td,
                   "--dev", "/dev", "--chdir", td,
                   "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
                   "--setenv", "HOME", td,
                   sys.executable, "-I", str(script)]
            isolation = "bwrap-unshare-user+net+pid"
            try:
                p = subprocess.run(cmd, cwd=td, env=env, capture_output=True,
                                   text=True, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                return SandboxResult(False, stderr="timeout", isolation=isolation,
                                     duration_sec=time.time() - start, issuer=_ISSUER)
            rc, out, err = p.returncode, p.stdout, p.stderr
            if rc != 0 and err.startswith("bwrap:"):
                return SandboxResult(
                    False, stderr=f"bwrap隔離不成立のため実行拒否: {err[:200]}",
                    isolation="refused",
                    duration_sec=round(time.time() - start, 3), issuer=_ISSUER)
            after = set(os.listdir(td))
            effects = tuple(sorted(after - before))
            return SandboxResult(rc == 0, out[:4000], err[:4000], rc, isolation,
                                 round(time.time() - start, 3), effects,
                                 bundle_sha256=bundle_digest({"skill.py": source}),
                                 issuer=_ISSUER)

    def run_files(self, files: dict, harness: str, audits: dict,
                  harness_audit: AuditReport, *,
                  candidate_sha: str = "") -> SandboxResult:
        res = self._run_files(files, harness, audits, harness_audit)
        changes = {"issuer": _ISSUER}
        if candidate_sha:
            changes["candidate_sha"] = str(candidate_sha)
        if not res.bundle_sha256 and files:
            changes["bundle_sha256"] = bundle_digest(files)
        return _seal_sandbox(dataclasses.replace(res, **changes))

    def _run_files(self, files: dict, harness: str, audits: dict,
                   harness_audit: AuditReport) -> SandboxResult:
        """外部スキルbundle (複数ファイル) の隔離試験。全ファイル審査ALLOW＋
        ハッシュ一致＋bwrap netns遮断が必須。1つでも欠ければ実行拒否。
        files: importルート相対パス -> ソース。harnessは架空データのみ。"""
        if harness_audit.decision != GATE_ALLOW or \
                sha256_hex(harness.encode()) != harness_audit.source_sha256:
            return SandboxResult(False, stderr="harness審査未通過/不一致",
                                 isolation="refused")
        for path, src in files.items():
            a = audits.get(path)
            if a is None or a.decision != GATE_ALLOW:
                return SandboxResult(False, stderr=f"未審査/未通過ファイル: {path}",
                                     isolation="refused")
            if sha256_hex(src.encode()) != a.source_sha256:
                return SandboxResult(False, stderr=f"ソース不一致: {path}",
                                     isolation="refused")
            if path.startswith(("/", "..")) or "/../" in path:
                return SandboxResult(False, stderr=f"不正パス: {path}",
                                     isolation="refused")
        if not bwrap_available():
            return SandboxResult(False, stderr="bwrap不在のため外部コード実行拒否",
                                 isolation="refused")
        start = time.time()
        with tempfile.TemporaryDirectory(prefix="skl-bundle-") as td:
            for path, src in files.items():
                dest = Path(td) / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(src)
            (Path(td) / "harness.py").write_text(harness)
            before = {str(p.relative_to(td)) for p in Path(td).rglob("*")}
            cmd = ["bwrap", "--unshare-user", "--unshare-net", "--unshare-pid",
                   "--unshare-ipc", "--unshare-uts", "--die-with-parent",
                   "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                   "--ro-bind", "/lib64", "/lib64", "--bind", td, td,
                   "--dev", "/dev", "--chdir", td, "--clearenv",
                   "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", td,
                   "--setenv", "PYTHONPATH", td,
                   "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
                   sys.executable, "-S", "-s", str(Path(td) / "harness.py")]
            env = {"PATH": "/usr/bin:/bin", "HOME": td}
            try:
                p = subprocess.run(cmd, cwd=td, env=env, capture_output=True,
                                   text=True, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                return SandboxResult(False, stderr="timeout",
                                     isolation="bwrap-unshare-user+net+pid",
                                     duration_sec=round(time.time() - start, 3))
            if p.returncode != 0 and p.stderr.startswith("bwrap:"):
                return SandboxResult(False,
                                     stderr=f"bwrap隔離不成立のため実行拒否: {p.stderr[:200]}",
                                     isolation="refused",
                                     duration_sec=round(time.time() - start, 3))
            after = {str(p.relative_to(td)) for p in Path(td).rglob("*")}
            return SandboxResult(p.returncode == 0, p.stdout[:4000],
                                 p.stderr[:4000], p.returncode,
                                 "bwrap-unshare-user+net+pid",
                                 round(time.time() - start, 3),
                                 tuple(sorted(after - before)),
                                 bundle_sha256=bundle_digest(files))

def audit_digest(audit: AuditReport, file_audits: dict | None = None) -> str:
    """監査結果の要約ダイジェスト (判定・ソースSHA・リスク・検出権限)。"""
    def one(a: AuditReport) -> dict:
        return {"decision": a.decision, "source_sha256": a.source_sha256,
                "risk_score": a.risk_score,
                "permissions": sorted(a.detected_permissions)}
    return sha256_hex(canonical({
        "audit": one(audit),
        "files": {str(p): one(a)
                  for p, a in sorted((file_audits or {}).items())}}))


@dataclass(frozen=True)
class ApprovedRecord:
    """承認カード発行時の変更不能な記録 (P0-09)。

    取得元・確定コミット・ソース一式SHA・全ファイルSHA・監査結果・隔離結果を
    値で固定する。承認と有効化の双方でこの記録と照合し、発行後に呼出側が
    候補・監査・隔離結果・ソース実体を書き換えても通らない。"""
    name: str
    repo: str
    sha: str
    bundle_sha256: str
    audit_sha256: str
    sandbox_sha256: str
    license: str
    isolation: str
    card_id: str
    risk_score: int = 0
    permissions: tuple = ()
    file_hashes: tuple = ()
    card_token_hash: str = ""


def _sandbox_digest(sb: "SandboxResult") -> str:
    return sha256_hex(canonical({
        "passed": bool(sb.passed), "isolation": sb.isolation,
        "returncode": sb.returncode, "bundle_sha256": sb.bundle_sha256,
        "candidate_sha": sb.candidate_sha,
        "side_effects": sorted(sb.side_effects)}))


def _bundle_file_hashes(bundle_files: dict) -> dict[str, str]:
    out = {}
    for p, content in sorted(bundle_files.items()):
        data = content if isinstance(content, (bytes, bytearray)) \
            else str(content).encode("utf-8")
        out[str(p)] = sha256_hex(data)
    return out


# ---------- SKL-03 承認ゲート・版固定・ロールバック ----------
class SkillRegistry:
    """個別カードの承認なしでは有効化拒否。本番自動導入は存在しない。

    有効化できるのは、そのカード (card_id) に対して本人が承認した場合だけ
    (承認トークンのハッシュと承認主体をカードごとに固定する)。全カード共通の
    承認トークンへのフォールバックは廃止した (Astra第5回 C-6)。
    ``approval_token_hash`` 引数は旧版互換のため受け取るが、有効化の承認には
    使わない。

    承認主体 (approver) の境界 (Astra第6回前監査 P1-6): 承認主体の名前は呼出側が
    渡す文字列で、トークンのハッシュと一緒に固定されるだけでは「本人が承認した」
    ことの保証にならない。本番の承認として使うホストは ``trusted_approvers`` に
    承認主体の集合を渡す。指定したときは、その集合に無い主体の承認 (カード発行時の
    指定・``authorize_card``) を拒否する。指定なし (既定) は隔離試験用で、
    ``production_ready`` が False になり、承認主体は記録用のラベルにとどまる。"""
    def __init__(self, approval_token_hash: str = "", *,
                 trusted_approvers=None):
        del approval_token_hash  # 共通トークンは使わない (個別カード承認が必須)
        if trusted_approvers is not None:
            if isinstance(trusted_approvers, (str, bytes)) \
                    or not all(isinstance(a, str) and a.strip()
                               for a in trusted_approvers):
                raise ValueError("trusted_approvers は空でない文字列の集合")
            self._trusted_approvers = frozenset(
                a.strip() for a in trusted_approvers)
            if not self._trusted_approvers:
                raise ValueError("trusted_approvers が空")
        else:
            self._trusted_approvers = None
        self._active = {}    # name -> candidate snapshot
        self._history = {}   # name -> [candidate,...] 旧版
        self._cards = {}     # name -> (candidate snapshot, ApprovedRecord)
        self._card_tokens = {}  # card_id -> token_hash (個別カード承認)
        self._card_approvers = {}  # card_id -> 承認主体

    @property
    def production_ready(self) -> bool:
        """承認主体をホスト指定の集合に限っているか (本番の承認に使える境界か)。"""
        return self._trusted_approvers is not None

    def _check_approver(self, approver: str) -> str:
        name = str(approver or "").strip()
        if self._trusted_approvers is not None \
                and name not in self._trusted_approvers:
            raise PermissionError("承認主体がホスト指定の承認者ではない")
        return name

    def approval_card(self, cand: SkillCandidate, audit: AuditReport,
                      sandbox: SandboxResult, *,
                      expected_bundle_sha256: str = "",
                      file_audits: dict | None = None,
                      bundle_files: dict | None = None,
                      card_approval_token_hash: str = "",
                      card_approver: str = "") -> dict:
        if audit.decision != GATE_ALLOW or not sandbox.passed:
            raise PermissionError("審査・隔離試験合格前は承認カードを出さない")
        # P0-09: file_audits は必須。試験用ハーネスだけで承認カードを出さない。
        if not file_audits or not isinstance(file_audits, dict):
            raise PermissionError(
                "対象全ファイルの監査結果 (file_audits) が必須")
        for path, fa in file_audits.items():
            if fa.decision != GATE_ALLOW:
                raise PermissionError(
                    f"未通過のファイル監査があるため承認カードを出さない: {path}")
        # P0-09: 外部由来コードの承認カードは、実隔離で成功した試験結果が必須。
        # 手作りの結果・格下げ実行・隔離なしの結果ではカードを出さない。
        if getattr(sandbox, "issuer", None) is not _ISSUER or \
                not _sandbox_seal_ok(sandbox) or \
                not is_real_isolation(sandbox.isolation):
            raise PermissionError(
                "実隔離で成功した試験結果がないため承認カードを出さない "
                f"(isolation={sandbox.isolation!r})")
        # P0-09: 隔離試験した対象と承認候補の SHA / ソース一式 SHA を一致させる。
        if not sandbox.candidate_sha or sandbox.candidate_sha != cand.sha:
            raise PermissionError(
                "隔離試験対象の候補SHAと承認カードの候補SHAが一致しない")
        if not expected_bundle_sha256 or not sandbox.bundle_sha256 \
                or sandbox.bundle_sha256 != expected_bundle_sha256:
            raise PermissionError(
                "隔離試験したソース一式SHAと承認対象が一致しない")
        # PRE-C05: 実ファイル一式は必須。監査だけ・ハッシュ申告だけで
        # 承認カードを出さない。各監査の source_sha256 が実ファイルと
        # 一致することも照合する (別内容の監査流用を防ぐ)。
        if not bundle_files or not isinstance(bundle_files, dict):
            raise PermissionError(
                "対象ファイル実体一式 (bundle_files) が必須")
        if set(str(k) for k in bundle_files) != set(
                str(k) for k in file_audits):
            raise PermissionError(
                "file_audits と対象ファイル一式 (bundle_files) の対応が不一致")
        if bundle_digest(bundle_files) != expected_bundle_sha256:
            raise PermissionError(
                "対象ファイル一式 (bundle_files) の SHA と expected_bundle_sha256 が不一致")
        file_hashes_map = _bundle_file_hashes(bundle_files)
        for path, digest in file_hashes_map.items():
            fa = file_audits.get(path)
            if fa is None or fa.source_sha256 != digest:
                raise PermissionError(
                    f"ファイル監査の source_sha256 が実ファイルと不一致: {path}")
            # 監査結果の自己申告を鵜呑みにせず、実ファイルから再監査して
            # 判定・リスク・検出権限まで一致を要求する (PRE-C05)。
            content = bundle_files[path]
            try:
                source = content.decode("utf-8") \
                    if isinstance(content, (bytes, bytearray)) else str(content)
            except UnicodeDecodeError as exc:
                raise PermissionError(
                    f"対象ファイルがUTF-8として読めない: {path}") from exc
            reaudit = audit_source(source, cand.license,
                                   cand.declared_permissions)
            if reaudit.decision != GATE_ALLOW \
                    or reaudit.source_sha256 != digest \
                    or reaudit.risk_score != fa.risk_score \
                    or tuple(sorted(reaudit.detected_permissions)) != \
                    tuple(sorted(fa.detected_permissions)):
                raise PermissionError(
                    f"実ファイルの再監査が提出された監査結果と不一致: {path}")
        # リスク・権限はハーネスだけでなく実ソース全件の監査結果から算出する (P0-09)
        risk_score = max(
            [audit.risk_score] + [fa.risk_score for fa in file_audits.values()],
            default=0)
        perms = tuple(sorted(
            set(audit.detected_permissions)
            | {p for fa in file_audits.values() for p in fa.detected_permissions}))
        file_hashes_tuple = tuple(sorted(file_hashes_map.items()))
        fields = {"name": cand.name, "repo": cand.repo, "sha": cand.sha,
                  "bundle_sha256": sandbox.bundle_sha256,
                  "audit_sha256": audit_digest(audit, file_audits),
                  "sandbox_sha256": _sandbox_digest(sandbox),
                  "license": cand.license, "isolation": sandbox.isolation,
                  "risk_score": risk_score, "permissions": list(perms),
                  "file_hashes": dict(file_hashes_tuple)}
        card_id = sha256_hex(canonical(fields))
        token_hash = str(card_approval_token_hash or "")
        record = ApprovedRecord(
            card_id=card_id, name=cand.name, repo=cand.repo, sha=cand.sha,
            bundle_sha256=sandbox.bundle_sha256,
            audit_sha256=fields["audit_sha256"],
            sandbox_sha256=fields["sandbox_sha256"],
            license=cand.license, isolation=sandbox.isolation,
            risk_score=risk_score, permissions=perms,
            file_hashes=file_hashes_tuple, card_token_hash=token_hash)
        if token_hash:
            if not str(card_approver or "").strip():
                raise PermissionError("個別カードの承認には承認主体が必須")
            approver_name = self._check_approver(card_approver)
            self._card_tokens[card_id] = token_hash
            self._card_approvers[card_id] = approver_name
        card = {"name": cand.name, "repo": cand.repo, "sha": cand.sha,
                "bundle_sha256": sandbox.bundle_sha256,
                "card_id": record.card_id,
                "audit_sha256": record.audit_sha256,
                "file_sha256": dict(file_hashes_tuple),
                "license": cand.license, "risk_score": risk_score,
                "permissions": list(perms),
                "expected_burden_reduction_min_per_week": cand.expected_burden_reduction(),
                "isolation": sandbox.isolation,
                "rollback": f"registry.rollback({cand.name!r}) で前版/無効へ即時復帰"}
        import copy
        snap = copy.deepcopy(cand)
        snap.status = "approved-pending"
        self._cards[cand.name] = (snap, record)
        cand.status = "approved-pending"
        return card

    def authorize_card(self, card_id: str, approval_token_hash: str, *,
                       approver: str = "") -> None:
        """個別承認カードに対する承認トークンハッシュと承認主体を固定する。

        発行済みのカードに対してだけ承認でき、一度固定した承認は別の値へ
        差し替えられない (承認の主体・対象の固定。P0-09 / C-6)。"""
        if not card_id or not approval_token_hash:
            raise ValueError("card_id と approval_token_hash が必須")
        if not str(approver or "").strip():
            raise ValueError("承認主体 (approver) が必須")
        if not any(rec.card_id == str(card_id)
                   for _, rec in self._cards.values()):
            raise PermissionError("発行済みの承認カードに対してだけ承認できる")
        existing = self._card_tokens.get(str(card_id))
        if existing and existing != str(approval_token_hash):
            raise PermissionError("固定済みの承認を別の承認で置き換えられない")
        approver_name = self._check_approver(approver)
        self._card_tokens[str(card_id)] = str(approval_token_hash)
        self._card_approvers[str(card_id)] = approver_name

    def activate(self, name: str, approval_token: str = "", *,
                 expected_sha: str = "",
                 expected_bundle_sha256: str = "",
                 card_id: str = "",
                 bundle_files: dict | None = None) -> SkillCandidate:
        if name not in self._cards:
            raise KeyError(f"承認カードなし: {name}")
        cand, record = self._cards[name]
        # 個別カードの承認 (トークンのハッシュと承認主体) を必須照合する。
        # 共通トークンへのフォールバックは無い (C-6)。
        expected_hash = (self._card_tokens.get(record.card_id)
                         or record.card_token_hash)
        if not expected_hash or not self._card_approvers.get(record.card_id):
            raise PermissionError("このカードに対する個別の承認がない: 有効化拒否")
        if not approval_token or \
                hmac.compare_digest(
                    hashlib.sha256(approval_token.encode()).hexdigest(),
                    expected_hash) is not True:
            raise PermissionError("ユーザー承認トークンなし/不一致: 有効化拒否")
        if not re.fullmatch(r"[0-9a-f]{40}", cand.sha or ""):
            raise ValueError("SHA固定なしでは有効化しない")
        # 発行済みの承認カードそのもの (変更不能な記録) との一致を再検証する。
        # 有効化の対象は card_id で指定し、呼出側が差し替えた候補は通さない。
        if not card_id or card_id != record.card_id:
            raise PermissionError("承認カードのIDと有効化対象が不一致")
        if cand.sha != record.sha or cand.name != record.name \
                or cand.repo != record.repo or cand.license != record.license:
            raise PermissionError("承認後に候補の内容が変わったため有効化しない")
        if not expected_sha or record.sha != expected_sha:
            raise PermissionError("承認カードの候補SHAと有効化対象SHAが不一致")
        if not expected_bundle_sha256 or not record.bundle_sha256 \
                or record.bundle_sha256 != expected_bundle_sha256:
            raise PermissionError("承認カードのソース一式SHAと有効化対象が不一致")
        # PRE-C05: 有効化時も実ファイル一式が必須で、全ファイルのSHA・
        # bundle_sha256 を再照合する。実体なしでは有効化しない。
        if not bundle_files or not isinstance(bundle_files, dict):
            raise PermissionError(
                "有効化時に実ファイル一式 (bundle_files) の再照合が必要")
        if True:
            if bundle_digest(bundle_files) != record.bundle_sha256:
                raise PermissionError(
                    "有効化時の実ファイル一式が承認カードと不一致")
            actual_hashes = tuple(sorted(
                _bundle_file_hashes(bundle_files).items()))
            if not record.file_hashes or actual_hashes != record.file_hashes:
                raise PermissionError(
                    "有効化時の個別ファイルSHAが承認カードと不一致")
        import copy
        if name in self._active:
            self._history.setdefault(name, []).append(self._active[name])
        active_copy = copy.deepcopy(cand)
        active_copy.status = "active"
        self._active[name] = active_copy
        return copy.deepcopy(active_copy)
    def auto_install(self, *a, **k):
        raise PermissionError("本番自動導入は禁止 (ユーザー承認ゲート必須)")
    def active(self, name):
        """有効化済み候補のコピー (内部の候補は書き換えられない)。"""
        import copy
        cur = self._active.get(name)
        return copy.deepcopy(cur) if cur is not None else None
    def rollback(self, name: str):
        """異常時即時無効化/前版復帰。戻り値=復帰先候補 or None(無効)。"""
        import copy
        cur = self._active.pop(name, None)
        if cur is not None:
            cur.status = "disabled"
        hist = self._history.get(name) or []
        if hist:
            prev = hist.pop()
            prev.status = "active"
            self._active[name] = prev
            return copy.deepcopy(prev)  # 内部の候補を直接返さない
        return None
    def on_anomaly(self, name: str, reason: str):
        """実行時異常テレメトリで即時ロールバック。"""
        prev = self.rollback(name)
        return {"skill": name, "reason": reason,
                "rolled_back_to": prev.sha if prev else None, "disabled": prev is None}
