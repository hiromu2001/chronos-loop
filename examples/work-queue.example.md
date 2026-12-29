# 作業キュー（架空のサンプル）

形式: `- id | 状態 | 作業 | 次の一手 | 担当 | 再開/期限 | ゲート`
状態は ready / running / scheduled / blocked-judge / blocked-limit / blocked-gate /
blocked-user-fact / done のいずれか。実在の人物・組織・データは含まない。

- demo-001 | running | 実験ログの整理と比較表の作成 | 比較表の列を確定する | sample-agent | 2030-01-16 |
- demo-002 | ready | 週次レビューの下書き | 項目を3つに絞る | sample-agent | 2030-01-17 |
- demo-003 | scheduled | 復習カードの更新 | 来週の範囲を決める | sample-agent | 2030-01-20 |
- demo-004 | blocked-gate | 成果物の公開準備 | 公開の可否は承認待ち | sample-agent | | 公開は承認トークンが必要
- demo-005 | blocked-user-fact | 予定表の再調整 | 固定予定の日付を確認する | sample-agent | | 日付の事実確認待ち
- demo-006 | blocked-limit | 外部AIへの相談 | 利用枠の回復後に再開 | sample-agent | 2030-01-18 |
- demo-007 | done | 設定ファイルの雛形作成 | 完了 | sample-agent | |
- demo-008 | ready | 趣味の備品の価格比較 | 手数料込みの総額で比べる | sample-agent | |
- demo-009 | ready | 応募書類の項目チェック | 不足項目を洗い出す | sample-agent | |
- demo-010 | done | 開発タスクの棚卸し | 完了 | sample-agent | |
