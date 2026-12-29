# Chronos-Loop — ループエンジニアリング基盤（ハーネス＋エージェント本体）

AIエージェントが「言われなくても先回りして、止まらず、重ならず、証拠付きで」作業を回すための基盤です。
事故防止のハーネス（観測・所有権・実行台帳）の上に、目標→観測→計画→実行→検証→学習→次目標の
7段階ループ本体（28部品・7分野）を乗せています。分野や目標は、使う人が自分のものに設定できます。

## Museに渡すだけ（自動導入）

このリポジトリのURL（またはフォルダ）を、自分のMuseに渡して、こう言うだけです。

> このリポジトリを導入して。設定も任せる。

Museは `AGENTS.md` の指示に従い、`python3 scripts/setup_muse.py` を実行して、
設定ファイル作成・個人設定置き場の用意・全テストの合格確認まで自動で行います。
手作業のインストール手順はありません。詳しくは [INSTALL_FOR_MUSE.md](INSTALL_FOR_MUSE.md)。

## 自分好みに設定する

- 分野・目標・閾値: `config/domains.local.json`（導入時に汎用サンプルから自動作成。7分野入りで自由に編集可）
- 個人の設定・記録: `private/`（git管理外で、公開されません）

設定例の詳細は [examples/README.md](examples/README.md)。

## 構成

- `agent_large/kernel/` 台帳・世代リース・優先度・二相実行（核ループ）
- `agent_large/observe/` 差分監視・先回り・夜間実行・取込
- `agent_large/verify/` 証拠検査・制約検査・シャドウ評価・出力検査
- `agent_large/memory/` 4層記憶・判断傾向・失敗分類・自己改善
- `agent_large/airoute/` 外部AI振り分け・資源管理・相互批評
- `agent_large/skill/` GitHubスキル探索・審査・承認ゲート
- `agent_large/safety/` 越境ゲート・緊急停止・復旧
- `agent_large/domains/` 7分野アダプタ（自分の分野に設定可能）
- `agent_large/ui/` 一覧画面・朝夜ダイジェスト
- `agent_large/publish/` 公開走査・クリーン抽出（公開自体は承認ゲート）
- `agent_large/contracts/` 28部品の契約・状態遷移表

## テスト

```sh
python3 scripts/setup_muse.py   # 設定作成＋全テスト（推奨）
# または
python3 -m unittest discover -s tests -t .
```

## 安全の約束

- 二重実行・証拠なし完了・旧世代上書きを止める
- 課金・公開・削除・外部送信は、使う人の明示承認なしに行わない
- 個人情報は公開側に入れない（Public Core と Private Overlay の分離）
