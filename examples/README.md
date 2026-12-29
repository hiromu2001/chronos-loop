# 設定例とクイックスタート

実値や個人情報は含みません（すべて架空）。

| ファイル | 内容 |
|---|---|
| `../config/domains.example.json` | 7 分野（research / study / routine / schedule / dev / hobby / career）の汎用設定例 |
| `work-queue.example.md` | 作業キューの架空例（一覧画面・計測の入力） |
| `observations.example.json` | 7 分野それぞれの架空の観測入力 |
| `gate-requests.example.json` | 安全ゲートの架空の要求と期待判定（ALLOW / HOLD / HARD_DENY） |
| `quickstart.py` / `quickstart.sh` | 上記だけで一通り動かす手順 |

## クイックスタート（実データなし・外部送信なし）

リポジトリのルートで:

```sh
sh examples/quickstart.sh                 # 生成物は ./quickstart-out/（.gitignore 済み）
sh examples/quickstart.sh --out /tmp/out  # 出力先を変える
```

動作環境は [agent_large/docs/REQUIREMENTS.md](../agent_large/docs/REQUIREMENTS.md)。
次の4段を実行し、期待と違う結果があれば終了コード 1 になります。

1. 設定例を 7 分野のアダプタへ渡し、架空の観測から提案を出す
2. 安全ゲートに架空の要求を通し、期待判定と照合する
3. 二相ランナーで、外部効果が承認トークンなしでは実行されないことを確かめる
4. 作業キュー例から一覧画面（HTML/JSON）・朝夜ダイジェストを作り、計測スナップショットを 1 回記録する

## 自分の設定にする
1. `cp config/domains.example.json config/domains.local.json`
2. `domains.local.json` の `thresholds` を自分の値に編集する（`*.local.json` は `.gitignore` 済みで公開されません）。
3. 分野ごとの `thresholds` をアダプタ設定として渡します。分野の id は 7 つとも
   アダプタの `domain_id` と同じなので、絞り込みや読み替えは要りません。

設定は共通ローダーで一度読み、検証してからアダプタへ渡します。
未知の分野・別名正規化後の重複・使われない閾値・範囲外の値は拒否され、
設定不正時に汎用設定で継続しません。

```python
from agent_large.domains import load_domain_config

cfg = load_domain_config("config/domains.local.json")
adapters = cfg.adapters()          # id -> thresholds を反映済み
label = cfg.label("study")         # 表示ラベル（UIにも反映される）
```

閾値キーは各アダプタが実際に参照するものだけが許可されます
（正本は `agent_large/domains/config_loader.py` の `THRESHOLD_SPECS`）。
`dev` アダプタは閾値を参照しないため、旧例の `notify_threshold` / `budget`
は例から外しました。既存設定に残っている場合はローダーが削除を案内します。
旧い個人開発分野の id は後方互換の別名として受け付けるだけで、正規の id は `dev` です。
分野設定と目標登録は別操作です。目標は作業ルートの `private/goals.json` に置き、
登録済みハンドラ（`experiment_compare` / `user_review`）だけが実行されます。

## 安全ゲートに非公開のタグ別名を足す
旧名・別名のデータ分類タグは公開リポジトリに書かず、非公開設定から注入します。

```python
from agent_large.safety import GateConfig, classify

cfg = GateConfig(tag_aliases={"<自分の旧名>": "sensitive_row"})   # 別名 -> 正規分類
classify({"action": "upload", "data_tags": ["<自分の旧名>"], "destination": "external"}, cfg)
```

分野アダプタには `config` の `gate` キー（`{"tag_aliases": {...}, "proper_nouns": [...]}`）で渡せます。

## 分野の追加・改名
- 表示名だけ変える: JSON の `label` を編集（ローカルCLIの一覧画面・朝報へ反映されます。コード変更は不要）。
- id を改名する: `adapters.py` の `domain_id`、`ui/dashboard.py` の `DOMAINS`、`ui/live.py` の
  `_DOMAIN_KEYWORDS`、`contracts/generate_v2.py` の `DOMAINS` を同じ id に揃え、`tests/` の該当箇所を更新して
  `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -t .` で確認します。
- 追加: `DomainAdapter` を継承したクラスを `adapters.py` に作り、上記の一覧に id を足します。
  キーワードは汎用語のみにし、個人の固有名・実数値は設定ファイル（git 管理外）に置いてください。
