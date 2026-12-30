#!/usr/bin/env python3
"""確定インデックスの内容から配布ツリーを作り、バイトコード無しで全試験を行う。

既存の作業ツリー・本物のインデックス・オブジェクトDBは変更しない。手順:
  1. 本物のインデックスを一時インデックスへ複製し、そこへ作業ツリー (除外規則適用後)
     を `git add -A` した「確定候補インデックス」を作る。オブジェクトは一時
     ディレクトリへ書き、本物のオブジェクトDBは読取専用の代替置き場として使う。
     (`--index-only` を付けると本物のインデックスをそのまま使う。コミット済み相当の
     内容だけを検査したい時用。未ステージの変更は配布物に入らない。)
  2. インデックスの「全」エントリを除外前に検査する:
     バイトコード (`__pycache__` / `*.pyc` / `*.pyo`)・衝突 (stage≠0)・
     サブモジュール/シンボリックリンク・作業ツリーとの内容差 (SHA不一致)。
     1件でもあれば不合格にする (黙って除外して通さない)。
  3. インデックスの内容だけから配布ツリーを作る (`git checkout-index`)。
     各ファイルのSHA-1がインデックスの記録と一致することを確認し、
     ファイル一覧とSHAを報告に載せる (`--manifest` で全件出力)。
  4. 配布ツリーの中で `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover` を
     実行し、実行後もバイトコードが無いことを確認する。

使い方: python3 scripts/verify_clean_candidate.py [--keep] [--json] [--index-only]
                                                   [--manifest] [--skip-tests]
終了コード: 0=全合格 / 1=試験失敗・インデックス検査不合格 / 2=準備失敗
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_BYTECODE = re.compile(r"(^|/)__pycache__(/|$)|\.py[co]$")


def _git(args, cwd, env=None, check=True) -> bytes:
    proc = subprocess.run(["git", *args], cwd=cwd, env=env,
                          capture_output=True, check=check)
    return proc.stdout


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def candidate_files(root: Path) -> list[str]:
    """作業ツリー基準の候補一覧 (バイトコード除外済み)。互換用の補助で、
    合否判定には使わない。合否は read_index_entries/check_index が除外前に行う。"""
    out = _git(["ls-files", "-z", "--cached", "--others",
                "--exclude-standard"], root)
    names = [n for n in out.decode("utf-8").split("\0") if n]
    return sorted(n for n in names
                  if not _BYTECODE.search(n) and (root / n).is_file())


def build_clean_copy(root: Path, dest: Path) -> int:
    """作業ツリーから除外済み一覧を複製する (互換用。配布ツリーは
    build_tree_from_index で作る)。"""
    count = 0
    for rel in candidate_files(root):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, target)
        count += 1
    return count


def read_index_entries(root: Path, env=None) -> list[dict]:
    """`git ls-files -s` の全エントリ。除外前の生の一覧。"""
    out = _git(["ls-files", "-z", "-s"], root, env)
    entries = []
    for rec in out.decode("utf-8", "surrogateescape").split("\0"):
        if not rec:
            continue
        meta, _, path = rec.partition("\t")
        mode, sha, stage = meta.split(" ")
        entries.append({"mode": mode, "sha": sha, "stage": int(stage),
                        "path": path})
    return entries


def check_index(root: Path, entries: list[dict]) -> dict:
    """インデックス全エントリの検査 (除外前)。問題の一覧を返す。"""
    problems = {"bytecode": [], "conflict": [], "special_mode": [],
                "missing_in_worktree": [], "worktree_mismatch": []}
    for e in entries:
        path = e["path"]
        if _BYTECODE.search(path):
            problems["bytecode"].append(path)
        if e["stage"] != 0:
            problems["conflict"].append(path)
        if e["mode"] not in ("100644", "100755"):
            problems["special_mode"].append(f"{e['mode']} {path}")
            continue
        f = root / path
        if not f.is_file():
            problems["missing_in_worktree"].append(path)
            continue
        if _blob_sha(f.read_bytes()) != e["sha"]:
            problems["worktree_mismatch"].append(path)
    return {k: sorted(v) for k, v in problems.items()}


def _candidate_index(root: Path, tmp: Path, index_only: bool):
    """(環境変数, 説明) を返す。本物のインデックスとオブジェクトDBは変更しない。"""
    if index_only:
        return None, "real-index"
    real_index = Path(_git(["rev-parse", "--path-format=absolute",
                            "--git-path", "index"], root).decode().strip())
    real_objects = _git(["rev-parse", "--path-format=absolute",
                         "--git-path", "objects"], root).decode().strip()
    tmp_index = tmp / "candidate.index"
    if real_index.is_file():
        shutil.copy2(real_index, tmp_index)
    objects = tmp / "objects"
    objects.mkdir()
    env = dict(os.environ, GIT_INDEX_FILE=str(tmp_index),
               GIT_OBJECT_DIRECTORY=str(objects),
               GIT_ALTERNATE_OBJECT_DIRECTORIES=real_objects)
    # 除外規則 (.gitignore) を通る作業ツリーの変更・新規・削除を一時インデックスへ
    _git(["add", "-A", "--", "."], root, env)
    return env, "worktree-added-temp-index"


def build_tree_from_index(root: Path, dest: Path, env) -> None:
    """インデックスの内容だけから配布ツリーを作る (作業ツリーはコピーしない)。"""
    prefix = str(dest) + os.sep
    _git(["checkout-index", "-a", "-f", f"--prefix={prefix}"], root, env)


def tree_manifest(tree: Path) -> dict[str, str]:
    out = {}
    for p in sorted(tree.rglob("*")):
        if p.is_file() and ".git" not in p.relative_to(tree).parts:
            out[p.relative_to(tree).as_posix()] = _blob_sha(p.read_bytes())
    return out


def find_bytecode(tree: Path) -> list[str]:
    found = [str(p.relative_to(tree)) for p in tree.rglob("*.py[co]")]
    found += [str(p.relative_to(tree)) for p in tree.rglob("__pycache__")]
    return sorted(found)


def check_commit_metadata(root: Path, acknowledged=(), config=None,
                          revs=("HEAD",)) -> dict:
    """公開mainから到達できる履歴の署名・メッセージ検査 (PUB-01)。

    個人用の署名情報が残るコミットは不合格にする。履歴の書換えはしない。
    本人が公開を明示して確認したコミットだけ ``acknowledged`` (SHA先頭一致)
    に入れると「確認済み」として分けて報告する（件数は隠さない）。
    今後の署名設定 (user.email) も検査する。"""
    from agent_large.publish.scanner import (scan_git_history,
                                             scan_signing_identity)
    report = scan_git_history(root, config, revs)
    acks = tuple(a for a in (str(x).strip().lower() for x in acknowledged) if a)
    pending, confirmed = [], []
    for f in report.findings:
        sha = f.path.split(":", 1)[-1].lower() if f.path.startswith("commit:") \
            else ""
        if sha and any(sha.startswith(a) or a.startswith(sha) for a in acks):
            confirmed.append(f.to_dict())
        else:
            pending.append(f.to_dict())
    signing = [f.to_dict() for f in scan_signing_identity(root, config)]
    return {"commits_checked": report.files_scanned,
            "findings": pending, "acknowledged_findings": confirmed,
            "signing_findings": signing,
            "ok": not pending and not signing}


def run(keep: bool = False, index_only: bool = False,
        skip_tests: bool = False, manifest: bool = False,
        acknowledge_commits=()) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="chronos-clean-candidate-"))
    clean = tmp / "candidate"
    clean.mkdir()
    report = {"clean_dir": str(clean), "index_source": "", "index_entries": 0,
              "index_problems": {}, "files": 0, "manifest_mismatch": [],
              "before_bytecode": [], "after_bytecode": [],
              "tests_returncode": None, "tests_summary": "", "ok": False}
    try:
        report["commit_metadata"] = check_commit_metadata(
            ROOT, acknowledge_commits)
        env, source = _candidate_index(ROOT, tmp, index_only)
        report["index_source"] = source
        entries = read_index_entries(ROOT, env)
        report["index_entries"] = len(entries)
        problems = check_index(ROOT, entries)
        report["index_problems"] = {k: v for k, v in problems.items() if v}
        build_tree_from_index(ROOT, clean, env)
        files = tree_manifest(clean)
        report["files"] = len(files)
        expected = {e["path"]: e["sha"] for e in entries
                    if e["mode"] in ("100644", "100755")}
        report["manifest_mismatch"] = sorted(
            [p for p in expected if files.get(p) != expected[p]]
            + [p for p in files if p not in expected])
        if manifest:
            report["manifest"] = files
        report["before_bytecode"] = find_bytecode(clean)
        index_ok = not report["index_problems"] and not report["manifest_mismatch"]
        if skip_tests or not index_ok or report["before_bytecode"]:
            report["ok"] = (False if not skip_tests else index_ok) \
                and report["commit_metadata"]["ok"]
            if not index_ok:
                report["tests_summary"] = "インデックス検査不合格のため試験を実行しない"
            return report
        # 試験の一部 (.gitignore の照合) が git を使うため、配布ツリーの中だけで
        # 空のリポジトリを作る。元の作業ツリーのリポジトリには触れない。
        subprocess.run(["git", "init", "-q"], cwd=clean, check=True,
                       capture_output=True)
        run_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        for k in ("GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            run_env.pop(k, None)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover",
             "-s", "tests", "-t", "."],
            cwd=clean, env=run_env, capture_output=True, text=True)
        report["tests_returncode"] = proc.returncode
        tail = [ln for ln in proc.stderr.splitlines() if ln.strip()]
        report["tests_summary"] = " / ".join(tail[-3:])
        report["after_bytecode"] = find_bytecode(clean)
        report["ok"] = (proc.returncode == 0 and not report["before_bytecode"]
                        and not report["after_bytecode"] and index_ok
                        and report["commit_metadata"]["ok"])
        if not report["ok"]:
            report["tests_tail"] = "\n".join(proc.stderr.splitlines()[-40:])
        return report
    finally:
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            report["kept"] = str(tmp)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep", action="store_true", help="配布ツリーを残す")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--index-only", action="store_true",
                    help="本物のインデックスをそのまま使う (未ステージ変更は含まない)")
    ap.add_argument("--manifest", action="store_true",
                    help="配布ツリーの全ファイルとSHAを出力する")
    ap.add_argument("--skip-tests", action="store_true",
                    help="インデックス検査と配布ツリー作成だけ行う")
    ap.add_argument("--acknowledge-commit", action="append", default=[],
                    metavar="SHA",
                    help="本人が公開を明示して確認した既存コミット (複数可)。"
                         "履歴は書き換えず、確認済みとして分けて報告する")
    args = ap.parse_args(argv)
    try:
        report = run(keep=args.keep, index_only=args.index_only,
                     skip_tests=args.skip_tests, manifest=args.manifest,
                     acknowledge_commits=args.acknowledge_commit)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"準備に失敗しました: {type(exc).__name__}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"clean candidate: source={report['index_source']} "
              f"index_entries={report['index_entries']} files={report['files']} "
              f"index_problems={sum(len(v) for v in report['index_problems'].values())} "
              f"manifest_mismatch={len(report['manifest_mismatch'])} "
              f"bytecode_before={len(report['before_bytecode'])} "
              f"bytecode_after={len(report['after_bytecode'])} "
              f"tests_rc={report['tests_returncode']} ok={report['ok']}")
        for kind, items in report["index_problems"].items():
            print(f"  {kind}: {items[:10]}")
        cm = report.get("commit_metadata", {})
        print(f"commit metadata: commits={cm.get('commits_checked')} "
              f"findings={len(cm.get('findings', []))} "
              f"acknowledged={len(cm.get('acknowledged_findings', []))} "
              f"signing={len(cm.get('signing_findings', []))} "
              f"ok={cm.get('ok')}")
        print(report["tests_summary"])
        if not report["ok"] and report.get("tests_tail"):
            print(report["tests_tail"])
        if args.manifest:
            for path, sha in report.get("manifest", {}).items():
                print(f"{sha}  {path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
