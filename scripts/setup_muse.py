#!/usr/bin/env python3
"""Muse向け自動セットアップ（冪等・上書きなし・外部送信なし）。

Museにこのリポジトリを渡したら、Museはこのスクリプトを1回実行するだけでよい。
- config/domains.local.json が無ければ example から作る（あれば触らない）
- private/（git管理外の個人設定置き場）を作る
- テストを実行して結果を表示する
課金・公開・削除・外部送信は行わない。
"""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    local = ROOT / "config" / "domains.local.json"
    example = ROOT / "config" / "domains.example.json"
    if local.exists():
        print(f"[setup] 既存の設定を保持: {local.relative_to(ROOT)}")
    else:
        shutil.copyfile(example, local)
        print(f"[setup] 設定を作成: {local.relative_to(ROOT)}（自分の分野・目標に編集してください）")

    private = ROOT / "private"
    private.mkdir(exist_ok=True)
    keep = private / "README.local.md"
    if not keep.exists():
        keep.write_text(
            "# Private Overlay\n\n個人の設定・記録はここに置く。git管理外（.gitignore済み）で公開されない。\n",
            encoding="utf-8",
        )
    print("[setup] private/（個人設定置き場、公開されません）を用意")

    print("[setup] テスト実行中...")
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=ROOT,
    )
    if result.returncode == 0:
        print("[setup] 完了。次は config/domains.local.json を自分の分野・目標に合わせて編集してください。")
    else:
        print("[setup] テスト失敗。上記の失敗内容を確認してください。")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
