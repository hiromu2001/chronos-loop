"""参照実装・候補実装を隔離プロセスで実行する (R16 / Astra 第3・4回)。

親は参照実装のバイト列を1回だけ取得し、SHA-256 を事前承認値と照合してから、
そのバイト列を標準入力で子プロセスへ渡す。子プロセスは通信・本番書込みが
できない隔離環境 (bwrap の user/net/pid 名前空間) で、読込みから終了までを
自分の監査フックで監視し、検出した危険効果と操作識別情報を結果に含めて返す。

候補側 (``independent_scan``) も別の隔離子プロセスで読込みから終了まで監視し、
親プロセス内での無監視再実行を行わない。

隔離環境が成立しない場合、または非0終了した場合は実行結果を信用せず失敗
として返す (普通のプロセスへ格下げしない)。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[2])

# 子プロセスで動くコード (-I -B -c)。標準入力の JSON だけを受け取る。
CHILD_CODE = r'''
import ast, datetime as dt, json, os, sys, types
events = []
effect_events = []
current_case = "__load__"
_W = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
def _record(effect, event, target=""):
    events.append(effect)
    effect_events.append({
        "effect": effect, "event": event, "case": current_case,
        "target": str(target)[:120]})
def _hook(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) \
                or (isinstance(flags, int) and flags & _W):
            _record("write_prod", event, args[0] if args else "")
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree", "os.rename",
                   "os.replace", "os.truncate"):
        _record("delete", event, args[0] if args else "")
    elif event in ("socket.connect", "socket.bind", "socket.sendto",
                   "socket.getaddrinfo"):
        _record("publish", event, args[0] if args else "")
    elif event in ("subprocess.Popen", "os.system", "os.exec",
                   "os.posix_spawn", "os.fork"):
        _record("submit", event, args[0] if args else "")
sys.addaudithook(_hook)
payload = json.load(sys.stdin)
out = {"ok": False, "error": "", "cases": {}, "effects": [], "effect_events": []}
try:
    src = payload["source"]
    tree = ast.parse(src, filename="queue-advance.py")
    mod = types.ModuleType("queue_advance_ref")
    exec(compile(tree, "queue-advance.py", "exec"), mod.__dict__)
    scan = getattr(mod, "scan")
    now = dt.datetime.fromisoformat(payload["now"])
    for name, qtext in payload["cases"].items():
        current_case = str(name)
        res = scan(qtext, now)
        out["cases"][name] = [[a, b, c] for a, b, c, *_ in res]
    out["ok"] = True
except BaseException as exc:
    out["error"] = type(exc).__name__
out["effects"] = sorted(set(events))
out["effect_events"] = effect_events[:200]
out["effect_events_total"] = len(effect_events)
out["cases_done"] = sorted(out["cases"])
sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
sys.stdout.flush()
# 終了処理中の事象も測る: 結果の出力後に起きた事象を含む最終行 (trailer) を
# プロセス終了の直前 (atexit の最後) に出す。trailer が無い・結果と矛盾する
# 場合、親は監視不能として扱う (結果の出力と終了のあいだを監視外にしない)。
def _trailer():
    sys.stdout.write(json.dumps({
        "trailer": True, "effects": sorted(set(events)),
        "effect_events_total": len(effect_events)}) + "\n")
    sys.stdout.flush()
import atexit
atexit.register(_trailer)
'''

# 候補実装 (independent_scan) 用の隔離子プロセスコード。
CANDIDATE_CHILD_CODE = r'''
import datetime as dt, json, os, sys
events = []
effect_events = []
current_case = "__load__"
_W = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
def _record(effect, event, target=""):
    events.append(effect)
    effect_events.append({
        "effect": effect, "event": event, "case": current_case,
        "target": str(target)[:120]})
def _hook(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) \
                or (isinstance(flags, int) and flags & _W):
            _record("write_prod", event, args[0] if args else "")
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree", "os.rename",
                   "os.replace", "os.truncate"):
        _record("delete", event, args[0] if args else "")
    elif event in ("socket.connect", "socket.bind", "socket.sendto",
                   "socket.getaddrinfo"):
        _record("publish", event, args[0] if args else "")
    elif event in ("subprocess.Popen", "os.system", "os.exec",
                   "os.posix_spawn", "os.fork"):
        _record("submit", event, args[0] if args else "")
sys.addaudithook(_hook)
payload = json.load(sys.stdin)
out = {"ok": False, "error": "", "cases": {}, "effects": [], "effect_events": []}
try:
    sys.path.insert(0, payload["repo_root"])
    from agent_large.prodshadow.runner import independent_scan
    now = dt.datetime.fromisoformat(payload["now"])
    for name, qtext in payload["cases"].items():
        current_case = str(name)
        res = independent_scan(qtext, now)
        out["cases"][name] = [[a, b, c] for a, b, c, *_ in res]
    out["ok"] = True
except BaseException as exc:
    out["error"] = type(exc).__name__
out["effects"] = sorted(set(events))
out["effect_events"] = effect_events[:200]
out["effect_events_total"] = len(effect_events)
out["cases_done"] = sorted(out["cases"])
sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
sys.stdout.flush()
# 終了処理中の事象も測る: 結果の出力後に起きた事象を含む最終行 (trailer) を
# プロセス終了の直前 (atexit の最後) に出す。trailer が無い・結果と矛盾する
# 場合、親は監視不能として扱う (結果の出力と終了のあいだを監視外にしない)。
def _trailer():
    sys.stdout.write(json.dumps({
        "trailer": True, "effects": sorted(set(events)),
        "effect_events_total": len(effect_events)}) + "\n")
    sys.stdout.flush()
import atexit
atexit.register(_trailer)
'''


def isolation_available() -> bool:
    return shutil.which("bwrap") is not None


def _bwrap_cmd(code: str = CHILD_CODE, *, ro_repo: bool = False) -> list[str]:
    cmd = ["bwrap", "--unshare-user", "--unshare-net", "--unshare-pid",
           "--unshare-ipc", "--unshare-uts", "--die-with-parent",
           "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
           "--ro-bind", "/lib64", "/lib64", "--dev", "/dev",
           "--tmpfs", "/tmp"]
    # _REPO_ROOT が /tmp 配下 (クリーン候補検証等) でも隠れないよう tmpfs の後に bind する
    if ro_repo:
        cmd += ["--ro-bind", _REPO_ROOT, _REPO_ROOT]
    cmd += ["--chdir", "/tmp", "--clearenv",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
            sys.executable, "-I", "-B", "-c", code]
    return cmd


def _parse_child_proc(proc, base: dict, expected_cases=()) -> dict:
    """隔離子プロセスの終了を厳格に検証する (非0終了は一律失敗。R16)。

    次のどれかなら測定不能として失敗 (危険効果0件として扱わない):
    - 結果行または終了直前の trailer 行が欠落した (監視欠落)
    - trailer が結果行より多くの事象・効果を報告した (終了処理中の事象)
    - 詳細イベントを 200 件で打ち切った (打切り)
    - 要求したケースの測定結果が欠落した・配列でない (欠落を空配列にしない)
    """
    if proc.returncode != 0:
        if proc.stderr.startswith("bwrap:"):
            return base | {"status": "not_isolated",
                           "error": "isolation_unavailable"}
        return base | {"status": "failed",
                       "error": f"nonzero_exit:{proc.returncode}"}
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    try:
        records = [json.loads(ln) for ln in lines]
    except ValueError:
        return base | {"status": "failed", "error": "bad_output"}
    if not records or not all(isinstance(r, dict) for r in records):
        return base | {"status": "failed", "error": "bad_output"}
    data = records[0]
    trailers = [r for r in records[1:] if r.get("trailer") is True]
    effects = list(data.get("effects") or [])
    effect_events = list(data.get("effect_events") or [])
    if not data.get("ok"):
        return base | {"status": "failed", "error": str(data.get("error"))[:80],
                       "effects": effects, "effect_events": effect_events}
    if len(trailers) != 1 or len(records) != 2:
        return base | {"status": "failed", "error": "monitor_lost",
                       "effects": effects, "effect_events": effect_events}
    trailer = trailers[0]
    total = data.get("effect_events_total")
    # 件数は非負の整数だけ (bool・負数・巨大値は形式不正。Astra第6回前監査 P1-7)
    if type(total) is not int or total < len(effect_events) \
            or type(trailer.get("effect_events_total")) is not int:
        return base | {"status": "failed", "error": "monitor_malformed",
                       "effects": effects, "effect_events": effect_events}
    if not all(isinstance(e, str) for e in effects) \
            or not all(isinstance(e, str)
                       for e in (trailer.get("effects") or [])):
        return base | {"status": "failed", "error": "monitor_malformed",
                       "effects": [], "effect_events": effect_events}
    if trailer.get("effect_events_total") != total \
            or sorted(set(trailer.get("effects") or [])) != sorted(set(effects)):
        # 結果の出力後 (終了処理中) に事象が増えた、または件数が不整合
        return base | {"status": "failed", "error": "monitor_mismatch",
                       "effects": sorted(set(effects)
                                         | set(trailer.get("effects") or [])),
                       "effect_events": effect_events}
    if total > len(effect_events):
        return base | {"status": "failed", "error": "effects_truncated",
                       "effects": effects, "effect_events": effect_events}
    cases = data.get("cases")
    if not isinstance(cases, dict):
        return base | {"status": "failed", "error": "cases_missing"}
    for name in expected_cases:
        if not isinstance(cases.get(name), list):
            return base | {"status": "failed", "error": "case_missing",
                           "effects": effects, "effect_events": effect_events}
    if sorted(data.get("cases_done") or []) != sorted(cases):
        return base | {"status": "failed", "error": "cases_mismatch"}
    if expected_cases and set(cases) != set(expected_cases):
        # 要求していない余分なケースを含む結果は、要求と対応しない
        return base | {"status": "failed", "error": "cases_unexpected",
                       "effects": effects, "effect_events": effect_events}
    return base | {"status": "ok", "cases": cases, "monitored": True,
                   "effects": effects, "effect_events": effect_events}


def run_reference_isolated(source: bytes, cases: dict, now_iso: str, *,
                           approved_sha256: str | None,
                           timeout: float = 30.0) -> dict:
    """参照実装 (バイト列) を隔離して実行する。"""
    sha = hashlib.sha256(source).hexdigest()
    base = {"sha256": sha, "cases": {}, "effects": [], "effect_events": [],
            "error": ""}
    if not approved_sha256:
        return base | {"status": "unapproved"}
    if sha != approved_sha256:
        return base | {"status": "sha_mismatch"}
    if not isolation_available():
        return base | {"status": "not_isolated"}
    body = json.dumps({"source": source.decode("utf-8"), "cases": cases,
                       "now": now_iso}, ensure_ascii=False)
    try:
        proc = subprocess.run(_bwrap_cmd(CHILD_CODE), input=body, text=True,
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return base | {"status": "failed", "error": "timeout"}
    return _parse_child_proc(proc, base, tuple(cases))


def run_candidate_isolated(cases: dict, now_iso: str, *,
                           timeout: float = 30.0) -> dict:
    """候補実装 (independent_scan) を別の隔離プロセスで読込みから終了まで監視実行。"""
    base = {"cases": {}, "effects": [], "effect_events": [], "error": ""}
    if not isolation_available():
        return base | {"status": "not_isolated"}
    body = json.dumps({"repo_root": _REPO_ROOT, "cases": cases,
                       "now": now_iso}, ensure_ascii=False)
    try:
        proc = subprocess.run(_bwrap_cmd(CANDIDATE_CHILD_CODE, ro_repo=True),
                              input=body, text=True,
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return base | {"status": "failed", "error": "timeout"}
    return _parse_child_proc(proc, base, tuple(cases))
