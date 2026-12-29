# INIT-00 契約凍結 v1
大規模設計28部品・7分野 + 事前レビュー修正A〜L を前提に、再レビュー待ちの間も止まらないための基盤契約。レビュー判定で変更が出たら本契約をADR付きで改版し影響トラック回帰試験を通す。

## 共通原則
- Public Core (`ops/agent_large/`) に個人情報・認証情報・機微な行データ・制限付き配布データ・個別の予測値を入れない。固有名詞は Private Overlay 側設定で注入する。
- 全状態遷移はイベント台帳へ追記し、ハッシュ連鎖で改竄検知する。終了コード0だけで完了にしない（証拠必須）。
- 所有権リースは epoch（世代）付き。旧世代の書き込みは拒否し変更0。
- 外部効果は intent→実行→confirm/reconcile の二相。成否不明は再実行せず照合する。
- 越境（課金・公開・削除・外部送信・force push）は HOLD、持ち出し禁止データは HARD_DENY。
- 睡眠中は通知しないが、障害時は分野別 DISABLED を自動で立て朝報告最上段へ出す（事前レビュー修正D）。

## 部品と所有権（トラック）
| トラック | 部品 | 所有ディレクトリ |
|---|---|---|
| T1 核ループ | KRN-01〜05 | ops/agent_large/kernel/ |
| T2 観測・先回り | OBS-01〜04 | ops/agent_large/observe/ |
| T3 検証 | VRF-01〜04 | ops/agent_large/verify/ |
| T4 記憶・学習 | MEM-01〜04 | ops/agent_large/memory/ |
| T5 外部AI・資源 | AIR-01〜03 | ops/agent_large/airoute/ |
| T6 GitHubスキル審査 | SKL-01〜03 | ops/agent_large/skill/ |
| T7 安全・復旧 | SAF-01〜02 | ops/agent_large/safety/ |
| T8 分野アダプタ | DOM-01 (7分野) | ops/agent_large/domains/ |
| T9 UI・報告 | UIX-01 | ops/agent_large/ui/ |
| T10 公開基盤 | PUB-01 | ops/agent_large/publish/ |

各トラックは自ディレクトリと対応テスト `ops/tests/agent_large/test_<track>.py` のみ書く。共通型は `ops/agent_large/contracts/types.py` を使う。

## イベント型
Event: event_id, ts, component, type, task_id, epoch, payload(dict), prev_hash, hash
Task状態: ready/running/scheduled/blocked-judge/blocked-limit/blocked-gate/blocked-user-fact/done/failed/held
Evidence: path, sha256, size, kind, verified(bool)
Gate判定: ALLOW / HOLD_FOR_USER_GATE / HARD_DENY
