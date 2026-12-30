"""python3 -m agent_large {doctor|init|run|status|migrate}

終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
2=入力・設定不正（未初期化含む）、3=停止中または照合が必要で進めない。
複数理由併存時の優先順: 3 > 2 > 1 > 0（個別理由は結果JSONの exit_reasons に残す）。
定期実行は同じ ``run --once`` をユーザーが明示的に有効化した
スケジューラーから呼ぶ。導入しただけでは常駐しない。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .local_loop import LocalLoopError, doctor, init_root, run_once, status
from .migration import MigrationError, load_legacy_payloads, migrate_ledger


def _print(result: dict, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(summary)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m agent_large",
        description="ローカル実験の比較と朝報（外部送信なし）。"
                    "終了コード: 0正常/1実行・検証失敗/2入力・設定不正/"
                    "3停止・照合待ち")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="読取専用の事前確認（依存・設定・機能）")
    p.add_argument("--root", default=".")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-isolation-probe", action="store_true",
                   help="外部スキル隔離の実測を省略する（未検証として表示）")

    p = sub.add_parser("init", help="指定ルートを準備（既存設定・データは保持）")
    p.add_argument("--root", required=True)
    p.add_argument("--example", choices=("research", "none"), default="none")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("run", help="1回だけ実行して終了する")
    p.add_argument("--root", required=True)
    p.add_argument("--once", action="store_true",
                   help="必須。常駐せず1回の起動で上限まで処理する")
    p.add_argument("--dry-run", action="store_true",
                   help="実行予定だけ表示し、状態・成果物を変更しない")
    p.add_argument("--max-steps", type=int, default=10)
    p.add_argument("--time-limit-seconds", type=float, default=300.0)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("status", help="読取専用の状態表示")
    p.add_argument("--root", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("migrate", help="旧台帳を明示的に移行（バックアップ付き）")
    p.add_argument("--root", default=None)
    p.add_argument("--db", default=None, help="台帳DBを直接指定する場合")
    p.add_argument("--backup-dir", default=None)
    p.add_argument("--legacy-payloads", default=None,
                   help="旧入力ペイロード一覧（JSON配列）のファイル")
    p.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "doctor":
            result, code = doctor(args.root,
                                  probe=not args.no_isolation_probe)
            feats = result["features"]
            _print(result, args.json,
                   f"initialized={result['initialized']} "
                   f"local_loop={feats['local_loop']['available']} "
                   f"yaml={feats['yaml_routing_config']['available']} "
                   f"external_skills={feats['external_skills']['available']}"
                   + (f" ({feats['external_skills']['reason']})"
                      if feats["external_skills"]["reason"] else ""))
            return code
        if args.cmd == "init":
            result, code = init_root(
                args.root,
                example=None if args.example == "none" else args.example)
            _print(result, args.json,
                   f"init done: created={result['created']} "
                   f"preserved={result['preserved']}\n次: {result['next']}")
            return code
        if args.cmd == "run":
            if not args.once:
                print("error: run には --once が必要です（常駐しません。"
                      "定期実行はスケジューラーから run --once を呼んでください）",
                      file=sys.stderr)
                return 2
            if args.max_steps < 1:
                print("error: --max-steps は1以上であること", file=sys.stderr)
                return 2
            result, code = run_once(
                args.root, dry_run=args.dry_run, max_steps=args.max_steps,
                time_limit_seconds=args.time_limit_seconds)
            if args.dry_run:
                summary = "\n".join(
                    f"{p['action']}: {p['task_id']}"
                    + (f" ({p['reason']})" if p["reason"] else "")
                    for p in result["planned"]) or "実行予定はありません"
            else:
                summary = (
                    f"executed={result['executed']} done={result['done']} "
                    f"waiting_for_user={result['waiting_for_user']} "
                    f"needs_reconcile={result['needs_reconcile']}\n"
                    + "\n".join(f"{o['outcome']}: {o['task_id']}"
                                for o in result["outcomes"]))
            _print(result, args.json, summary)
            return code
        if args.cmd == "status":
            result, code = status(args.root)
            _print(result, args.json,
                   f"revision={result['revision']} running={result['running']} "
                   f"done={result['done']} "
                   f"waiting_for_user={result['waiting_for_user']} "
                   f"needs_reconcile={result['needs_reconcile']} "
                   f"last_success_at={result['last_success_at']}")
            return code
        if args.cmd == "migrate":
            if bool(args.root) == bool(args.db):
                print("error: --root か --db のどちらか一方を指定してください",
                      file=sys.stderr)
                return 2
            db = Path(args.db) if args.db else \
                Path(args.root) / "private" / "ledger.sqlite"
            payloads = (load_legacy_payloads(args.legacy_payloads)
                        if args.legacy_payloads else None)
            result = migrate_ledger(db, backup_dir=args.backup_dir,
                                    legacy_payloads=payloads)
            _print(result, args.json,
                   f"migrate changed={result['changed']} "
                   f"schema {result['schema_version_before']}"
                   f"->{result['schema_version_after']} "
                   f"backup={result['backup']} "
                   f"needs_reconcile={result['needs_reconcile']}")
            return 0
    except LocalLoopError as exc:
        if getattr(args, "json", False):
            payload = {"error": str(exc), "initialized": False}
            if exc.code:
                payload["code"] = exc.code  # 構造化された原因 (CL-06)
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except MigrationError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
