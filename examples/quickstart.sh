#!/bin/sh
# 架空入力だけで動くクイックスタート。リポジトリのどこから実行してもよい。
# 生成物は実行ディレクトリ直下の quickstart-out/ (.gitignore 済み) に出る。
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHONDONTWRITEBYTECODE=1 exec python3 -B "$ROOT/examples/quickstart.py" "$@"
