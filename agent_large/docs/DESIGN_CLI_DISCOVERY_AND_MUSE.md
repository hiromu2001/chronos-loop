# 設計書: 既存CLIの検出と Muse の選択 🛠️

**最初にお知らせ:** 設計書を `agent_large/docs/DESIGN_CLI_DISCOVERY_AND_MUSE.md` に保存しようとしましたが、ファイル書き込みの権限が通りませんでした。返信前チェックの lint もコマンド実行の権限で止まり、実行できていません。なので本文はこのチャットに全文を貼ります。コード（adapters / profile / selection / workflow / model_setup.py）は読んだうえで書いていて、実装はしていません。

---

## 0. 方針（要望と既存仕様の両立）

一言でいうと、**本人の許可を段階ごとに1つずつもらう仕組み**です。許可を記録できるのはホスト（Muse）が組み立てる argv だけで、stdin JSON に「承認済み」と書いてあっても無視します。

| 段階 | 許可名 | できること |
|---|---|---|
| 0 | なし（既定） | 何も調べない |
| 1 | `local_probe` | 本人が選んだ系統の既知の実行ファイル名を、PATH 上で stat するだけ。**起動はしない** |
| 2 | `auth_check` | アダプターが決めた読み取り専用の状態確認だけ起動する。**ログインはしない** |
| 3 | `send` | 外部AIへプロンプトを送ってよい |

- **要望1（既存CLI）:** 見つかっても `detected` で止めます。使えるのは、課金区分を本人が申告し、状態確認と送信許可がそろってからです。
- **要望2（Muse）:** 初回の選択肢・推奨・保存・実行計画で、Muse をほかの候補と同じ立場で扱います。実行の返り値は `pending_host` のまま残し、保留記録の永続化と引き渡し情報（handoff）で使い勝手を上げます。

## 1. 変更するファイル

| ファイル | 内容 |
|---|---|
| `airoute/discovery.py`（新規） | 既知CLIの一覧 `KNOWN_CLIS`、安全なPATH解決、存在確認 |
| `airoute/consent.py`（新規） | 許可の付与・失効・照会（VM内ファイルだけで管理） |
| `airoute/adapters.py` | 状態名を追加。`AdapterEntry` に `family` / `executables` / `status_probe` を追加 |
| `airoute/profile.py` | `muse` ブロックの追加、`same_model` の修正、Store に discovery / consent / pending の保存口、export/import の除外 |
| `airoute/selection.py` | Muse を推奨対象に入れる条件、Muse の思考量の既定を null に |
| `airoute/workflow.py` | `pending_store` の注入、`handoff`、送信許可ゲート、blocked→Muse の扱い |
| `scripts/model_setup.py` | 操作 `detect` / `consent` を追加、argv `--host-consent`、`show.choices`、plan / run-stage / resume の変更 |
| `local_loop.py`（doctor） | **検出はしない**と明記し、表示に `not_run_by_doctor` を出すだけ |
| README / INSTALL_FOR_MUSE / AGENTS.md | 会話例・状態一覧・「既存CLIがある場合」の節 |
| `tests/test_model_discovery.py`（新規）＋既存2ファイル | §8 |

## 2. データ構造

**既知CLIの一覧（コード内の定数）**
```python
@dataclass(frozen=True)
class KnownCli:
    adapter_id: str              # AdapterRegistry のID
    family: str                  # chatgpt / claude / google / other
    executables: tuple[str, ...] # 実行ファイル名だけ（パスは持たない）
    label: str
KNOWN_CLIS: dict[str, KnownCli]
```
一覧にない名前は探しません。PATH 全体を列挙することもしません。

**プロファイルへの追加**（schema_version は 1 のまま、任意フィールドとして追加）
```jsonc
"muse": {"enabled": true, "identity": null},   // identity は独立レビュー判定に使う実体モデル名（任意）
"connections": {"codex": {"adapter":"codex","billing":null,"origin":"detected"}}  // origin は manual / detected、表示用のみ
```
- `_TOP_FIELDS` に `muse`、`_CONNECTION_FIELDS` に `origin` を足します。`muse_only=true` のときは `muse.enabled=true` に揃えます。
- パス・バージョン・認証状態はプロファイルに入れません（既存の禁止規則をそのまま使います）。
- 旧版の検証器は知らないフィールドを拒否するので、旧版へ import すると失敗します。README に1行書いておきます。

**VM内の状態ファイル**（`private/ai/<scope>/`、権限0600、export しない、import 時に削除）
- `discovery.local.json`：`entries.<adapter> = {state, family, realpath, location_kind, size, mtime_ns, sha256, reason_code}` と、使った許可の `consent_id`
- `consent.local.json`：`grants[] = {id, kind, targets, granted_at, expires_at, profile_revision, used}`
- `pending.local.json`：`requests.<req_id> = {job_id, stage_id, role, revision, input_digest, prompt_digest, desired_target, effort, state, created_at, expires_at}`。**プロンプト本文は保存しません**

**状態名の追加:** `not_probed` / `detected` / `not_found` / `untrusted_location` / `changed`
**理由コードの追加:** `not_selected` / `probe_not_approved` / `auth_check_not_approved` / `send_not_approved` / `binary_changed` / `request_expired`

## 3. 許可の扱い

- 許可を付与できる経路は `consent --host-consent local_probe:chatgpt,claude` のような **argv だけ**です。stdin の自己申告は、今の `_strip_self_declared` でこれまでどおり捨てます。理由は、stdin には貼り付け文が混ざることがあり、argv は Muse が本人の発言を受けて自分で組み立てる値だからです。
- 取り消しは stdin の `{"revoke":[id]}` でも受け付けます（安全側の操作なので）。
- 失効の条件
  - `local_probe`：1回使ったら終わり、15分で期限切れ
  - `auth_check`：その接続の adapter / billing の変更、`changed` の検知、import、取り消し
  - `send`：上の条件に加えて `allow_metered` の変更
- 「お任せ」「いい感じに」は `local_probe` に含めません（「お任せ＝選定だけの委任」という既存ルールに合わせます）。

## 4. 検出の手順

### 4.1 許可をもらう前
- show / preview / recommend / apply / plan / doctor / setup_muse.py は **`which` も `stat` も呼びません**。
- `show` が返すのは「検出できること」だけです。
  `detection: {state:"not_probed", selected_families:[…], needs_consent:"local_probe", question:"…（起動・ログイン・通信はしないよ）"}`
- 系統が1つも選ばれていなければ `nothing_selected` を返し、質問もしません。

### 4.2 許可をもらった後：`detect`（段階1）
1. 有効な `local_probe` 許可がなければ、exit 3 `probe_not_approved` で止めます。
2. 調べる対象は「許可 ∩ 本人が選んだもの ∩ KNOWN_CLIS」だけです。選ばれていないものは**調べず**、一覧（通常出力）にも保存にも載せません。
3. 安全なPATHを作ります。絶対パスで実在し、作業ルートの外にあり、誰でも書き込めるディレクトリではないものだけ残します。`.`・空要素・相対パスは捨てます。そのうえで `shutil.which(name, path=…)` を呼びます。
4. realpath を確認し、所有者が root か本人でない／誰でも書き込める／通常ファイルでない／実行権がない場合は `untrusted_location` にします。
5. size・mtime・sha256 を記録します（ハッシュは64MBまで。超えたら size と mtime だけ）。**起動はしません**（`--version` も呼びません。自動更新やテレメトリ送信を避けるため）。
6. アダプターが登録されていないCLIは `unsupported`（見つかったけど未対応）とします。
7. 結果をアトミックに保存し、許可を `used` にします。出力の場所は `~` に置き換えた表示用だけで、フルパスは出しません。
8. プロファイルは書き換えません。Muse が「使う？ 課金はサブスク内だけ？ モデル名は分かる？」と聞き、本人の答えを受けて `apply` します。**課金区分とモデル名は推測しません**。`billing:null` なら実行は保留です。

### 4.3 `verify`（段階2）
- `auth_check` 許可がなければ `auth_check_not_approved` とし、何も起動しません。
- 許可があるときは、アダプターの `status_probe`（読み取り専用）を **記録済みの realpath で** 起動します。PATH は引き直しません。
- 起動の前に size / mtime / sha を照合し直します。違っていたら `changed` にして許可を失効させ、もう一度 detect するよう案内します。
- 未ログインなら `needs_auth`。本人が自分で打つコマンドを表示するだけで、**ログイン用のコマンドは起動しません**。

### 4.4 実行時のゲート（`workflow._try_candidate` の判定順）
1. disabled → unavailable（代替してよい）
2. 課金でブロック → blocked
3. runtime が ready でない
4. **`send` 許可なし → `blocked send_not_approved`。fallback 経由でもほかの外部AIへは送らない**
5. 実行ファイルの同一性が合わない → `unavailable binary_changed`（まだ送っていないので代替してよい）
6. 実行器を呼ぶ（既存の sent / unknown の分類をそのまま使う）

ゲートは workflow 側に置きます。入口（model_setup.py）がどこであっても効かせるためです。

## 5. Muse を一級候補にする

### 5.1 初回の選択肢（UX）
`show` が `choices` を返し、先頭は必ず Muse にします。
```jsonc
{"id":"@muse","kind":"host","label":"Muse（このアシスタント自身）","status":"ready_host","needs_connection":false,"extra_cost":"none"}
```
そのあとに chatgpt / claude / google / other / later が並びます。detect 済みなら、family の status を `detected` / `not_found` に差し替えます。
- 「Museだけ」→ `muse_only=true`
- 「Muse＋外部」→ `muse.enabled=true` と、外部系統の下書き

会話例:
> **Muse** 使いたいAIを選んでね。Muse（私がそのまま担当・追加接続なし）、ChatGPT系、Claude系、Google系、その他、あとで。
> **ユーザー** Museと、ChatGPT。codex入ってるはず。
> **Muse** codexがあるか確認していい？起動・ログイン・通信はしないで、置き場所を見るだけだよ。

### 5.2 推奨
- `muse.enabled` か `muse_only` のときだけ、`@muse` を推奨対象に入れます（課金の判定は通しません）。
- 並び順
  - `custom`：custom_order どおり
  - `economy`：Muse が先頭
  - `quality` / `balanced` / `speed`：外部候補の後ろ
  - 外部候補がなければ：全工程 Muse（今の muse_only 分岐を一般化）
- Muse の思考量の既定は **null（指定なし）** です。ホストの思考量はこの仕組みから操作できないので、指定されたら目安として渡すだけにします。
- 推奨候補がないときは `offer_enable_muse` を出します。`on_unavailable="muse"` は提案だけにして、自動では設定しません。

### 5.3 `same_model` の修正（今のコードの不具合）
今は「@muse と外部候補」を常に False（別モデル）と判定しています。でも Muse の実体が Claude で、外部にも Claude があると同じモデルなので、ここは誤判定です。修正後は次のとおりです。
- identity が未設定 → **None（不明）**
- identity が設定済み → 候補の model / aliases と一致すれば True、しなければ False

`require_distinct_reviewer=false`（既定）なら動作は変わりません。

### 5.4 実行：`pending_host` は残して、引き渡しを改善
**held / pending_host / exit 3 は変えません。** 入口のスクリプトは Muse の作業を完了できないので、保留を成功と報告しない既存の約束を守ります。そのうえで次の4点を改善します。
1. **保留記録の永続化:** `pending.local.json` に残すので、`resume` は request_id と回答だけで再開できます。今の「プロンプトを再送して依頼を作り直す」回避策も互換のため受け付けます。期限は24h で、受け取った結果の二重受け取りはプロセスをまたいでも防げます。
2. **`handoff`:** 次の情報を返します。
   `{kind:"host", request_id, role, effort, effort_is_advisory:true, prompt_digest, expires_at, complete_with:"resume"}`
   `next_actions:["muse_performs_stage_now","resume_with_request_id_and_answer"]`
   AGENTS.md には「@muse の pending_host は待ちではなく、自分が今その工程をやる合図」と書きます。
3. **`plan`:** 工程ごとに `executor_kind: host|external` を返します。全工程が Muse か ready 済みの外部なら **exit 0 `plan_ready`**。今の「全部 Muse なら held」はやめます。
4. **代替先としての Muse:** `on_unavailable="muse"` の工程に限り、`blocked`（課金・送信未許可）からも Muse へ回します。Muse は外部送信も課金もしないからです。`unknown_result` はこれまでどおりどこにも回しません。

### 5.5 保存と export / import
- 「Museだけ」なら、全工程 `@muse`・effort null・manual で保存します。手動で固定した工程は再提案しません（既存どおり）。
- export では `muse` ブロックを持ち出し、状態ファイル4つは持ち出しません。
- import では4ファイルを削除し、`origin=detected` の接続は `not_probed` として扱います。

## 6. 状態遷移

**外部接続**
```
未選択 →(本人が選択) not_probed →(local_probe+detect)
  ├ not_found → prepare(計画表示) → 本人が自分で導入 → 再detect
  ├ untrusted_location / unsupported（終点）
  └ detected →(本人: 採用・課金区分・モデル名) unverified →(auth_check+verify)
        ├ needs_auth →(本人がログイン) 再verify
        ├ unsupported / limited
        └ ready →(send許可がない) blocked send_not_approved
                →(sha不一致) changed → 再detect
                → 実行(ok / unknown_result)
import・adapter/billing変更 → 許可が失効、runtime は unverified へ
```
**Muse**
```
未選択 →(選択) ready_host → run-stage: held pending_host(handoff, pending保存)
  ├ resume(request_id, answer) → ok(actual=@muse)
  ├ 同じ request_id で再度 → duplicate_result
  ├ job/stage/digest不一致 → request_mismatch（消費しない）
  └ 24h経過 → request_expired（run-stage で再発行）
```

## 7. 安全条件（実装で守ること）
1. 許可なしで PATH を読む・stat する・起動する経路を1つも作らない（doctor・setup を含む）
2. 調べる対象は「選択 ∩ 許可 ∩ KNOWN_CLIS」だけ
3. 検出では起動しない。起動は段階2以降に限り、記録済みの realpath を使い、同一性を照合し直す
4. login / install / update のコマンドは起動しない（表示だけ）
5. 許可は argv から付与するだけ。stdin / import / export では許可が生まれず、運ばれもしない
6. 課金区分・モデル名を推測しない
7. `send` 許可のない外部へは、代替経由でも送らない
8. パス・ハッシュ・認証状態は profile にも export にも入れない。stdout にフルパスを出さない
9. 作業ルート配下・`.`・誰でも書き込めるディレクトリの同名ファイルは採用しない（PATH 乗っ取り対策）
10. Muse の保留は exit 3。exit 0 は resume が完了したときだけ
11. `unknown_result` は外部にも Muse にも代替・再送しない

## 8. 受け入れテスト
偽CLIは「起動されると印ファイルを作る」スクリプトにします。印ファイルがなければ、起動されていない証拠になります。

**検出**
- T1 許可なしの show / preview / recommend / plan / doctor / setup で、which・stat の呼び出しが0回
- T2 許可なしの detect が exit 3 `probe_not_approved` になり、ファイルを作らない
- T3 stdin に `approved` / `consent` を入れても無効
- T4 許可後の detect で `detected` になり、印ファイルは作られない
- T5 選んでいない系統は stat されず、通常出力・保存状態のどちらにも出ない
  （**原設計からの変更**：原設計は「`not_selected` として一覧に出す」でした。Astra再レビューT5の指摘で、選んでいない系統の存在を出力や保存に残さない方針（情報最小化・探索しない）に変えています）
- T6 local_probe は1回使ったら失効、15分を過ぎても失効
- T7 作業ルート配下・`.`・誰でも書き込める場所の偽CLIは採用しない
- T8 一覧にないアダプターは `unsupported` で、PATH を見ない
- T9 detect の後も profile が変わらない。apply した後の profile にパス・sha がない
- T10 stdout にフルパスが出ない

**状態確認と実行**
- T11 auth_check 許可なしでは verify_fn が呼ばれない
- T12 偽CLIを書き換えると `changed` になり、許可が失効し、起動0回
- T13 ready でも send 許可がなければ blocked になり、fallback 先も呼ばれない。`on_unavailable=muse` のときだけ pending_host になる
- T14 billing が null の detected は推奨に出ず、実行すると `billing_unknown`
- T15 import で状態ファイル4つが消え、detected は not_probed に戻る。export に状態ファイルの中身や許可系のキーがない

**Muse**
- T16 `choices[0]` が `@muse` / `ready_host` / `needs_connection:false`
- T17 Muse だけで外部候補がないとき、推奨は全工程 `@muse`・effort null・provisional
- T18 economy では Muse が先頭、balanced では後ろ。手動固定は変わらない
- T19 muse が無効なら、custom_order に書いてあっても推奨に出ない
- T20 same_model が None / True / False を返し分け、独立レビュー必須のときは保留になる
- T21 全工程 Muse の plan が exit 0 `plan_ready`、外部が未確認なら held
- T22 run-stage が exit 3 と handoff を返し、pending ファイルにプロンプト本文がない
- T23 別プロセスで `resume{request_id, answer}` が exit 0、2回目は duplicate、job 違いは mismatch で消費しない
- T24 既存の test_02（プロンプト再送方式）が通り、`muse` のない旧 profile を読める

**全体**
- T25 既存テストが全件緑、公開抽出に状態ファイルが入らない

## 9. 実装の順番
① profile（T15〜T20, T24）→ ② consent / discovery / detect（T1〜T10）→ ③ workflow のゲートと handoff（T11〜T14, T21〜T23）→ ④ ドキュメント（T25）

## 10. 決めておきたいこと
- 期限15分と24h は仮の値です
- sha の上限64MB を超えたときに弱い照合（size と mtime だけ）を許すか
- KNOWN_CLIS の実行ファイル名は、実機で確認してから確定する（架空の名前は入れない）
- `muse.identity` に本人の確認を必須にするか（この設計では必須にしています）

---

💡 **推奨とその理由:** Muse の実行で `pending_host` を成功扱い（exit 0）に変える案も考えましたが、「保留を成功と報告しない」既存の約束を崩すのでやめました。代わりに、保留記録の永続化と handoff、plan を `plan_ready` にする変更で、実際に困っている「resume にプロンプトの再送が必要」「plan が保留になる」を解消します。もう1つ、Muse と外部Claude の同一判定の誤り（5.3）は今のコードにある不具合なので、この設計と一緒に直すのがおすすめです。

⏭️
- ❓ **設計書の保存先:** 案は (A) リポジトリの `agent_large/docs/` に置く、(B) 公開候補の外の `agent-sandbox/` 直下に置く、(C) チャットだけにする、の3つです。💡推奨は (B) です。公開側に設計途中の文書を混ぜずに済みます。ファイル書き込みを許可してもらえれば、すぐ保存します。
