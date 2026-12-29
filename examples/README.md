# 設定例の使い方

`config/domains.example.json` は 7 分野（research / study / routine / schedule / dev / hobby / career）の
汎用サンプルです。実値や個人情報は含みません。

## 使い方
1. `cp config/domains.example.json config/domains.local.json`
2. `domains.local.json` の `thresholds` を自分の値に編集する（`*.local.json` は `.gitignore` 済みで公開されません）。
3. 分野ごとの `thresholds` をアダプタ設定として渡します。

```python
import json
from agent_large.domains import all_adapters

cfg = json.load(open("config/domains.local.json"))
adapters = all_adapters({d["id"]: d["thresholds"] for d in cfg["domains"]
                         if d["id"] != "dev"})  # dev アダプタの内部 id は personal_dev
```

閾値キーは各アダプタの docstring（`agent_large/domains/adapters.py`）を参照してください。

## 分野の追加・改名
- 表示名だけ変える: JSON の `label` を編集（UI の表示名は `agent_large/ui/dashboard.py` の `DOMAINS`）。
- id を改名する: `adapters.py` の `domain_id`、`ui/dashboard.py` の `DOMAINS`、`ui/live.py` の
  `_DOMAIN_KEYWORDS`、`contracts/generate_v2.py` の `DOMAINS` を同じ id に揃え、`tests/` の該当箇所を更新して
  `python3 -m unittest discover -s tests -t .` で確認します。
- 追加: `DomainAdapter` を継承したクラスを `adapters.py` に作り、上記の一覧に id を足します。
  キーワードは汎用語のみにし、個人の固有名・実数値は設定ファイル（git 管理外）に置いてください。
