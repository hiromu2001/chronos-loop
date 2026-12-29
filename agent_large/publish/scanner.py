"""PUB-01 Public Core 走査。

秘密情報・認証情報・機微な行データのマーカー・固有名詞・個人パスを検出し、
漏洩0件かどうかを判定する。固有名詞リストはここに書かず、Private Overlay
側の設定として注入する（事前レビュー修正E）。検出結果には秘密の値
そのものを含めない（カテゴリ・相対パス・行番号だけを残す）。

注: 検出パターンやマーカー文字列は断片から組み立てる。走査器自身の
ソースに検出対象の字面をそのまま置くと自己走査で誤検出するため。
"""
from __future__ import annotations

import fnmatch
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

def _join(*parts: str) -> str:
    return "".join(parts)


# --- カテゴリ ---
CAT_SECRET = "SECRET"
CAT_CREDENTIAL = "CREDENTIAL"
CAT_SENSITIVE_ROW = "SENSITIVE_ROW"      # 機微な行データのマーカー
CAT_RESTRICTED = _join("RESTRICTED", "_DATA")  # 制限付き配布データのマーカー
CAT_PROPER_NOUN = "PROPER_NOUN"
CAT_PERSONAL_PATH = "PERSONAL_PATH"
CAT_EMAIL = "EMAIL"
CAT_PHONE = "PHONE"
CAT_FORBIDDEN_FILE = "FORBIDDEN_FILE"
CAT_DATA_FILE = "DATA_FILE"
CAT_SYMLINK = "SYMLINK"
CAT_HIGH_ENTROPY = "HIGH_ENTROPY"

# 走査対象から外すディレクトリ（履歴・キャッシュ。抽出でも除外される）
SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv",
                       ".mypy_cache", ".pytest_cache", ".tox"})
SKIP_SUFFIXES = (".pyc", ".pyo")

# 公開ツリーに置いてはいけないファイル名
FORBIDDEN_NAME_PATTERNS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore",
    "id_rsa*", "id_ed25519*", ".netrc", ".npmrc",
    "credentials.json", "credentials.yaml", "credentials.yml",
    "credentials.toml", "credentials.ini", "credentials.txt",
    "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
)
FORBIDDEN_DIR_NAMES = frozenset({".ssh", ".aws", ".gnupg"})

# 行データそのものが入り得る拡張子（許可リストに無い限り検出）
DATA_SUFFIXES = frozenset({
    ".csv", ".tsv", ".parquet", ".feather", ".pkl", ".pickle", ".joblib",
    ".db", ".sqlite", ".sqlite3", ".xlsx", ".xls", ".npy", ".npz",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dump",
})

_PLACEHOLDER_WORDS = frozenset({
    "example", "dummy", "placeholder", "changeme", "your-key", "your_key",
    "xxxx", "todo", "none", "null", "test", "sample", "redacted",
})


# 機微行マーカー（断片組み立て。理由はモジュール docstring）
_SENSITIVE_MARKERS = (
    _join("subject", "_id"), _join("subject", " row"),
    _join("medical", "_record"), _join("diagnosis", "_code"),
    _join("機微", "レコード行"), _join("機微", "データ"),
)
_RESTRICTED_MARKERS = (
    _join("Restricted", " Data"), _join("restricted", "_data"),
    _join("individual", " prediction"), _join("個別", "予測"),
    _join("submission", "_rows"),
)

# 秘密情報パターン: (名前, 正規表現)
_SECRET_PATTERNS = (
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(_join(r"\bgithub", r"_pat_[A-Za-z0-9_]{20,}\b"))),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_block", re.compile(
        _join(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?", "PRIVATE", r" KEY-----"))),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("url_with_password", re.compile(r"://[^/\s:@]+:[^/\s:@]{4,}@")),
    ("aws_secret_assignment", re.compile(
        r"(?i)aws_secret_access_key\s*[:=]\s*['\"][^'\"]{16,}['\"]")),
)

# 認証情報の代入: password / api_key / secret / token 等へ字面を代入
_CREDENTIAL_ASSIGN = re.compile(
    r"(?i)\b(?:password|passwd|pwd|api[_-]?key|secret(?:[_-]?key)?|"
    r"access[_-]?token|auth[_-]?token|private[_-]?key|client[_-]?secret)"
    r"\s*[:=]\s*(['\"])((?:(?!\1).){4,}?)\1")

_PERSONAL_PATH_PATTERNS = (
    ("unix_home", re.compile(_join(r"/", "home", r"/[^/\s'\"]+/"))),
    ("mac_home", re.compile(_join(r"/", "Users", r"/[^/\s'\"]+/"))),
    ("windows_home", re.compile(_join(r"[A-Za-z]:\\", "Users", r"\\[^\\\s'\"]+\\"))),
    ("root_home", re.compile(_join(r"/", "root", r"/[^/\s'\"]+"))),
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_EMAIL_ALLOWED_DOMAINS = ("example.com", "example.org", "example.net",
                          "localhost", "users.noreply.github.com")
_PHONE_JP = re.compile(r"\b0[789]0-\d{4}-\d{4}\b")
_TOKEN_CANDIDATE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


@dataclass(frozen=True)
class PublishConfig:
    """Private Overlay から注入される設定。固有名詞はここ経由でのみ入る。"""
    proper_nouns: tuple[str, ...] = ()
    extra_exclude_patterns: tuple[str, ...] = ()
    allowed_data_files: tuple[str, ...] = ()       # 相対パスの fnmatch
    marker_allowlist_paths: tuple[str, ...] = ()   # 方針文書など。秘密検出は免除しない
    extra_sensitive_markers: tuple[str, ...] = ()
    extra_restricted_markers: tuple[str, ...] = ()
    entropy_check: bool = True
    entropy_threshold: float = 4.8

    @classmethod
    def from_overlay(cls, overlay: dict) -> "PublishConfig":
        """Private Overlay 設定 dict から作る。未知キーは無視しないで落とす。"""
        allowed = {f for f in cls.__dataclass_fields__}
        unknown = set(overlay) - allowed
        if unknown:
            raise ValueError(f"unknown overlay keys: {sorted(unknown)}")
        data = {}
        for key, value in overlay.items():
            if isinstance(value, list):
                value = tuple(value)
            data[key] = value
        return cls(**data)

    @classmethod
    def from_overlay_file(cls, path: str | Path) -> "PublishConfig":
        """Private Overlay 設定ファイル（JSON）を読む。呼び出し側が場所を指定する。"""
        raw = Path(path).read_text(encoding="utf-8")
        return cls.from_overlay(json.loads(raw))

    def effective_proper_nouns(self) -> tuple[str, ...]:
        # 2文字未満は誤検出が多すぎるため照合対象にしない
        return tuple(n for n in self.proper_nouns if len(n.strip()) >= 2)


@dataclass(frozen=True)
class Finding:
    path: str        # 走査ルートからの相対パス（絶対パスは残さない）
    line: int        # 1始まり。ファイル単位の検出は 0
    category: str
    pattern: str     # パターン名。検出した値そのものは含めない

    def to_dict(self) -> dict:
        return {"path": self.path, "line": self.line,
                "category": self.category, "pattern": self.pattern}


@dataclass
class ScanReport:
    files_scanned: int = 0
    findings: list[Finding] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # 相対パス

    @property
    def leak_count(self) -> int:
        return len(self.findings)

    @property
    def is_clean(self) -> bool:
        return not self.findings

    def by_category(self) -> dict[str, int]:
        return dict(Counter(f.category for f in self.findings))

    def to_dict(self) -> dict:
        return {"files_scanned": self.files_scanned,
                "leak_count": self.leak_count,
                "is_clean": self.is_clean,
                "by_category": self.by_category(),
                "findings": [f.to_dict() for f in self.findings],
                "skipped": list(self.skipped)}

    def summary(self) -> str:
        return (f"files_scanned={self.files_scanned} "
                f"leaks={self.leak_count} clean={self.is_clean}")


def _is_placeholder(value: str) -> bool:
    v = value.strip().lower()
    if v in _PLACEHOLDER_WORDS:
        return True
    if any(w in v for w in ("example", "placeholder", "dummy", "changeme")):
        return True
    if v.startswith(("<", "${", "{{", "%(")) or set(v) <= {"x", "*", "-", "_", "."}:
        return True
    return False


def _shannon_entropy(token: str) -> float:
    counts = Counter(token)
    n = len(token)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _looks_like_high_entropy_secret(token: str, threshold: float) -> bool:
    if re.fullmatch(r"[0-9a-fA-F]+", token):      # ハッシュ値（16進）は対象外
        return False
    if re.fullmatch(r"[0-9a-fA-F-]{36}", token):  # UUID は対象外
        return False
    classes = sum(bool(re.search(p, token))
                  for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    if classes < 3:                                # 英字だけの識別子は対象外
        return False
    return _shannon_entropy(token) >= threshold


def scan_text(text: str, config: PublishConfig | None = None,
              path: str = "<text>") -> list[Finding]:
    """文字列を走査する。path は結果表示用の相対パス。"""
    cfg = config or PublishConfig()
    findings: list[Finding] = []
    marker_exempt = any(fnmatch.fnmatch(path, p)
                        for p in cfg.marker_allowlist_paths)
    proper = cfg.effective_proper_nouns()
    sensitive = _SENSITIVE_MARKERS + cfg.extra_sensitive_markers
    project = _RESTRICTED_MARKERS + cfg.extra_restricted_markers

    for lineno, line in enumerate(text.splitlines(), start=1):
        for name, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(Finding(path, lineno, CAT_SECRET, name))
        m = _CREDENTIAL_ASSIGN.search(line)
        if m and not _is_placeholder(m.group(2)):
            findings.append(Finding(path, lineno, CAT_CREDENTIAL,
                                    "credential_assignment"))
        for name, pattern in _PERSONAL_PATH_PATTERNS:
            if pattern.search(line):
                findings.append(Finding(path, lineno, CAT_PERSONAL_PATH, name))
        for em in _EMAIL.finditer(line):
            if em.group(1).lower() not in _EMAIL_ALLOWED_DOMAINS:
                findings.append(Finding(path, lineno, CAT_EMAIL, "email_address"))
        if _PHONE_JP.search(line):
            findings.append(Finding(path, lineno, CAT_PHONE, "phone_jp_mobile"))
        if not marker_exempt:
            low = line.casefold()
            for marker in sensitive:
                if marker.casefold() in low:
                    findings.append(Finding(path, lineno, CAT_SENSITIVE_ROW,
                                            "sensitive_row_marker"))
                    break
            for marker in project:
                if marker.casefold() in low:
                    findings.append(Finding(path, lineno, CAT_RESTRICTED,
                                            "restricted_marker"))
                    break
        for noun in proper:
            if noun.casefold() in line.casefold():
                findings.append(Finding(path, lineno, CAT_PROPER_NOUN,
                                        "proper_noun"))
                break
        if cfg.entropy_check:
            for tok in _TOKEN_CANDIDATE.findall(line):
                if _looks_like_high_entropy_secret(tok, cfg.entropy_threshold):
                    findings.append(Finding(path, lineno, CAT_HIGH_ENTROPY,
                                            "high_entropy_token"))
                    break
    return findings


def _is_forbidden_name(name: str) -> bool:
    return any(fnmatch.fnmatch(name, p) for p in FORBIDDEN_NAME_PATTERNS)


def scan_tree(root: str | Path, config: PublishConfig | None = None) -> ScanReport:
    """ディレクトリ木を走査する。シンボリックリンクは辿らず検出として残す。"""
    cfg = config or PublishConfig()
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"scan root is not a directory: {root.name}")
    report = ScanReport()

    def walk(directory: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            rel = entry.relative_to(root).as_posix()
            if entry.is_symlink():
                report.findings.append(Finding(rel, 0, CAT_SYMLINK, "symlink"))
                continue
            if entry.is_dir():
                if entry.name in SKIP_DIRS:
                    report.skipped.append(rel)
                    continue
                if entry.name in FORBIDDEN_DIR_NAMES:
                    report.findings.append(
                        Finding(rel, 0, CAT_FORBIDDEN_FILE, "forbidden_dir"))
                    continue
                walk(entry)
                continue
            if entry.suffix in SKIP_SUFFIXES:
                report.skipped.append(rel)
                continue
            if _is_forbidden_name(entry.name):
                report.findings.append(
                    Finding(rel, 0, CAT_FORBIDDEN_FILE, "forbidden_filename"))
                continue
            if entry.suffix.lower() in DATA_SUFFIXES and not any(
                    fnmatch.fnmatch(rel, p) for p in cfg.allowed_data_files):
                report.findings.append(
                    Finding(rel, 0, CAT_DATA_FILE, "data_or_binary_file"))
                continue
            raw = entry.read_bytes()
            report.files_scanned += 1
            text = raw.decode("utf-8", errors="replace")
            report.findings.extend(scan_text(text, cfg, path=rel))

    walk(root)
    report.findings.sort(key=lambda f: (f.path, f.line, f.category))
    return report
