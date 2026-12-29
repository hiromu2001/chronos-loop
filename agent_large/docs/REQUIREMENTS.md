# 動作環境

| 項目 | 内容 |
|---|---|
| OS | Linux（`fcntl` によるファイルロックを使うため。Windows は非対応。macOS は未検証） |
| Python | 3.10 以上を想定。テストは 3.12 で確認 |
| 標準ライブラリのみで動く範囲 | 台帳（`sqlite3`、WAL）・二相ランナー・安全ゲート・分野アダプタ・走査・一覧画面・計測 |
| PyYAML（任意） | あれば YAML 形式のルーティング設定を読む。無ければ JSON 形式のみで、YAML入力は依存名を示して停止する（`airoute/config.py`）。導入は `pip install 'chronos-loop[yaml]'`、テスト用は `pip install 'chronos-loop[test]'`（`pyproject.toml`） |
| Bubblewrap `bwrap`（任意） | 外部コードの隔離実行（`skill/`）。有無だけでなく実隔離を `doctor` のプローブで実測する。成立しない環境では外部スキルは無効（通常実行へ格下げしない）。ローカルコアの可否は別に表示する |
| ネットワーク | 不要（テスト・クイックスタートとも外部通信しない） |
| Git | 不要（公開・push の手順は含まない） |

## 確認コマンド

```sh
python3 --version
python3 -m agent_large doctor --root .   # 依存・設定・機能を理由付きで表示（読取専用）
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -t .
```

`bwrap` が無い、または権限不足で隔離が成立しない環境では、外部コードの実行は拒否される
（隔離できたふりはしない）。実隔離できない環境では隔離正常系テストは拒否確認のうえ skip として分け、「全試験成功」に含めない。対応を検証していないOSの全機能対応はうたわない。

## 書き込み先

- 既定の生成物は実行ディレクトリ直下の `agent-large-live/` と `quickstart-out/`（どちらも `.gitignore` 済み）。
- `agent_large/` 配下へ実データ由来の生成物を出す指定は拒否される。
- バイトコード（`__pycache__`）を作りたくない場合は `PYTHONDONTWRITEBYTECODE=1` と `python3 -B` を使う。
