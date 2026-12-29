# 運用手順

すべてリポジトリのルートで実行する。外部送信・公開・課金は行わない。
動作環境は [REQUIREMENTS.md](REQUIREMENTS.md) を参照。

## まず動かす（実データなし）

```sh
sh examples/quickstart.sh
```

架空の入力だけで、分野アダプタ・安全ゲート・二相ランナー・一覧画面・計測を一通り動かす。
生成物は実行ディレクトリ直下の `quickstart-out/`（`.gitignore` 済み）に出る。

## 一覧画面・朝夜ダイジェスト（UIX-01）

作業キュー（Markdown）を読み取り専用で取り込み、一覧画面（HTML/JSON）と朝・夜ダイジェストを生成する。
形式は `examples/work-queue.example.md` を参照。送信はしない。

```sh
python3 -m agent_large.ui.live --queue examples/work-queue.example.md \
    --out agent-large-live --date-label "2030-01-15"
# 台帳DBを出典にする場合
python3 -m agent_large.ui.live --ledger-db <ledger.sqlite> --out <出力先>
```

- 出力先の既定は実行ディレクトリ直下の `agent-large-live/`（`.gitignore` 済み、`agent_large/` の外）。
  実タスク名を含む生成物を `agent_large/` 配下へ出す指定は拒否される。
- 生成物: `dashboard.html` / `dashboard.json` / `digest-morning.md` / `digest-evening.md`
- 要判断は `blocked-gate`（要承認）/ `blocked-user-fact`（要回答）/
  成否不明効果 `intent`/`unknown`（照合待ち。再実行しない）を種類別に
  1か所へ集約する。`overview.approval_count` は総数、
  `overview.approval_counts_by_kind` が種類別件数。
- キュー読取は従来箇条書きと台帳投影（状態別見出し＋表）の両形式に対応する。
  明示分野を優先し、未知分野・未知状態も総数から落とさない。
- 台帳閲覧は読取専用接続（`mode=ro`）で、存在しないDBや親ディレクトリを
  作らない。欠落・スキーマ不一致は失敗として出す。
- 夜間記録の入力がなければ夜間成果は「未測定」。観測済みで0件の場合だけ
  0件と表示する。実行中・着手可能が0件なら「待機中」と表示する。
- URL・メール・トークン様式は表示前に伏せ、件数を `source.redactions` に出す。
- 解釈できないキュー行・宣言件数との不一致は `source.warnings` に
  行番号と理由コードだけを残す（入力行そのものは出さない）。

## 評価計測

```sh
python3 -m agent_large.metrics.collector --queue examples/work-queue.example.md   # 1回分を追記
python3 -m agent_large.metrics.collector --queue <キュー> --ledger-db <ledger.sqlite>
python3 -m agent_large.metrics.collector --ledger-db <ledger.sqlite>  # DB単独（キューを開かない）
```

- 記録先の既定は `agent-large-live/metrics/snapshots.jsonl`
  （追記のみ・過去行は書き換えない。初回行が基準値）。
- 催促発言・夜間成果・着手遅延・安全系事故件数は、実入力が注入されるまで「未測定」（null）で、0と偽らない。
- 催促分類への会話ログ投入、夜間成果の算入判定は入力注入式
  （`metrics.classify` / `metrics.outcomes` / `metrics.kpi.aggregate_kpi`）。
  入力ログなしは未測定で、観測済み0件と区別する。基準0件からの削減率は
  未定義とし、「催促ゼロ維持」を別指標で示す。
- 出典（キュー/台帳/両方）が基準値と変わった差分は比較不能と示す。

## 外部効果の承認（実行直前ゲート）

外部へ出る実行（公開・送信・提出など）は、実行器を呼ぶ直前に共通ゲート（`agent_large/safety`）を通す。

- `kernel.runner.TwoPhaseRunner.run(...)` と `airoute.router.Router.run(...)` は
  `gate_action=` / `external_effect=` / `approval_store=` / `approval_token=` を受け取る。
  外部効果なのに `gate_action` が無い、承認待ち（HOLD）、禁止（HARD_DENY）のいずれも、実行関数を呼ばない。
- 承認トークンは「操作名・宛先・データ分類・内容（本文とペイロード）」に束縛されたワンタイム。
  発行は `ApprovalTokenStore.issue_for_action(action, category)`。1つでも変わると通らない。
- 禁止分類の持ち出しはトークンがあっても通らない。
- 旧名・別名のデータ分類タグは公開コードに書かず、非公開設定で `GateConfig(tag_aliases={別名: 正規分類})`
  として注入する。分野アダプタには `config["gate"]` で渡せる。
- 承認の確認と消費は分離する。重複・照合待ち・失効リース・必須モデル不在・
  実行器なし・ロック/予算不足では承認を消費しない（`peek_before_effect` で
  事前確認し、新規試行の確定直前に1回だけ消費する）。必須モデルが経路に
  無い/利用不能な場合は下位モデルで代替せず保留する。費用0でもロック・
  上限・フロアを毎回確認する。対話エンジンも `pool=` 指定で同じ管理を受ける。

## 停止・記憶・公開除外（R06-R08）

- 停止は `KillSwitch.check(domain, skill, fullauto=True)`（自動経路）が
  全体・全自動・分野・スキルを共通で見る。手動の読取・復旧は
  `fullauto=False` で残す。夜間障害は分野停止を共通窓口にも立て、
  夜間状態JSONが壊れたら自動実行を保留して朝報最上段に出す。
  解除は明示確認のみ（破損ファイルは退避して保持する）。
- 記憶ストアはプロセス間ロック内で最新状態を再読込してから書き、
  JSONは原子的に置換する。破損ファイルは空データで上書きせず例外で止める。
- 公開除外の正本は `agent_large/publish/excludes.py`（`.gitignore` は再生成）。
  ライブ出力・作業キュー正本/複製・記憶ファイル・SQLite付随ファイル
  （wal/shm/journal）を含めない。抽出マニフェストには除外パスを列挙せず
  件数だけを残す。既存README/LICENSEは保持し不足分だけ生成する。
  `publish()` の実送信拒否は維持する。

## 強制終了試験（6地点）

`tests/test_chaos_integration.py` が実子プロセスを SIGKILL する。

| 地点 | 期待結果 | テスト |
|---|---|---|
| 実行意図記録後 | 照合要求・再実行なし | TestKillRecovery (intent) |
| 実行開始記録後 | 成否不明として照合・未受領確定後にのみ再試行 | TestKillRecoveryRemainingPoints (started) |
| 模擬実行先の受領後 | 受領証から一意に確定 | TestKillRecovery (effect_received) |
| 証拠保存後 | 保存済み成果を sha 再検証して確定・再実行なし | TestKillRecoveryRemainingPoints (evidence_saved) |
| 台帳確定後 | 実行せず確定済み結果を再利用 | TestKillRecovery (confirmed) |
| 投影後 | 確定済み結果を再利用・投影一致を保持 | TestKillRecoveryRemainingPoints (projection) |

各地点3回。障害拡充として、イベント改竄の連鎖検出・リース失効時の
変更0拒否・同時遷移の整合・キルスイッチ→ダイジェスト最上段連動・
WAL再オープン後の重複実行防止も同ファイルで検証する。

## ローカル実験ループと移行（R14-R16・第6/7節）

```sh
python3 -m agent_large doctor --root <ルート>            # 読取専用。初期化前でも可
python3 -m agent_large init --root <ルート> --example research
python3 -m agent_large run --root <ルート> --once --dry-run
python3 -m agent_large run --root <ルート> --once        # 単発。常駐しない
python3 -m agent_large status --root <ルート> --json     # 読取専用
python3 -m agent_large migrate --root <ルート>           # 旧台帳の明示移行
```

- `doctor` は依存・設定の有無・利用可能な機能（ローカルコア／YAML設定／
  外部スキル）と未設定の理由を返し、ルートへ書き込まない。外部スキルは
  無害な内蔵サンプルを実運用と同じ条件で隔離実行して実測する。
- `init` は既存の設定・目標・入力・台帳を保持する。設定が不正なら
  汎用設定で上書き・継続せず終了コード2。
- `run --once` は1回の起動で上限（`--max-steps`・時間）まで処理して終了する。
  定期実行はユーザーが明示的に有効化したスケジューラーから同じコマンドを
  呼ぶ。解除はスケジューラー側の登録削除。導入だけでは常駐しない。
- 終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
  2=入力・設定不正、3=停止中または照合が必要で進めない。
- 停止: `<ルート>/private/disabled.json` に
  `{"all": true, "domains": [], "reason": "..."}`（分野単位は domains）。
  壊れた停止情報では自動再開せず、朝報先頭に理由を出す。
- 照合待ち（成否不明）では再実行しない。成果物が期待と一致すれば照合で
  確定し、成果物が無ければ未適用確定として1回だけ再試行する。
  成果物が期待と違う場合は人の照合を待つ（終了コード3）。
- 移行は明示コマンドだけ。SQLiteバックアップ機能で整合コピーを作ってから
  追加テーブル・索引を入れ、件数・結果・イベント連鎖を照合する。2回目は
  変更なし。旧 `intent`/`unknown` は照合待ち、旧 `done` は証拠を再検証
  できなければ「旧版・未再検証」。失敗時は別パスへ復元して検証し、
  既存ファイルを上書きしない。
- 既存環境シャドウ比較（`python3 -m agent_large.prodshadow cycle --ops <既存ルート>`）
  は参照実装 `queue-advance.py`・キューを処理前に確認し、不足なら対応方法を
  示して終了コード2（複製後に失敗しない）。新規導入の確認は固定入力と
  既知の期待値の `python3 -m agent_large.prodshadow demo --state <出力先>`。

## テスト全実行

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -t .
```

## 公開前の確認（公開自体は本手順の範囲外）

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -c "from agent_large.publish import scan_tree; print(scan_tree('.').summary())"
```

- 走査は既定設定（許可リストなし）で `leaks=0` を期待する。
- `.gitignore` とクリーン抽出の除外条件は `agent_large/publish/excludes.py` が唯一の正本。
  変更したら `python3 -m agent_large.publish.excludes --write .gitignore` で再生成する。

## 安全ゲート（不変）

課金・公開・削除・外部送信・force push・提出は、いずれも別途のユーザー承認ゲートを通す。
公開走査は `publish/`。公開・push は本リポジトリの手順に含まない。
