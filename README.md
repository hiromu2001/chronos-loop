# Chronos-Loop

**English** · [日本語](README.ja.md)

A local execution ledger for recurring agent work. Give it a set of experiment results: it compares the folds, saves a verification receipt, and writes a morning report. Give it the same input again and it skips the comparison.

![An example with three RMSE folds: compare once, verify the artifact, read the morning report, and rerun with zero new comparisons.](docs/media/research-loop.gif)

The sample's mean RMSE improves from **0.550 to 0.540**, but fold **f2 gets worse**. The report flags that exception for a human rather than quietly promoting the candidate. All numbers above come from the bundled fictional fixture, not a model benchmark.

## Try it in three minutes

**Linux, Git and Python 3.10+.** No API key, model download or package install. The demo runs locally after cloning. Start in a parent directory where you want a new checkout:

```sh
git clone https://github.com/hiromu2001/chronos-loop.git
cd chronos-loop
RUN_ROOT="$(mktemp -d)"
python3 -B -m agent_large init --root "$RUN_ROOT" --example research
python3 -B -m agent_large run --root "$RUN_ROOT" --once --dry-run
python3 -B -m agent_large run --root "$RUN_ROOT" --once
cat "$RUN_ROOT/private/reports/digest-morning.md"
python3 -B -m agent_large run --root "$RUN_ROOT" --once
```

The first run prints `executed=1`. The second prints `executed=0` and `already_done`. Both show one pending human question. The digest is in Japanese; its conclusion in English is: *the candidate wins two of three folds, but f2's RMSE rises by 0.010*. An unchanged rerun neither schedules training nor makes a submission.
- `init` は `<ルート>/config/domains.local.json`、`private/goals.json`、
  `private/inbox/`、`private/ledger.sqlite` を準備し、既存の設定とデータを保持します。
- 成果物は `private/artifacts/`、一覧画面と朝夜報は `private/reports/` に出ます。
- 終了コード: 0=正常・変化なし・通常の承認待ち、1=実行/検証の失敗、
  2=入力・設定不正、3=停止中または照合が必要で進めない。
  複数理由が併存する場合の優先順は `3 > 2 > 1 > 0`（個別の理由は結果JSONの
  `exit_reasons` に残ります）。
- 定期実行は、ユーザーが明示的に有効化したスケジューラーから同じ
  `run --once` を呼ぶ形です。導入しただけでは常駐しません。
- 旧台帳の移行は明示コマンドだけです（閲覧・実行では自動移行しません）:
  `python3 -m agent_large migrate --root <ルート>`（バックアップ付き・冪等）
- 確認依頼（`user_review`）の `depends_on` には複数の比較工程を指定できます
  （fan-in）。依頼は全親が現在の版で完了・有効なときに1件だけ作り、片方だけ
  完了なら作りません。再実行しても増えず、依頼には全親のタスクID・入力版を
  記録します。生成後に親のいずれかが無効になった依頼は、親が有効に戻るまで
  「現在要求中」（`waiting_for_user`）に数えません。親が無効な子の過去の結果も
  現行成果（朝報の成果欄・`night_results`）には出さず、理由つきで
  「現行成果ではない以前の結果」として分けます。
- 目標設定から確認工程を外しても、台帳の依頼・回答は削除しません。外した
  工程の依頼は `retired` として `status` の `non_current_requests` に残り、
  `waiting_for_user` や朝報の「確認してほしいこと」には出ません。同じ工程を
  同じ質問・同じ親集合で再追加すると、未回答なら同じ依頼が復帰し、回答済み
  なら再質問しません。質問か親集合を変えると新規の依頼として扱います。
  目標設定の工程に紐づかない手動作成の依頼はこの扱いの対象外で、常に現在の
  要判断として数えます。
- `question` は省略すると既定文言を使います。指定する場合は空白だけでない
  文字列でなければならず、違反（null・配列・数値など）はどの工程も実行する
  前に構造化JSONエラー・終了コード2で拒否します（部分実行しません）。
- `expected_fold_ids` は集合として扱い、並び順だけの変更では再計算も照合待ち
  も発生しません。修正前の検証票は、並び順のみの違いだと証明できる場合だけ
  新しい識別へ移行します。

### Follow the evidence

| Look under `$RUN_ROOT/` | What to inspect |
| --- | --- |
| `private/inbox/exp-001.json` | Baseline and candidate scores for each fold: the input, not a training job. |
| `private/artifacts/` | The comparison JSON and a task-specific verification receipt tied to the input version and artifact digest. |
| `private/ledger.sqlite` | Task and execution history retained between CLI processes. |
| `private/reports/` | A local HTML dashboard and the morning/evening Markdown reports. Nothing is sent. |

For integration, add `--json` to `run` or `status`. Exit codes are **0** normal (including routine human review), **1** execution/verification failure, **2** invalid input/configuration and **3** stopped or needs reconciliation. When multiple reasons apply the order is 3, 2, 1, 0; the JSON lists the individual reasons.

## What the public version does and does not do

- **Local first.** The research example compares existing scores. It does not train models, submit to Kaggle, publish results, send notifications or call a paid provider. Nothing becomes a resident service on install; scheduling is opt-in.
- **Execution is separate from model selection.** Profiles can describe different agents for design, implementation and review. Saving a profile does not authorize an external call. External execution and formal shadow measurement remain held in this release; no live external model adapter is verified. Host-assigned stages return `pending_host` for the host to handle.
- **A backup is not an execution permit.** Restored ledgers are for inspection, not resuming side effects. Old completions do not gain proof retroactively. See the [operating notes](agent_large/docs/OPERATIONS.md).
- **Scope.** Start with one local experiment. Validate dependencies and report freshness against your own acceptance tests before relying on unattended workflows with multiple steps or goals. Windows is unsupported and macOS is unverified. See [requirements](agent_large/docs/REQUIREMENTS.md).

## Where to go next

- [Examples](examples/README.md) and [the Japanese guide](README.ja.md): configure domain thresholds, goals and inputs.
- [Architecture](agent_large/docs/ARCHITECTURE.md): execution ownership, verification, memory and the seven-stage loop. The [kernel](agent_large/kernel/) owns the ledger; the [verification layer](agent_large/verify/) checks evidence.
- [Muse installation guide](INSTALL_FOR_MUSE.md): optional host-assisted setup, separate from trying the local demo.
- [MIT license](LICENSE).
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

導入が終わったら、Museが会話で「使いたいAI」を聞きます。**Muse自身も
ほかの候補と同じ立場の選択肢**で、先頭に「Muse（このアシスタント自身・
追加接続なし・追加費用なし）」が出ます。**本体の導入と、外部AIへの接続は
別**です。設定を保存しただけでは外部AIは呼び出されません。モデル名を
知らなくても、サービス名だけの申告から下書きを残して後で続けられます。

> **Muse**　使いたいAIを選んでね。Muse（私がそのまま担当・追加接続
> なし）、ChatGPT系、Claude系、Google系、その他、あとで。複数選べるよ。
> **ユーザー**　Museと、ChatGPT。codex入ってるはず。
> **Muse**　codexがあるか確認していい？起動・ログイン・通信はしないで、
> 置き場所を見るだけだよ。
> **ユーザー**　いいよ。
> **Muse**　あったよ。使う？課金はサブスク内だけ？モデル名は分かる？
> 分からなければ推測しないで、保留のまま保存するね。

| 工程 | 選択方法 | 担当 | 思考量 | 利用できないとき |
|---|---|---|---|---|
| 設計 | Muse推奨を採用 | A | 高 | 本人に確認 |
| 実装 | 手動固定 | B | 標準 | 待機 |
| レビュー | 手動固定 | A | 高 | 本人に確認 |

- 工程は設計・実装・レビューの3つが基本で、工程ごとに別のAIを併用できます。
  Muse自身も担当に選べます。「全部自分で」「Museのおすすめ」
  「一部だけ固定」から選べ、手動固定した工程は再提案で上書きされません。
  推奨でも Muse は一級候補です（節約優先では先頭、その他では外部候補の
  後ろ）。Muse担当の思考量は「指定なし」が既定で、目安として渡すだけです。
  全工程 Muse（または確認済みの外部担当）なら実行計画は `plan_ready`
  になり、Muse担当の工程は実行時に `pending_host` として返ります。
  これは待ちではなく「Museが今その工程を自分でやる合図」で、終わったら
  request_id と回答だけで再開できます（保留記録にプロンプト本文は
  保存しません。期限24時間）。
- 「お任せ」は候補からの選定の委任です。契約調査・インストール・外部送信・
  追加課金・権限変更の許可は含みません。従量課金は初期オフで、
  課金区分が不明な接続は実行保留です。
- 接続の準備は、選んだ接続だけを対象に「必要なCLI・入手元・変更内容・
  通信先・費用の可能性」を提示し、本人の許可の範囲だけ進めます。
  認証は本人が行います。接続・モデル・思考量・課金経路は個別に確認し、
  未確認のものは `unverified`（保存済み・接続未確認）として保留します。

### VMに最初からCLIが入っている場合（段階制の許可）

勝手に調べたり、ログインしたり、課金したり、送信したりはしません。
許可は段階ごとに本人が出します。

| 段階 | 許可 | できること |
|---|---|---|
| 1 | `local_probe` | 選んだ系統の既知CLI（codex / claude / gemini / agy）が置いてあるか見るだけ。起動・ログイン・通信なし。1回限り・15分 |
| 2 | `auth_check` | アダプターの読み取り専用の状態確認だけ。ログインは本人が自分で行う |
| 3 | `send` | 外部AIへプロンプトを送る |

- 選んでいない系統は調べません（未選択探索の禁止）。作業ルート配下や
  誰でも書き込める場所の同名ファイルは採用しません。
- 見つかっても `detected`（アダプター未登録なら「見つかったけど未対応」
  の `unsupported`）で止まります。課金区分とモデル名は推測せず、本人の
  申告と状態確認と送信許可がそろうまで実行は保留です。
- 実行ファイルが検出時と変わっていたら `changed` として許可を失効させ、
  再検出を案内します。設定（adapter・課金区分・従量課金許可）の変更や
  import でも許可と確認状態は失効します。
- `doctor` と本体導入は検出をしません（`not_run_by_doctor`）。
- 設定はユーザー専用の `private/ai/<scope>/profile.local.json` に保存され、
  公開されません。検出結果・許可・保留記録も同じ場所のVM内ファイル
  （0600）だけに置きます。書き出し（export）では認証情報・確認済み状態・
  許可・検出結果・保留記録を含めず、取り込み（import）後は従量課金が
  無効に戻り、VM内状態は削除されて再確認が必要です。なお `muse` や
  接続の `origin` を含む新しい設定を旧版へ import すると、旧版は未知
  フィールドとして拒否します。
- 「次の案件だけレビューをCに」のような今回限りの変更は、そのジョブに
  だけ紐付き、通常設定は変わりません。

Museが会話から呼ぶ入口は `scripts/model_setup.py` です（ユーザーにCLI操作は
要求しません）。標準入力のJSONを受け、標準出力にJSONを1件返します。

```sh
python3 scripts/model_setup.py <show|preview|recommend|apply|prepare|verify|plan|run-stage|resume|export|import|detect|consent> --json --root . --scope default [--host-consent local_probe:chatgpt]
```

許可を付与できるのは、Museが本人の発言を受けて付ける `--host-consent`
（argv）だけです。入力JSONに「承認済み」と書いてあっても効力はありません。

終了コードは成功0／内部失敗1／入力不正2／保留3／版競合4です。保留は成功と
区別します。`prepare` は計画表示のみで通信・導入をせず、`verify` は
登録済みアダプターが無ければ `unverified` として保留します。入力JSONの
自己申告（承認済み・確認済み等）で外部実行は有効化されません。

**対応状況**: 現時点で実機確認済みの外部接続はありません。接続アダプターは
未登録が既定で、外部担当の工程は保留（`unverified` 等）、Muse担当の工程は
ホスト連携待ち（`pending_host`）として保留します。モデル選択・推奨・保存・
工程の振り分けは、偽の実行器による模擬試験のみで確認しています。
未対応の接続を対応済みとは書きません。

### Python API の返却値の契約（回答本文の受け取り方）

`StageWorkflow.run_pipeline` / `resume_host_result`（`agent_large/airoute/workflow.py`）
の戻り値は、回答本文について次の契約を持ちます。

- 回答本文は、**resume 時（`resume_host_result` の戻り値）または新規実行で完了した
  時**に受け取ります。このとき `answer` は文字列、`answer_available=True` です。
- **完了済み工程の再利用時（`reason_code="reused_completed"`）は、本文を再取得
  できません。** 該当する工程結果と、最終工程が再利用だった `run_pipeline` の
  最上位は `answer=None`、`answer_available=False` となり、`answer_ref` に
  非機密な参照ID（完了記録ID `cmp-<job_id>-<工程>-<連番>`）を返します。
  空文字 `""` は「本文が本当に空だった」場合にだけ使い、再取得不可とは区別します。
  再利用で外部モデルへ再送することはありません。
- 未完了（保留・失敗）の結果も `answer=None`、`answer_available=False`、
  `answer_ref=""` です。
- **監査ログ・完了記録に回答本文は残しません。** `answer_ref` は job_id・工程・
  連番だけから作り、本文や本文のハッシュは含みません。本文が必要な呼び出し側は、
  受け取った時点で自分で保存してください。
