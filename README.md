# Chronos-Loop — ループエンジニアリング基盤（ハーネス＋エージェント本体）

AIエージェントが「言われなくても先回りして、止まらず、重ならず、証拠付きで」作業を回すための基盤です。
事故防止のハーネス（観測・所有権・実行台帳）の上に、目標→観測→計画→実行→検証→学習→次目標の
7段階ループ本体（28部品・7分野）を乗せています。分野や目標は、使う人が自分のものに設定できます。

## Museに渡して導入する（明示的な導入依頼のときだけ）

このリポジトリのURL（またはフォルダ）を、自分のMuseに渡して、こう言うだけです。

> このリポジトリを導入して。設定も任せる。

明示的な導入依頼を受けた場合、Museは `AGENTS.md` の手順で
`doctor`（読取専用の事前確認）→ `python3 scripts/setup_muse.py`
（設定作成・検証・個人設定置き場の用意・全テスト）まで行います。
レビュー依頼・閲覧だけの依頼・機能修正ではセットアップを実行しません。
詳しくは [INSTALL_FOR_MUSE.md](INSTALL_FOR_MUSE.md)。

## 自分好みに設定する

- 分野・表示ラベル・閾値: `config/domains.local.json`（導入時に汎用サンプルから作成。
  7分野入り。ラベルと閾値は設定だけで変更でき、分野の追加・改名にはコード変更が必要）
- 個人の設定・記録: `private/`（git管理外で、公開されません）

設定は共通ローダー（`agent_large/domains/config_loader.py`）で検証され、
未知の分野・重複・使われない閾値・範囲外の値は理由付きで拒否されます。
設定が不正なときに汎用設定で勝手に継続することはありません。

設定例の詳細は [examples/README.md](examples/README.md)。

## ローカル実験の比較と朝報（CLI）

入力済みの実験結果JSONを、比較→検証→記録→朝報までローカルで通します。
学習ジョブ投入・外部提出・通知送信はしません。

```sh
RUN_ROOT="$(mktemp -d)"
python3 -m agent_large doctor --root "$RUN_ROOT"          # 読取専用の事前確認
python3 -m agent_large init --root "$RUN_ROOT" --example research
python3 -m agent_large run --root "$RUN_ROOT" --once --dry-run  # 予定だけ表示
python3 -m agent_large run --root "$RUN_ROOT" --once      # 1回だけ実行して終了
python3 -m agent_large status --root "$RUN_ROOT" --json
python3 -m agent_large run --root "$RUN_ROOT" --once      # 再実行しても重複しない
```

- `init` は `<ルート>/config/domains.local.json`、`private/goals.json`、
  `private/inbox/`、`private/ledger.sqlite` を準備し、既存の設定とデータを保持します。
- 成果物は `private/artifacts/`、一覧画面と朝夜報は `private/reports/` に出ます。
- 終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
  2=入力・設定不正、3=停止中または照合が必要で進めない。
- 定期実行は、ユーザーが明示的に有効化したスケジューラーから同じ
  `run --once` を呼ぶ形です。導入しただけでは常駐しません。
- 旧台帳の移行は明示コマンドだけです（閲覧・実行では自動移行しません）:
  `python3 -m agent_large migrate --root <ルート>`（バックアップ付き・冪等）

状態は「導入済み／運転中／待機中／一部機能利用不可」を分けて表示します。
一部機能利用不可の例: PyYAMLなし（YAML設定だけ不可、JSONは可）、
bwrapで実隔離できない（外部スキルだけ無効、ローカルコアは可）。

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

## 使うAI（モデル）を選ぶ

導入が終わったら、Museが会話で「使いたいAI」を聞きます。外部AIのCLIが
VMに一つもない状態が初期条件で、**本体の導入と、外部AIへの接続は別**です。
設定を保存しただけでは外部AIは呼び出されません。モデル名を知らなくても、
サービス名だけの申告から下書きを残して後で続けられます。

> **Muse**　使いたいAIを選んでね。複数選べるよ。ChatGPT系、Claude系、
> Google系、その他の接続、Museだけ、あとで設定、から選べる。
> **ユーザー**　ChatGPTとClaude。追加課金はなし。実装はBにして、
> 設計とレビューは任せたい。
> **Muse**　実装はBに固定するね。設計はA、レビューは実装と違う観点を
> 取れるCを提案するよ。まだこのVMでは接続未確認。使うための準備は別に
> 案内するね。
> **ユーザー**　レビューはAに変えて。実装が使えないときは待って。
> **Muse**　この内容で保存するよ。接続できるまで外部AIは呼び出さないよ。

| 工程 | 選択方法 | 担当 | 思考量 | 利用できないとき |
|---|---|---|---|---|
| 設計 | Muse推奨を採用 | A | 高 | 本人に確認 |
| 実装 | 手動固定 | B | 標準 | 待機 |
| レビュー | 手動固定 | A | 高 | 本人に確認 |

- 工程は設計・実装・レビューの3つが基本で、工程ごとに別のAIを併用できます。
  Muse自身も担当に選べます。「全部自分で」「Museのおすすめ」
  「一部だけ固定」から選べ、手動固定した工程は再提案で上書きされません。
- 「お任せ」は候補からの選定の委任です。契約調査・インストール・外部送信・
  追加課金・権限変更の許可は含みません。従量課金は初期オフで、
  課金区分が不明な接続は実行保留です。
- 接続の準備は、選んだ接続だけを対象に「必要なCLI・入手元・変更内容・
  通信先・費用の可能性」を提示し、本人の許可の範囲だけ進めます。
  認証は本人が行います。接続・モデル・思考量・課金経路は個別に確認し、
  未確認のものは `unverified`（保存済み・接続未確認）として保留します。
- 設定はユーザー専用の `private/ai/<scope>/profile.local.json` に保存され、
  公開されません。書き出し（export）では認証情報・確認済み状態・承認を
  含めず、取り込み（import）後は従量課金が無効に戻り、再確認が必要です。
- 「次の案件だけレビューをCに」のような今回限りの変更は、そのジョブに
  だけ紐付き、通常設定は変わりません。

Museが会話から呼ぶ入口は `scripts/model_setup.py` です（ユーザーにCLI操作は
要求しません）。標準入力のJSONを受け、標準出力にJSONを1件返します。

```sh
python3 scripts/model_setup.py <show|preview|recommend|apply|prepare|verify|plan|run-stage|resume|export|import> --json --root . --scope default
```

終了コードは成功0／内部失敗1／入力不正2／保留3／版競合4です。保留は成功と
区別します。`prepare` は計画表示のみで通信・導入をせず、`verify` は
登録済みアダプターが無ければ `unverified` として保留します。入力JSONの
自己申告（承認済み・確認済み等）で外部実行は有効化されません。

**対応状況**: 現時点で実機確認済みの外部接続はありません。接続アダプターは
未登録が既定で、外部担当の工程は保留（`unverified` 等）、Muse担当の工程は
ホスト連携待ち（`pending_host`）として保留します。モデル選択・推奨・保存・
工程の振り分けは、偽の実行器による模擬試験のみで確認しています。
未対応の接続を対応済みとは書きません。
