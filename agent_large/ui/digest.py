"""UIX-01 朝/夜ダイジェスト本文生成。

件名→結論→部品別→数値→次工程（⏭️）の順で、一返信だけで理解できる本文を作る。
略称は glossary.annotate で毎回解説を付ける。未登録コードが残る場合は
本文末尾に警告行を出し、解説なしで黙って出さない。
"""
from __future__ import annotations

from .dashboard import DOMAIN_LABELS
from .glossary import annotate, find_unexplained_codes


def _domain_line(tab: dict) -> str:
    c = tab["counts"]
    parts = [f"完了{c['done']}件", f"実行中{c['running']}件", f"着手可能{c['ready']}件"]
    blocked = sum(v for k, v in c.items() if k.startswith("blocked-"))
    if blocked:
        parts.append(f"待ち{blocked}件")
    if c["failed"]:
        parts.append(f"失敗{c['failed']}件")
    if c["held"]:
        parts.append(f"保留{c['held']}件")
    if tab.get("done_unverified"):
        parts.append(f"照合待ち{tab['done_unverified']}件")
    head = f"【{tab['label']}】"
    if tab["disabled"]:
        head += "⚠️停止中（障害のため自動停止）"
    return head + " " + "／".join(parts)


def build_digest(
    dashboard: dict,
    kind: str = "morning",
    date_label: str = "",
    next_steps: list[str] | None = None,
    glossary: dict[str, str] | None = None,
    resources: str = "",
) -> str:
    """kind: 'morning'（朝まとめ）/ 'evening'（就寝前まとめ）。"""
    if kind not in ("morning", "evening"):
        raise ValueError(f"unknown digest kind: {kind}")
    ov = dashboard["overview"]
    title = "朝まとめ" if kind == "morning" else "就寝前まとめ"
    lines: list[str] = []
    lines.append(f"件名: {title}" + (f"（{date_label}）" if date_label else ""))

    # 停止理由は結論より前、本文の先頭に出す (成功表示より優先)
    for reason in ov.get("stop_reasons") or []:
        lines.append(f"⚠️停止理由: {reason}")

    # 結論（停止・読取異常を最上段にし、成功表示を優先しない）
    by_kind = ov.get("approval_counts_by_kind") or {}
    kind_parts = []
    for approval_kind, kind_label in (("gate", "要承認"),
                                      ("user_fact", "要回答"),
                                      ("reconcile", "照合待ち"),
                                      ("recovery", "回復待ち"),
                                      ("other", "要判断")):
        if by_kind.get(approval_kind):
            kind_parts.append(f"{kind_label}{by_kind[approval_kind]}件")
    if ov["disabled_domains"]:
        names = "、".join(d["label"] for d in ov["disabled_domains"])
        lines.append(f"結論: ⚠️{names} が停止中です。自動実行は止め、"
                     "先に停止理由と照合待ちを確認してください。")
    elif ov.get("needs_reconcile_items"):
        lines.append(f"結論: ⚠️照合待ちが{ov['needs_reconcile']}件あります。"
                     "再実行せず、成果物・記録と照合してください"
                     "（完了・待機中ではありません）。")
    elif ov.get("warning_count") or ov.get("unknown_domain_task_count") \
            or ov.get("unknown_state_task_count"):
        lines.append("結論: ⚠️読み取れない行・分野不明・状態不明があります。"
                     "0件正常とは扱わず、警告を確認してください。")
    elif ov["approval_count"]:
        detail = "／".join(kind_parts) if kind_parts else f"{ov['approval_count']}件"
        lines.append(f"結論: {detail}あります。一覧画面で確認できます。")
    elif ov["counts"]["failed"] or ov["counts"]["held"] or \
            any(v for k, v in ov["counts"].items() if k.startswith("blocked-")):
        lines.append("結論: 失敗・保留・待ちのタスクがあります。理由を確認してください。")
    elif ov["running_loop_count"] or ov["counts"]["running"]:
        lines.append("結論: 実行中のタスクがあります。各分野の進み具合は以下のとおりです。")
    elif ov["counts"]["ready"]:
        lines.append("結論: 着手可能なタスクがあります。各分野の進み具合は以下のとおりです。")
    else:
        lines.append("結論: 待機中です。実行中・着手可能なタスクはありません。")

    # 夜間成果（朝）/ 本日の成果（夜）。入力なしは未測定で、0件と偽らない。
    label = "夜間の成果" if kind == "morning" else "本日の成果"
    if ov.get("night_result_count") is None:
        lines.append(f"{label}: 未測定（夜間記録の入力がありません）")
    else:
        lines.append(f"{label}: {ov['night_result_count']}件")
    for n in ov["night_results"]:
        ev = f"（証拠{n['evidence_count']}件）" if n["evidence_count"] else ""
        summary = f" — {n['summary']}" if n["summary"] else ""
        when = f"／検証 {n['verified_at']}" if n.get("verified_at") else ""
        ref = f"／参照 {n['reference']}" if n.get("reference") else ""
        span = (f"／対象時間帯 {n['window_start']}〜{n['window_end']}"
                if n.get("window_start") and n.get("window_end") else "")
        lines.append(
            f"・【{n['domain_label']}】{n['title']}{summary}{ev}{when}{ref}{span}")
    if ov.get("unverified_night_result_count"):
        lines.append(
            f"参考情報（検証済みの証拠が足りず成果に数えない）: "
            f"{ov['unverified_night_result_count']}件")
        for n in ov["unverified_night_results"]:
            lines.append(f"・【{n['domain']}】{n['title']}"
                         f"（不足: {'、'.join(n.get('missing') or [])}）")
    if ov.get("earlier_results"):
        lines.append(f"過去の有効成果（今回の対象時間帯には数えない）: "
                     f"{len(ov['earlier_results'])}件")

    lines.append(f"稼働中のループ: {ov['running_loop_count']}件")
    for loop in ov["running_loops"]:
        lines.append(f"・【{loop['domain_label']}】{loop['title'] or loop['loop_id']}（{loop['state']}）")

    # 部品別＝分野別
    lines.append("分野別の状況:")
    for tab in dashboard["tabs"]:
        lines.append(_domain_line(tab))
        for name, value in tab["kpi"].items():
            lines.append(f"　{name}: {value}")

    # 数値
    c = ov["counts"]
    history = ov.get("completed_history", c["done"])
    current = ov.get("completed_current", c["done"])
    done_text = f"完了{current}" if history == current else (
        f"現在有効な完了{current}（履歴上の完了{history}）")
    lines.append(
        f"数値: 全タスク{ov['task_total']}件（{done_text}／実行中{c['running']}／"
        f"着手可能{c['ready']}／失敗{c['failed']}）、承認待ち{ov['approval_count']}件"
    )
    if ov["unknown_domain_task_count"]:
        lines.append(f"⚠️分野不明のタスクが{ov['unknown_domain_task_count']}件あります（総数には含み、分野別タブ外です）。")
    if resources:
        lines.append(f"資源: {resources}")

    # 承認待ち集約
    if ov["approvals"]:
        lines.append("要判断（1か所集約）:")
        kind_label = {"gate": "要承認", "user_fact": "要回答",
                      "reconcile": "照合待ち", "recovery": "回復待ち",
                      "other": "要判断"}
        for a in ov["approvals"]:
            risk = f"／リスク: {a['risk']}" if a["risk"] else ""
            label = kind_label.get(a.get("kind", "other"), "要判断")
            question = f"／質問: {a['question']}" if a.get("question") else ""
            lines.append(
                f"・[{label}]【{a['domain_label']}】{a['title']}{question}{risk}")

    # 分野アダプタの提案 (設定の閾値で決まる)
    if ov.get("proposals"):
        lines.append("提案:")
        for pr in ov["proposals"]:
            gate = "" if pr["gate"] in ("", "ALLOW") else f"（ゲート: {pr['gate']}）"
            lines.append(f"・【{pr['domain_label']}】{pr['action']} — "
                         f"{pr['rationale']}{gate}")

    # 次工程
    lines.append("⏭️ 次工程:")
    steps = next_steps or []
    if steps:
        lines.extend(f"・{s}" for s in steps)
    elif ov["approval_count"]:
        lines.append("・❓要判断: 要承認・要回答・照合待ちを確認する"
                     "（照合待ちは再実行しない）")
    elif ov["running_loop_count"] or ov["counts"]["running"]:
        lines.append("・実行中: 完了または照合待ちへの遷移を確認する")
    elif ov["counts"]["ready"]:
        lines.append("・✅着手可能: 着手可能なタスクから進める")
    elif ov["counts"]["failed"] or ov["counts"]["held"]:
        lines.append("・失敗・保留の理由を確認する")
    else:
        lines.append("・待機中: 新しい材料が揃い次第すぐ進めます")

    text = annotate("\n".join(lines), glossary)
    unexplained = find_unexplained_codes(text, glossary)
    if unexplained:
        text += "\n⚠️解説未登録の略称: " + "、".join(unexplained) + "（辞書へ登録してください）"
    return text
