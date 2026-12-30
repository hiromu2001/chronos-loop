"""UIX-01 HTMLレンダリング。

自己完結（外部リソース・スクリプト・フォームなし）、全入力エスケープ。
承認ボタンとキルスイッチは表示のみ（disabled、送信先なし）で、
承認はペイロードSHA束縛トークンを通す前提（事前レビュー修正I）。
ローカル/private限定表示であることを画面内に明記する。公開ホストへ出さない。
個人情報らしき文字列（メール・トークン様式）が混入したら描画を止める。
"""
from __future__ import annotations

import html
import re

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TOKEN_RE = re.compile(r"\b(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b")
_EXTERNAL_RE = re.compile(r"https?://", re.IGNORECASE)


class PrivacyViolation(ValueError):
    """個人情報・認証情報・外部URLの混入。描画しない。"""


def _check_clean(text: str) -> None:
    if _EMAIL_RE.search(text):
        raise PrivacyViolation("email-like string in dashboard data")
    if _TOKEN_RE.search(text):
        raise PrivacyViolation("token-like string in dashboard data")
    if _EXTERNAL_RE.search(text):
        raise PrivacyViolation("external URL in dashboard data (self-contained only)")


def _e(value) -> str:
    return html.escape(str(value), quote=True)


_CSS = (
    "body{font-family:sans-serif;margin:1rem;line-height:1.6}"
    "section{border:1px solid #888;border-radius:8px;padding:.8rem;margin:.8rem 0}"
    ".disabled{color:#b00;text-decoration:underline}"
    "button{padding:.4rem 1rem}"
    "table{border-collapse:collapse}td,th{border:1px solid #aaa;padding:.2rem .6rem}"
)


def _approval_html(a: dict) -> str:
    sha = _e(a["payload_sha"])
    kind = {"gate": "要承認", "user_fact": "要回答",
            "reconcile": "照合待ち", "recovery": "回復待ち"}.get(a.get("kind", "other"), "要判断")
    question = a.get("question") or ""
    targets = [t for t in (a.get("target_ids") or []) if t]
    return (
        f"<li>[{_e(kind)}]【{_e(a['domain_label'])}】{_e(a['title'])}"
        + (f"／質問: {_e(question)}" if question else "")
        + (f"／対象: {_e('、'.join(targets))}" if targets else "")
        + (f"／リスク: {_e(a['risk'])}" if a.get("risk") else "")
        + f' <button type="button" disabled data-payload-sha="{sha}"'
        ' title="承認はペイロードSHA束縛トークンを通す前提の表示のみ">承認（表示のみ）</button>'
        f" <small>束縛SHA: {sha[:12]}…</small></li>"
    )


def render_html(dashboard: dict, title: str = "一覧画面") -> str:
    """一覧画面HTMLを生成する。外部リソースを一切参照しない。"""
    ov = dashboard["overview"]
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="ja"><head><meta charset="utf-8">',
        f"<title>{_e(title)}</title><style>{_CSS}</style></head><body>",
        f"<h1>{_e(title)}</h1>",
        "<p>この画面はローカル／private限定です。公開ホストへ出しません。"
        "承認ボタンと停止スイッチは表示のみで、この画面から送信はしません。</p>",
    ]

    # オーバービュー
    parts.append("<section><h2>全分野オーバービュー</h2>")
    for reason in ov.get("stop_reasons") or []:
        parts.append(f'<p class="disabled">⚠️停止理由: {_e(reason)}</p>')
    for d in ov["disabled_domains"]:
        parts.append(f'<p class="disabled">⚠️【{_e(d["label"])}】障害のため停止中</p>')
    c = ov["counts"]
    history = ov.get("completed_history", c["done"])
    current = ov.get("completed_current", c["done"])
    done_text = f"完了{current}" if history == current else (
        f"現在有効な完了{current}（履歴上の完了{history}）")
    parts.append(
        f"<p>全タスク{ov['task_total']}件（{done_text}／実行中{c['running']}／"
        f"着手可能{c['ready']}／失敗{c['failed']}）／承認待ち{ov['approval_count']}件／"
        f"稼働ループ{ov['running_loop_count']}件</p>"
    )
    # CL-03: 照合待ちは完了・待機に見せない。件数と理由を先頭付近に出す
    if ov.get("needs_reconcile"):
        parts.append(f'<p class="disabled">⚠️照合待ち{ov["needs_reconcile"]}件'
                     "（再実行せず成果物・記録と照合してください。"
                     "完了や待機中ではありません）</p>")
        if ov.get("needs_reconcile_items"):
            parts.append("<ul>")
            for item in ov["needs_reconcile_items"]:
                reasons = "／".join(item.get("reasons") or ["要照合"])
                parts.append(f"<li>{_e(item.get('title') or item.get('task_id'))}"
                             f": {_e(reasons)}</li>")
            parts.append("</ul>")
    if ov.get("status") == "waiting":
        parts.append("<p>待機中（実行中・着手可能なタスクはありません）</p>")
    if ov.get("warning_count"):
        parts.append(f'<p class="disabled">⚠️読取警告{ov["warning_count"]}件'
                     "（0件正常とは扱いません）</p>")
    if ov.get("unknown_domain_task_count"):
        parts.append(f'<p class="disabled">⚠️分野不明{ov["unknown_domain_task_count"]}件'
                     "（総数には含みます）</p>")
    if ov.get("proposals"):
        parts.append("<h3>提案（設定の閾値で決まります）</h3><ul>")
        for pr in ov["proposals"]:
            gate = "" if pr["gate"] in ("", "ALLOW") else f"（ゲート: {_e(pr['gate'])}）"
            parts.append(f"<li>【{_e(pr['domain_label'])}】{_e(pr['action'])}"
                         f" — {_e(pr['rationale'])}{gate}</li>")
        parts.append("</ul>")
    if ov.get("night_result_count") is None:
        parts.append("<h3>夜間成果（未測定）</h3><ul>")
    else:
        parts.append(f"<h3>夜間成果（{ov['night_result_count']}件）</h3><ul>")
    for n in ov["night_results"]:
        parts.append(
            f"<li>【{_e(n['domain_label'])}】{_e(n['title'])}"
            + (f" — {_e(n['summary'])}" if n["summary"] else "")
            + (f"（証拠{n['evidence_count']}件）" if n["evidence_count"] else "")
            + "</li>"
        )
    parts.append("</ul>")
    if ov.get("unverified_night_result_count"):
        parts.append(
            f"<h4>参考情報（検証済みの証拠が足りず、成果に数えません）"
            f"{ov['unverified_night_result_count']}件</h4><ul>")
        for n in ov["unverified_night_results"]:
            parts.append(f"<li>【{_e(n['domain'])}】{_e(n['title'])}"
                         f"（不足: {_e('、'.join(n.get('missing') or []))}）</li>")
        parts.append("</ul>")
    if ov.get("earlier_results"):
        parts.append("<h4>過去の有効成果（今回の対象時間帯の成果には数えません）</h4><ul>")
        for n in ov["earlier_results"]:
            parts.append(f"<li>{_e(n.get('title', ''))}"
                         f"（検証 {_e(n.get('verified_at', ''))}）</li>")
        parts.append("</ul>")
    parts.append("<h3>稼働ループ</h3><ul>")
    for loop in ov["running_loops"]:
        parts.append(
            f"<li>【{_e(loop['domain_label'])}】{_e(loop['title'] or loop['loop_id'])}"
            f"（{_e(loop['state'])}）</li>"
        )
    parts.append("</ul><h3>要判断（1か所集約）</h3><ul>")
    parts.extend(_approval_html(a) for a in ov["approvals"])
    parts.append("</ul>")
    parts.append(
        '<p><button type="button" disabled title="表示のみ">全停止スイッチ（表示のみ）</button></p>'
    )
    parts.append("</section>")

    # 7分野タブ（detailsで自己完結、JS不要）
    for tab in dashboard["tabs"]:
        tc = tab["counts"]
        parts.append(f"<section><details><summary>【{_e(tab['label'])}】")
        if tab["disabled"]:
            parts.append(' <span class="disabled">停止中</span>')
        parts.append(
            f" 完了{tc['done']}／実行中{tc['running']}／着手可能{tc['ready']}"
            f"／失敗{tc['failed']}"
            + (f"／照合待ち{tab['done_unverified']}" if tab.get("done_unverified")
               else "")
            + "</summary>"
        )
        if tab["kpi"]:
            parts.append("<table>")
            for name, value in tab["kpi"].items():
                parts.append(f"<tr><th>{_e(name)}</th><td>{_e(value)}</td></tr>")
            parts.append("</table>")
        parts.append("<ul>")
        for t in tab["tasks"]:
            parts.append(
                f"<li>{_e(t['title'])}（{_e(t['state'])}）"
                + (f" — {_e(t['detail'])}" if t["detail"] else "")
                + "</li>"
            )
        parts.append("</ul>")
        if tab["approvals"]:
            parts.append("<h4>要判断</h4><ul>")
            parts.extend(_approval_html(a) for a in tab["approvals"])
            parts.append("</ul>")
        parts.append("</details></section>")

    parts.append("</body></html>")
    out = "\n".join(parts)
    _check_clean(out)
    return out
