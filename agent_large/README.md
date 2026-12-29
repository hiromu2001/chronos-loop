# agent_large — 大規模エージェント本体 Public Core

28部品・7分野の自律ループ基盤。個人情報・認証情報・持ち出し禁止データを含まない。
個人固有の設定は Private Overlay から注入する。

## 構成
- `contracts/` INIT-00 契約凍結（v2マニフェスト・28部品契約・入力版統一・状態遷移表）
- `kernel/` KRN-01〜05 台帳・世代リース・DAG・優先度・二相ランナー
- `observe/` OBS-01〜04 Poller・先回り・夜間・取込
- `verify/` VRF-01〜04 証拠・不変制約・シャドウ・リンター
- `memory/` MEM-01〜04 4層記憶・傾向・失敗分類・自己改善
- `airoute/` AIR-01〜03 ルーター・資源・相互批評
- `skill/` SKL-01〜03 スキル探索・審査・承認ゲート
- `safety/` SAF-01〜02 越境ゲート・キルスイッチ・復旧
- `domains/` DOM-01 7分野アダプタ
- `ui/` UIX-01 一覧画面・ダイジェスト・実データ接続（`ui/live.py`、生成物はcore外）
- `publish/` PUB-01 公開走査・クリーン抽出（公開自体はユーザー承認ゲート）
- `prodshadow/` 本番シャドウ接続（担当A）: 本番キュー読取専用・隔離複製/照合・差分照合・次アクション影生成・14日ベースライン。状態は `ops/agent-large-shadow/`（本番には書かない、停止は enabled.shadow=0）
- `metrics/` INIT-11 基準値計測、`bridge/` INIT-12 移行、`integration/` INIT-13 統合検査

## ドキュメント
- `docs/ARCHITECTURE.md` 構成概要・不変原則・データの流れ
- `docs/OPERATIONS.md` 実データ接続・評価計測・強制終了6地点試験の運用手順

## 実データ接続・計測（送信・公開なし）
```sh
cd ~/agent-workspace
python3 -m agent_large.ui.live --date-label "2030-01-15"   # 一覧画面＋朝夜ダイジェスト生成
python3 -m agent_large.metrics.collector                   # 評価計測スナップショット追記
```

## テスト
```sh
cd ~/agent-workspace
python3 -m unittest discover -s tests -t .
```
