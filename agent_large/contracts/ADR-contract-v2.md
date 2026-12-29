# ADR: 契約v2 への改版 (INIT-00 / INIT-13)

## 背景
再レビュー判定 §5・§7・§11 により、INIT-00 の確定契約として
`contracts/v2/manifest.yaml` (28部品所有権・7分野・run_key / effect_key /
fence / evidence / allow / max_attempts_per_cause 等) と、全部品必須の
契約7ファイル、入力版の統一、状態遷移表の明示データ化が確定した。

## 決定
- 既存の契約v1 (`CONTRACTS.md` / `types.py`) は壊さず残し、v2 は追加として
  `contracts/v2/` に置く。v1 の共通型を使う既存トラックは影響を受けない。
- v2 の正本は `contracts/generate_v2.py` の MANIFEST / COMPONENTS で、
  `manifest.yaml`・機械可読 `manifest.json`・28部品×7ファイル・
  `transitions.json` は生成物とする。手編集はドリフト検査で拒否する。
- 入力版は `contracts/input_version.py` の統一関数1か所で生成する。
  所有者・通知時刻・再試行回数は実行情報へ分離し、仕様変更は
  `spec_hash` で別管理する。旧版ハッシュは書き換えず対応表で結ぶ。
- 状態遷移は既存台帳の工程11状態・操作5状態を継承し、全121組・25組の
  期待結果 (許可27組・7組) を `contracts/transitions.py` と
  `v2/transitions.json` に明示する。追加時はこの ADR 形式で改訂する。
- 所有権検査と統合検査は INIT-13 (`agent_large/integration/`) が持ち、
  契約変更は INIT-00、統合候補の確定は INIT-13 だけが行う (§7-3)。

## 影響
- 全部品が他部品の完成を待たず、契約ファイルとモックで単体開発できる。
- 本番有効化・外部送信は行わない (`production_activation: false`,
  `external_send: false`)。公開は別途ユーザー承認と最終走査が必要。
