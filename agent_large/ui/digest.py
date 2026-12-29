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

    # 結論（障害分野は最上段）
    if ov["disabled_domains"]:
        names = "、".join(d["label"] for d in ov["disabled_domains"])
        lines.append(f"結論: ⚠️{names} が障害で停止中です。先にこちらを確認してください。")
    elif ov["approval_count"]:
        lines.append(f"結論: 承認待ちが{ov['approval_count']}件あります。一覧画面で確認できます。")
    else:
        lines.append("結論: 承認待ちはありません。各分野の進み具合は以下のとおりです。")

    # 夜間成果（朝）/ 本日の成果（夜）
    label = "夜間の成果" if kind == "morning" else "本日の成果"
    lines.append(f"{label}: {ov['night_result_count']}件")
    for n in ov["night_results"]:
        ev = f"（証拠{n['evidence_count']}件）" if n["evidence_count"] else ""
        summary = f" — {n['summary']}" if n["summary"] else ""
        lines.append(f"・【{n['domain_label']}】{n['title']}{summary}{ev}")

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
    lines.append(
        f"数値: 全タスク{ov['task_total']}件（完了{c['done']}／実行中{c['running']}／"
        f"着手可能{c['ready']}／失敗{c['failed']}）、承認待ち{ov['approval_count']}件"
    )
    if ov["unknown_domain_task_count"]:
        lines.append(f"⚠️分野不明のタスクが{ov['unknown_domain_task_count']}件あります（集計外）。")
    if resources:
        lines.append(f"資源: {resources}")

    # 承認待ち集約
    if ov["approvals"]:
        lines.append("承認待ち（1か所集約）:")
        for a in ov["approvals"]:
            risk = f"／リスク: {a['risk']}" if a["risk"] else ""
            lines.append(f"・【{a['domain_label']}】{a['title']}{risk}")

    # 次工程
    lines.append("⏭️ 次工程:")
    steps = next_steps or []
    if steps:
        lines.extend(f"・{s}" for s in steps)
    elif ov["approval_count"]:
        lines.append("・❓要判断: 承認待ちの採否を決める")
    else:
        lines.append("・✅着手済み: 稼働ループが継続中。新しい材料が揃い次第すぐ進めます")

    text = annotate("\n".join(lines), glossary)
    unexplained = find_unexplained_codes(text, glossary)
    if unexplained:
        text += "\n⚠️解説未登録の略称: " + "、".join(unexplained) + "（辞書へ登録してください）"
    return text
