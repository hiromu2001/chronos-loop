# 運用手順（担当D追記）

## 実データ一覧画面・朝夜ダイジェスト（UIX-01 実データ接続）

正本 `~/agent-workspace/work-queue.md` を読み取り専用で取り込み、一覧画面
（HTML/JSON）と朝・夜ダイジェストを生成する。送信はしない（本番接続は別判定）。

```sh
cd ~/agent-workspace
python3 -m agent_large.ui.live --date-label "2030-01-15"
# 台帳DBを出典にする場合
python3 -m agent_large.ui.live --ledger-db <ledger.sqlite> --out <出力先>
```

- 出力先の既定は `~/agent-workspace/agent-large-live/`（Public Core の外）。
  実タスク名を含む生成物を `agent_large/` 配下へ出す指定は拒否される。
- 生成物: `dashboard.html` / `dashboard.json` / `digest-morning.md` / `digest-evening.md`
- 承認待ちは `blocked-gate` / `blocked-user-fact`（キュー出典）または
  成否不明効果 `intent`/`unknown`（台帳出典）を1か所へ集約する。
- URL・メール・トークン様式は表示前に伏せ、件数を `source.redactions` に出す。
- 解釈できないキュー行は捨てず `source.warnings` に残す。

## 評価計測（INIT-11 計測開始）

```sh
cd ~/agent-workspace
python3 -m agent_large.metrics.collector            # 1回分を追記
python3 -m agent_large.metrics.collector --ledger-db <ledger.sqlite>
```

- 記録先の既定は `~/agent-workspace/agent-large-live/metrics/snapshots.jsonl`
  （追記のみ・過去行は書き換えない。初回行が基準値）。
- 初回実行時に計測開始（seq=1 が基準値）。催促発言・夜間成果・着手遅延・
  安全系事故件数は実入力が注入されるまで「未測定」（null）で、0と偽らない。
- 催促分類への実会話ログ投入、夜間成果の算入判定は入力注入式
  （`metrics.classify` / `metrics.outcomes` / `metrics.kpi.aggregate_kpi`）。

## 強制終了試験（レビュー §11-5 全6地点）

`tests/agent_large/test_chaos_integration.py` が実子プロセスを SIGKILL する。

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

## テスト全実行

```sh
cd ~/agent-workspace
python3 -m unittest discover -s tests -t .
```

## 安全ゲート（不変）

課金・公開・削除・外部送信・force push・提出は本手順の範囲外で、
いずれも別途のユーザー承認ゲートを通す。公開走査は `publish/`、公開自体は未実施。
