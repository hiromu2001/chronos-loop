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
- 夜間成果として数えるのは、検証済みの証拠・検証日時（時差つき）・成果ID・出所・
  対象の入力版・対象時間帯がそろったものだけ。足りないものは
  `overview.unverified_night_results`（参考情報）に分け、対象時間帯より前の有効な
  成果は `overview.earlier_results`（過去の有効成果）に分けて、その夜の新成果に
  数えない。
- 照合待ち（成果物・検証記録・回答の証拠を再検証できない完了）は、完了・待機中に
  見せない。`overview.status` は `needs_reconcile`、件数と理由は
  `overview.needs_reconcile_items`、`status` の `done`（現在有効な完了）と
  `done_history`（履歴上の完了）は分けて数える。朝夜報・HTML・JSON・`status` は
  同じ判定結果から作る。
- 目標設定から作られた確認依頼は、現行の目標設定に照らして「現在要求中」だけを
  要判断に数える（`dashboard_from_ledger(..., goals=, root=)`）。目標設定を渡さない
  呼出しでは `unclassified_requests` に分ける。要判断カードは質問・対象・判断種別を
  承認が束縛する内容と同じ値で表示する。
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

## 利用可否の記録と再確認（必須モデルの待機）

- 解除時刻は時差つきで記録する。時差のない日時はUTCなどで補完せず解除予定として
  受理しない（`parse_time` は None、`parse_time_strict` は `TimeZoneRequired`）。
  異常に長い延期・記録日時と矛盾する値・解釈不能な値は「未確認」にする。
- 利用枠の記録（ResourcePool）と解除時刻ファイルは、観測日時・出所・版で比べる。
  新しい信頼できる観測を優先し、食い違いを比べられない時は未確認として扱い、
  翌日への延期を確定しない。ファイルを読んだだけでは「利用可能」にしない
  （`limit_observation()["availability"]` は応答成功の記録があるときだけ
  `available_confirmed`）。遅れて届いた古い上限通知は新しい成功を巻き戻さない。
- 必須モデルが使えず保留した作業は、再審バックログに `kind="recheck"` の
  再確認予約を残す（`Router.due_rechecks` / `reevaluate_rechecks`）。予約の保存は
  自動起動の保証ではなく、次回の起動・巡回で期限超過を必ず確認する前提。
- `observe.poller.WatchTarget` は、差分とは別に `max_age_seconds`（最終実測からの
  経過）・`expires_at_fn`（証拠の失効）・`recheck_at_fn`（再確認期限）で
  `stale_observation` / `evidence_expired` / `recheck_due` を発火できる。

## 公開前の履歴検査（署名・メッセージ）

- `publish.scan_git_history` は、公開mainから到達できる全コミットの Author・
  Committer のメールとメッセージを検査する（noreply形式・例示用ドメイン・明示許可
  `allowed_commit_emails` だけ通す）。`scan_signing_identity` は今後の署名設定
  （`user.email`）を検査する。
- `scripts/verify_clean_candidate.py` は上記を不合格条件に含める。履歴は書き換えない。
  本人が公開を明示したコミットだけ `--acknowledge-commit <SHA>` で確認済みとして
  分けて報告できる。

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
  複数理由併存時の優先順は `3 > 2 > 1 > 0`（個別理由は `exit_reasons` に保持）。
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

## 公開版で保留している機能（外部実行・正式シャドウ測定）

- 公開版は、外部AIへ送る実行と、既存環境に対する正式なシャドウ測定
  （副作用の実測）を **コード上で保留** している（`agent_large/safety/exthold.py`）。
  設定・環境変数・引数では解除できない。実行器・外部操作・結果不明の再送・
  外部への送信は、全入口（実行ゲート・ルーター・対話・工程ワークフロー・
  アダプター登録簿・カーネル・`scripts/model_setup.py` の `run-stage` /
  `verify`）で呼出0回のまま `external_execution_held` を返す。
  利用枠の予約・ジャーナル・承認の消費も行わない。
- 試験は試験パッケージ（`tests`）からだけ解除でき、解除を戻した状態の
  証明は `exthold.enforced_for_tests()` と別プロセスで行う。
- 正式シャドウ測定は `formal_shadow_measurement_held` として終了コード非0に
  なる。読取専用の比較（観測）だけは継続する。
- 解除は、残る必須項目（共有枠の多プロセス排他・候補単位の送信直前再確認・
  Muse と外部の共有状態など）を実装して再審査を通した後の別作業とする。
- 事前承認した参照実装のSHAは `--approve-reference-sha256 <SHA256>` で渡す
  （対象は `prodshadow` が読む参照 `queue-advance.py` のバイト列。値は利用者が
  自分で確認した64桁の16進数を指定する）。
- 工程実行の分野停止の対象分野は、信頼できるホストが決めて渡す値だけを使う
  （`scripts/model_setup.py` の `run_operation` の `stop_domain`、CLI の
  `--stop-domain`）。入力JSONの `domain` / `skill` は採用しないため、省略や
  別名の自己申告で分野停止を回避することはできない。ホストが分野を渡さない
  （未指定・空）場合は、固定の既定分野 `model_setup`
  （`DEFAULT_STAGE_STOP_DOMAIN = "model_setup"`、CLIヘルプの既定表示も
  `model_setup`）として扱われ、分野停止の照合はその分野に対して行われる。
  特定の分野で止めたいホストは、その分野を明示して渡す必要がある。

## スキル承認・復元の固定

- スキルの有効化は、個別カードごとの承認（承認トークンのハッシュと承認主体）
  が必須。共通トークンへの代替は無い。`active()` と `rollback()` は内部状態の
  コピーを返す。
- 承認主体の確認はホストの責任である。承認主体の名前は呼出側が渡す文字列で、
  承認トークンのハッシュと一緒に固定されるだけでは、本人が承認したことの
  保証にはならない。本番の承認として使うホストは、`SkillRegistry` の
  `trusted_approvers` に承認主体の集合を指定し、承認者が実際にその主体で
  あることをホスト側で確認する。指定したときは、その集合に無い主体の承認
  （カード発行時の指定・`authorize_card`）を拒否する。指定なし（既定）は
  隔離試験用で、`production_ready` は `False` になり、承認主体は記録用の
  ラベルにとどまる。
- **利用制限（公開版）**: 復元した台帳による実行の再開は、コード上で保留して
  いる（`exthold.RESTORE_RECONCILE_HELD`、`Ledger.reconcile_restore` は
  `restore_reconcile_held` を返して何も書かない）。復元物は未照合・照会専用の
  ままで、新しい実行・完了・証拠仕様の固定はできない。元の台帳も退役させない。
  復元物は、未照合印を確定した作業名のファイルから、上書きなしで最終名へ出す
  （印の前に利用できる名前では現れない）。再開機能の解除は、元台帳の実体と
  IDの独立した固定、退役と登録成功を確認するまで復元先を未照合に保つ手順、
  途中停止後も再開できる切替手順を実装して再審査を通した後の別作業とする。
  復元後に続けたい場合は、元の台帳をそのまま使う。
- **利用制限（旧版の完了の再検証）**: 完了済み・旧版未検証のタスクへは、
  証拠仕様（pin）の新規固定も操作の後付け束縛もできない（Runner 経由も同じ）。
  旧完了の再検証（`reverify_legacy_done`）は、pin が束縛した操作自身の
  confirmed と、試行番号・入力版・仕様ハッシュの一致、pin の固定と操作の確定が
  旧完了の記録（done への遷移）より前であることをイベント鎖で確認できたときだけ
  旗を外す。完了の記録が無い旧台帳など、前後を証明できないものは未検証のまま
  保持する（依存工程は解放されない）。
- 状態出力の公開の移行（旧形式の通常ファイルから版別形式への移行・一部移行）は、
  通常の更新と同じ切替後の失敗処理で行い、`current` が参照中の版は削除しない。
  `remove` 付きの公開が切替後・リンク削除前に止まって残った参照先のない
  リンクは、次回の公開で回収する。
- 状態出力の公開（`dashboard` など）は版ディレクトリ＋ `current` リンクで
  切り替え、強制終了（SIGKILL）でも新旧が混在しない。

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
