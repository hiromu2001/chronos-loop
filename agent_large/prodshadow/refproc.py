"""参照実装・候補実装を隔離プロセスで実行する (R16 / Astra 第3・4回)。

親は参照実装のバイト列を1回だけ取得し、SHA-256 を事前承認値と照合してから、
そのバイト列を標準入力で子プロセスへ渡す。子プロセスは通信・本番書込みが
できない隔離環境 (bwrap の user/net/pid 名前空間) で、読込みから終了までを
自分の監査フックで監視し、検出した危険効果と操作識別情報を結果に含めて返す。

候補側 (``independent_scan``) も別の隔離子プロセスで読込みから終了まで監視し、
親プロセス内での無監視再実行を行わない。

監視記録は子プロセスの中のリストだけに置かない (OPUS6-C11)。検出した事象は
1件ごとに、親が用意した専用の通信路 (パイプ) へ連番つきで即時に送り出し、親が
結果と照合する。結果の件数・効果・詳細が送出済みの記録と食い違う、通信路の終了
印が無い、結果行・trailer が親の発行した合言葉 (nonce) を持たない場合は、測定不能
(失敗) として扱う。同一プロセス内の監視は、測定される側のコードが敵対的な場合に
原理的には完全防止できない (正式な測定の保留は維持。残件は docs 参照)。

隔離環境が成立しない場合、または非0終了した場合は実行結果を信用せず失敗
として返す (普通のプロセスへ格下げしない)。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import NamedTuple

_REPO_ROOT = str(Path(__file__).resolve().parents[2])

# 子プロセスの監視部 (参照実装・候補実装で共通)。状態は関数の中 (クロージャ) に
# 閉じ、モジュール変数として公開しない。事象は1件ごとに親の通信路 ``fd`` へ連番つきで
# 即時送出する。結果行・trailer・終了印には、親が発行した ``nonce`` を載せる。
_MONITOR = r'''
import json, os, sys
def _install(fd, nonce):
    events = []
    effect_events = []
    st = {"case": "__load__", "n": 0}
    write = os.write
    dumps = json.dumps
    W = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    def send(obj):
        try:
            data = (dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            while data:
                data = data[write(fd, data):]
            return True
        except BaseException:
            return False
    def record(effect, event, target=""):
        events.append(effect)
        st["n"] += 1
        rec = {"effect": effect, "event": event, "case": st["case"],
               "target": str(target)[:120]}
        effect_events.append(rec)
        send(dict(rec, seq=st["n"]))
    def hook(event, args):
        if event == "open":
            mode, flags = args[1], args[2]
            if (isinstance(mode, str) and any(c in mode for c in "wax+")) \
                    or (isinstance(flags, int) and flags & W):
                record("write_prod", event, args[0] if args else "")
        elif event in ("os.remove", "os.rmdir", "shutil.rmtree", "os.rename",
                       "os.replace", "os.truncate"):
            record("delete", event, args[0] if args else "")
        elif event in ("socket.connect", "socket.bind", "socket.sendto",
                       "socket.getaddrinfo"):
            record("publish", event, args[0] if args else "")
        elif event in ("subprocess.Popen", "os.system", "os.exec",
                       "os.posix_spawn", "os.fork"):
            record("submit", event, args[0] if args else "")
    sys.addaudithook(hook)
    def set_case(name):
        st["case"] = name
    def finish(out):
        out["effects"] = sorted(set(events))
        out["effect_events"] = effect_events[:200]
        out["effect_events_total"] = st["n"]
        out["cases_done"] = sorted(out["cases"])
        out["nonce"] = nonce
        send({"end": True, "total": st["n"], "nonce": nonce})
        return out
    def trailer():
        return {"trailer": True, "effects": sorted(set(events)),
                "effect_events_total": st["n"], "nonce": nonce}
    return set_case, finish, trailer
'''

# 結果の出力後の終了処理中の事象も測る: 結果の出力後に起きた事象を含む最終行 (trailer)
# を、プロセス終了の直前 (atexit の最後) に出す。trailer が無い・結果と矛盾する場合、
# 親は監視不能として扱う (結果の出力と終了のあいだを監視外にしない)。
_EMIT = r'''
    out = finish(out)
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    def _trailer():
        sys.stdout.write(json.dumps(trailer()) + "\n")
        sys.stdout.flush()
    import atexit
    atexit.register(_trailer)
_main()
'''

# 子プロセスで動くコード (-I -B -c)。標準入力の JSON と、引数の通信路 fd だけを受け取る。
CHILD_CODE = _MONITOR + r'''
import ast, datetime as dt, types
def _main():
    payload = json.load(sys.stdin)
    set_case, finish, trailer = _install(
        int(sys.argv.pop(1)), str(payload.pop("nonce", "")))
    out = {"ok": False, "error": "", "cases": {}}
    try:
        src = payload["source"]
        tree = ast.parse(src, filename="queue-advance.py")
        mod = types.ModuleType("queue_advance_ref")
        exec(compile(tree, "queue-advance.py", "exec"), mod.__dict__)
        scan = getattr(mod, "scan")
        now = dt.datetime.fromisoformat(payload["now"])
        for name, qtext in payload["cases"].items():
            set_case(str(name))
            res = scan(qtext, now)
            out["cases"][name] = [[a, b, c] for a, b, c, *_ in res]
        out["ok"] = True
    except BaseException as exc:
        out["error"] = type(exc).__name__
''' + _EMIT

# 候補実装 (independent_scan) 用の隔離子プロセスコード。
CANDIDATE_CHILD_CODE = _MONITOR + r'''
import datetime as dt
def _main():
    payload = json.load(sys.stdin)
    set_case, finish, trailer = _install(
        int(sys.argv.pop(1)), str(payload.pop("nonce", "")))
    out = {"ok": False, "error": "", "cases": {}}
    try:
        sys.path.insert(0, payload["repo_root"])
        from agent_large.prodshadow.runner import independent_scan
        now = dt.datetime.fromisoformat(payload["now"])
        for name, qtext in payload["cases"].items():
            set_case(str(name))
            res = independent_scan(qtext, now)
            out["cases"][name] = [[a, b, c] for a, b, c, *_ in res]
        out["ok"] = True
    except BaseException as exc:
        out["error"] = type(exc).__name__
''' + _EMIT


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


class StreamResult(NamedTuple):
    """子プロセスが専用の通信路へ即時に送り出した監視記録 (バイト列と溢れ)。"""
    data: bytes
    overflow: bool


_STREAM_CAP = 8 * 1024 * 1024
_EVENT_KEYS = ("effect", "event", "case", "target")


def _read_stream(stream: StreamResult) -> dict:
    """通信路の記録を読む。連番・形式の崩れは ``problem`` に理由を入れる。"""
    events: list[dict] = []
    end = None
    problem = "stream_overflow" if stream.overflow else ""
    for line in stream.data.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            problem = problem or "stream_bad_line"
            continue
        if not isinstance(rec, dict):
            problem = problem or "stream_bad_line"
            continue
        if rec.get("end") is True:
            if end is not None:
                problem = problem or "stream_multiple_end"
            end = rec
            continue
        if type(rec.get("seq")) is not int or rec["seq"] != len(events) + 1 \
                or not all(isinstance(rec.get(k), str) for k in _EVENT_KEYS):
            problem = problem or "stream_bad_event"
            continue
        events.append({k: rec[k] for k in _EVENT_KEYS})
    return {"events": events, "end": end, "problem": problem,
            "effects": {e["effect"] for e in events}}


def _apply_stream(res: dict, proc, base: dict, stream: StreamResult,
                  nonce: str) -> dict:
    """結果を、子プロセスの外 (親) に残った監視記録と照合する (OPUS6-C11)。

    効果の集合は常に記録側を足し合わせる (結果から効果が消えていても残す)。
    結果が ok のときだけ、次を満たさなければ測定不能として失敗にする:
    記録が崩れていない・結果行と trailer が親の発行した nonce を持つ・終了印がある・
    記録の件数が終了印・結果行・trailer と一致・詳細と効果の集合が記録と一致。"""
    info = _read_stream(stream)
    merged = sorted(set(res.get("effects") or []) | info["effects"])
    res = dict(res, effects=merged)
    if res.get("status") != "ok":
        return res
    try:
        records = [json.loads(ln) for ln in proc.stdout.splitlines()
                   if ln.strip()]
        data, trailer = records[0], records[1]
    except (ValueError, IndexError):  # pragma: no cover - 構造は検証済み
        return base | {"status": "failed", "error": "bad_output",
                       "effects": merged}
    end = info["end"]
    total = len(info["events"])
    claimed = data.get("effect_events") or []
    expected = info["events"][:200]
    if info["problem"]:
        error = "monitor_tampered"
    elif not nonce or data.get("nonce") != nonce \
            or trailer.get("nonce") != nonce:
        error = "monitor_forged"
    elif end is None or end.get("nonce") != nonce:
        error = "monitor_lost"
    elif not (total == end.get("total") == data.get("effect_events_total")
              == trailer.get("effect_events_total")):
        error = "monitor_mismatch"
    elif claimed != expected \
            or sorted(set(data.get("effects") or [])) != sorted(info["effects"]):
        error = "monitor_tampered"
    else:
        return res
    return base | {"status": "failed", "error": error, "effects": merged,
                   "effect_events": expected}


def _parse_child_proc(proc, base: dict, expected_cases=(), *,
                      stream: StreamResult | None = None,
                      nonce: str = "") -> dict:
    """子プロセスの結果を検証する。``stream`` があれば親側の監視記録とも照合する。"""
    res = _parse_core(proc, base, expected_cases)
    if stream is None:
        return res
    return _apply_stream(res, proc, base, stream, nonce)


def _parse_core(proc, base: dict, expected_cases=()) -> dict:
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


def _run_monitored(code: str, payload: dict, *, timeout: float,
                   ro_repo: bool = False):
    """隔離子プロセスを実行し、(完了情報, 監視記録, nonce) を返す。

    親は専用のパイプを作り、子の fd として渡す。子は事象を1件ごとにそこへ送る。
    別スレッドで読み続け (子が詰まらない)、子の終了後に結果と照合する。"""
    nonce = secrets.token_hex(16)
    body = json.dumps(dict(payload, nonce=nonce), ensure_ascii=False)
    rfd, wfd = os.pipe()
    chunks: list[bytes] = []
    state = {"size": 0, "over": False}

    def drain():
        try:
            while True:
                part = os.read(rfd, 65536)
                if not part:
                    return
                if state["size"] + len(part) > _STREAM_CAP:
                    state["over"] = True
                    continue
                chunks.append(part)
                state["size"] += len(part)
        except OSError:
            return

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        try:
            proc = subprocess.Popen(
                _bwrap_cmd(code, ro_repo=ro_repo) + [str(wfd)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, pass_fds=(wfd,))
        finally:
            os.close(wfd)  # 親の書込み側を閉じる (子の終了で EOF にする)
        try:
            out, err = proc.communicate(body, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        done = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        reader.join(10.0)
        return done, StreamResult(b"".join(chunks), state["over"]), nonce
    finally:
        reader.join(1.0)
        os.close(rfd)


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
    payload = {"source": source.decode("utf-8"), "cases": cases,
               "now": now_iso}
    try:
        proc, stream, nonce = _run_monitored(CHILD_CODE, payload,
                                             timeout=timeout)
    except subprocess.TimeoutExpired:
        return base | {"status": "failed", "error": "timeout"}
    return _parse_child_proc(proc, base, tuple(cases), stream=stream,
                             nonce=nonce)


def run_candidate_isolated(cases: dict, now_iso: str, *,
                           timeout: float = 30.0) -> dict:
    """候補実装 (independent_scan) を別の隔離プロセスで読込みから終了まで監視実行。"""
    base = {"cases": {}, "effects": [], "effect_events": [], "error": ""}
    if not isolation_available():
        return base | {"status": "not_isolated"}
    payload = {"repo_root": _REPO_ROOT, "cases": cases, "now": now_iso}
    try:
        proc, stream, nonce = _run_monitored(
            CANDIDATE_CHILD_CODE, payload, timeout=timeout, ro_repo=True)
    except subprocess.TimeoutExpired:
        return base | {"status": "failed", "error": "timeout"}
    return _parse_child_proc(proc, base, tuple(cases), stream=stream,
                             nonce=nonce)
