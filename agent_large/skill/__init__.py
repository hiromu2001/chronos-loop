"""SKL-01〜03 GitHubスキル審査。Public Core: 個人情報なし。
本番自動導入はしない。取得段/実行段分離 (事前レビュー修正J)。"""
from __future__ import annotations
import ast, hashlib, json, os, re, shutil, subprocess, sys, tempfile, time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from ..contracts.types import GATE_ALLOW, GATE_HOLD, GATE_DENY, sha256_hex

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

@dataclass
class SandboxResult:
    passed: bool; stdout: str = ""; stderr: str = ""; returncode: int = -1
    isolation: str = ""; duration_sec: float = 0.0; side_effects: tuple = ()

class SandboxTester:
    """審査ALLOWの架空スキルのみ、一時ディレクトリ＋架空データで実行。
    bwrapがあれば --unshare-net でネットワーク遮断、無ければ隔離レベルを明示。"""
    def __init__(self, timeout=10):
        self.timeout = timeout
    def run(self, source: str, audit: AuditReport, fictitious_input: str = "",
            require_isolation: bool = False) -> SandboxResult:
        # require_isolation=True (外部コード用): bwrap+netns遮断が成立しない
        # 場合は格下げ実行せず拒否する。格下げは審査済み自作コード専用。
        if audit.decision != GATE_ALLOW:
            return SandboxResult(False, stderr=f"審査未通過のため実行拒否: {audit.decision}",
                                 isolation="refused")
        if sha256_hex(source.encode()) != audit.source_sha256:
            return SandboxResult(False, stderr="審査時とソース不一致 (SHA固定違反)", isolation="refused")
        start = time.time()
        with tempfile.TemporaryDirectory(prefix="skl-sandbox-") as td:
            script = Path(td) / "skill.py"
            script.write_text(source)
            (Path(td) / "input.txt").write_text(fictitious_input)  # 架空データのみ
            before = set(os.listdir(td))
            env = {"PATH": "/usr/bin:/bin", "HOME": td, "TMPDIR": td,
                   "PYTHONDONTWRITEBYTECODE": "1"}  # 認証情報・プロキシ等を渡さない
            if bwrap_available():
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
            elif require_isolation:
                return SandboxResult(False, stderr="bwrap不在のため外部コード実行拒否",
                                     isolation="refused")
            else:
                cmd = [sys.executable, "-I", str(script)]
                isolation = "tmpdir-only(no-bwrap)"
            try:
                p = subprocess.run(cmd, cwd=td, env=env, capture_output=True,
                                   text=True, timeout=self.timeout)
                rc, out, err = p.returncode, p.stdout, p.stderr
                if rc != 0 and err.startswith("bwrap:"):
                    if require_isolation:
                        return SandboxResult(
                            False, stderr=f"bwrap隔離不成立のため実行拒否: {err[:200]}",
                            isolation="refused",
                            duration_sec=round(time.time() - start, 3))
                    # bwrap自体がこの環境で使えない場合のみ格下げ (自作コード専用)
                    isolation = "bwrap-no-netns(netns-unavailable)"
                    cmd2 = [c for c in cmd if c not in
                            ("--unshare-net", "--unshare-pid", "--unshare-user",
                             "--unshare-ipc", "--unshare-uts")]
                    p = subprocess.run(cmd2, cwd=td, env=env, capture_output=True,
                                       text=True, timeout=self.timeout)
                    rc, out, err = p.returncode, p.stdout, p.stderr
                    if rc != 0 and err.startswith("bwrap:"):
                        isolation = "tmpdir-only(bwrap-unavailable)"
                        p = subprocess.run([sys.executable, "-I", str(script)], cwd=td,
                                           env=env, capture_output=True, text=True,
                                           timeout=self.timeout)
                        rc, out, err = p.returncode, p.stdout, p.stderr
            except subprocess.TimeoutExpired:
                return SandboxResult(False, stderr="timeout", isolation=isolation,
                                     duration_sec=time.time() - start)
            after = set(os.listdir(td))
            effects = tuple(sorted(after - before))
            return SandboxResult(rc == 0, out[:4000], err[:4000], rc, isolation,
                                 round(time.time() - start, 3), effects)

    def run_files(self, files: dict, harness: str, audits: dict,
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
                                 tuple(sorted(after - before)))

# ---------- SKL-03 承認ゲート・版固定・ロールバック ----------
class SkillRegistry:
    """ユーザー承認トークンなしでは有効化拒否。本番自動導入は存在しない。"""
    def __init__(self, approval_token_hash: str = ""):
        self._token_hash = approval_token_hash  # ユーザーが設定する承認トークンのsha256
        self._active = {}    # name -> candidate
        self._history = {}   # name -> [candidate,...] 旧版
        self._cards = {}
    def approval_card(self, cand: SkillCandidate, audit: AuditReport, sandbox: SandboxResult) -> dict:
        if audit.decision != GATE_ALLOW or not sandbox.passed:
            raise PermissionError("審査・隔離試験合格前は承認カードを出さない")
        card = {"name": cand.name, "repo": cand.repo, "sha": cand.sha,
                "license": cand.license, "risk_score": audit.risk_score,
                "permissions": list(audit.detected_permissions),
                "expected_burden_reduction_min_per_week": cand.expected_burden_reduction(),
                "isolation": sandbox.isolation,
                "rollback": f"registry.rollback({cand.name!r}) で前版/無効へ即時復帰"}
        self._cards[cand.name] = (cand, audit, sandbox)
        cand.status = "approved-pending"
        return card
    def activate(self, name: str, approval_token: str = "") -> SkillCandidate:
        if not self._token_hash or not approval_token or \
                hashlib.sha256(approval_token.encode()).hexdigest() != self._token_hash:
            raise PermissionError("ユーザー承認トークンなし/不一致: 有効化拒否")
        if name not in self._cards:
            raise KeyError(f"承認カードなし: {name}")
        cand, audit, sandbox = self._cards[name]
        if not re.fullmatch(r"[0-9a-f]{40}", cand.sha or ""):
            raise ValueError("SHA固定なしでは有効化しない")
        if name in self._active:
            self._history.setdefault(name, []).append(self._active[name])
        cand.status = "active"
        self._active[name] = cand
        return cand
    def auto_install(self, *a, **k):
        raise PermissionError("本番自動導入は禁止 (ユーザー承認ゲート必須)")
    def active(self, name):
        return self._active.get(name)
    def rollback(self, name: str):
        """異常時即時無効化/前版復帰。戻り値=復帰先候補 or None(無効)。"""
        cur = self._active.pop(name, None)
        if cur is not None:
            cur.status = "disabled"
        hist = self._history.get(name) or []
        if hist:
            prev = hist.pop()
            prev.status = "active"
            self._active[name] = prev
            return prev
        return None
    def on_anomaly(self, name: str, reason: str):
        """実行時異常テレメトリで即時ロールバック。"""
        prev = self.rollback(name)
        return {"skill": name, "reason": reason,
                "rolled_back_to": prev.sha if prev else None, "disabled": prev is None}
