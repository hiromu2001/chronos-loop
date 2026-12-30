#!/usr/bin/env python3
"""明示的な導入依頼のためのセットアップ（冪等・上書きなし・外部送信なし）。

レビュー依頼・閲覧だけの依頼・機能修正では実行しない（AGENTS.md 参照）。
- config/domains.local.json が無ければ example から作る（あれば触らない）
- 共通ローダーで設定を検証する。不正なら汎用設定で継続せず終了コード2
- private/（git管理外の個人設定置き場）を作る
- テストを実行して結果を表示する（--skip-tests で省略可）
課金・公開・削除・外部送信は行わない。
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="明示的な導入依頼用セットアップ")
    ap.add_argument("--skip-tests", action="store_true",
                    help="テスト実行を省略する（設定作成と検証だけ）")
    args = ap.parse_args(argv)

    from agent_large.domains.config_loader import (
        DomainConfigError, load_domain_config)

    local = ROOT / "config" / "domains.local.json"
    example = ROOT / "config" / "domains.example.json"
    if local.exists():
        print(f"[setup] 既存の設定を保持: {local.relative_to(ROOT)}")
    else:
        shutil.copyfile(example, local)
        print(f"[setup] 設定を作成: {local.relative_to(ROOT)}"
              "（自分の分野・目標に編集してください）")
    try:
        load_domain_config(local)
    except DomainConfigError as exc:
        print(f"[setup] 設定が不正です: {exc}")
        print("[setup] 汎用設定では継続しません。設定を直して再実行してください。")
        return 2
    print("[setup] 設定を検証しました（7分野・閾値）")

    private = ROOT / "private"
    private.mkdir(exist_ok=True)
    keep = private / "README.local.md"
    if not keep.exists():
        keep.write_text(
            "# Private Overlay\n\n個人の設定・記録はここに置く。"
            "git管理外（.gitignore済み）で公開されない。\n",
            encoding="utf-8",
        )
    print("[setup] private/（個人設定置き場、公開されません）を用意")

    if args.skip_tests:
        print("[setup] テストを省略しました。次は "
              "python3 -m agent_large doctor --root . で確認できます。")
        return 0
    print("[setup] テスト実行中...")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=ROOT,
    )
    if result.returncode == 0:
        print("[setup] 完了。次は config/domains.local.json を自分の分野・目標に"
              "合わせて編集してください。")
    else:
        print("[setup] テスト失敗。上記の失敗内容を確認してください。")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
