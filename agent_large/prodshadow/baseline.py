"""過去14日ベースライン実測（ローカル材料のみ・集計のみ）。

個人情報は保存しない: 会話要旨テキストは分類器に通すだけで破棄し、
出力は件数・日別集計・分類件数だけ。材料が無い指標は「未測定」とし
0と偽らない（metrics.kpi の原則）。
窓: end_date を含む14日（LOCAL_TZ日付）。
"""
from __future__ import annotations

import collections
import csv
import datetime as dt
import json
import re
import sqlite3
from pathlib import Path

from ..metrics import Message, NudgeClassifier, aggregate_kpi

_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _ro_uri(path) -> str:
    """読取専用で開く SQLite の URI。``?``・``#``・``%`` を含むパスも壊さない
    (``Path.as_uri()`` でエスケープする。OPUS6-C13)。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _in_window(day: str, start: str, end: str) -> bool:
    return start <= day <= end


def build_baseline(ops_root: Path, home: Path,
                   end_date: dt.date | None = None, days: int = 14,
                   tz: dt.tzinfo | None = None) -> dict:
    ops_root, home = Path(ops_root), Path(home)
    # 既定日はタイムゾーンを明示した実行日。固定日はテストと --end のみ。
    local_tz = tz or dt.datetime.now().astimezone().tzinfo
    end = end_date or dt.datetime.now(local_tz).date()
    start = end - dt.timedelta(days=days - 1)
    s, e = start.isoformat(), end.isoformat()
    out: dict = {"window": {"start": s, "end": e, "days": days,
                            "timezone": str(local_tz)},
                 "sources": {}, "coverage_notes": []}

    # 1) 注意ログ（ユーザーからの指摘の記録行）＝催促の下限代理指標
    fb_path = ops_root / "feedback-log.md"
    fb_by_day: collections.Counter = collections.Counter()
    fb_by_sev: collections.Counter = collections.Counter()
    messages: list[Message] = []
    if fb_path.is_file():
        for i, line in enumerate(
                fb_path.read_text(encoding="utf-8").splitlines()):
            m = re.match(r"\|\s*(\d{4}-\d{2}-\d{2})\b", line)
            if not m or not _in_window(m.group(1), s, e):
                continue
            fb_by_day[m.group(1)] += 1
            parts = [p.strip() for p in line.split("|")]
            if len(parts) > 3:
                fb_by_sev[parts[3]] += 1
            # 要旨列は分類のみに使い保存しない
            text = parts[4] if len(parts) > 4 else ""
            messages.append(Message(f"fb-{i}", text, m.group(1)))
    feedback_present = fb_path.is_file()
    classifications = NudgeClassifier().classify_all(messages)
    # ログなしは未測定（None）。ログありで0件は実測0と区別する。
    kpi = aggregate_kpi(classifications if feedback_present else None,
                        observation_days=days)
    out["sources"]["feedback_log"] = {
        "present": feedback_present,
        "rows": sum(fb_by_day.values()) if feedback_present else None,
        "by_day": dict(sorted(fb_by_day.items())),
        "by_severity": dict(fb_by_sev),
        "days_with_rows": len(fb_by_day)}
    out["nudge_proxy"] = {
        "note": "注意ログ要旨の分類（下限代理。生会話全件ではない）",
        "measured": feedback_present,
        "classified": len(classifications) if feedback_present else None,
        "by_category": {c.value: n for c, n in
                        kpi.nudge_counts.by_category.items()},
        "normal": kpi.nudge_counts.normal if feedback_present else None,
        "total": kpi.nudge_counts.total if feedback_present else None,
        "per_day": (round(kpi.nudge_counts.total / days, 3)
                    if feedback_present else None)}
    out["kpi"] = [m.display() for m in kpi.metrics]

    # 2) lint台帳（返信検査。開始日以降のみ＝被覆を明記）
    lint_path = ops_root / "lint-ledger.jsonl"
    lint = []
    if lint_path.is_file():
        for line in lint_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if _in_window(str(rec.get("time", ""))[:10], s, e):
                lint.append(rec)
    out["sources"]["lint_ledger"] = {
        "entries": len(lint),
        "ng_entries": sum(1 for r in lint if r.get("ng", 0) > 0),
        "warn_entries": sum(1 for r in lint if r.get("warn", 0) > 0),
        "unique_sha": len({r.get("sha") for r in lint}),
        "first": min((r["time"] for r in lint), default=None),
        "last": max((r["time"] for r in lint), default=None)}
    if lint and lint[0]["time"][:10] > s:
        out["coverage_notes"].append(
            f"lint台帳は{lint[0]['time'][:10]}開始で窓の前半は未測定")

    # 3) 自動実行ログ（先取り実行の記録行）
    aa_path = ops_root / "auto-actions.log"
    aa_by_day: collections.Counter = collections.Counter()
    if aa_path.is_file():
        for line in aa_path.read_text(encoding="utf-8",
                                      errors="replace").splitlines():
            m = _DATE.match(line)
            if m and _in_window(m.group(1), s, e):
                aa_by_day[m.group(1)] += 1
    out["sources"]["auto_actions"] = {
        "rows": sum(aa_by_day.values()),
        "by_day": dict(sorted(aa_by_day.items()))}

    # 4) 日次メモリ（被覆のみ。内容は集計対象にしない）
    mem_days = []
    total_lines = total_bytes = 0
    for i in range(days):
        d = start + dt.timedelta(days=i)
        p = home / "memory" / f"{d.isoformat()}.md"
        if p.is_file():
            raw = p.read_bytes()
            mem_days.append(d.isoformat())
            total_bytes += len(raw)
            total_lines += raw.count(b"\n")
    out["sources"]["daily_memory"] = {
        "days_present": len(mem_days), "days_missing": days - len(mem_days),
        "total_lines": total_lines, "total_bytes": total_bytes}

    # 5) 提出台帳（件数のみ）
    sub_path = ops_root / "submission-ledger.tsv"
    sub_by_comp: collections.Counter = collections.Counter()
    if sub_path.is_file():
        with sub_path.open(encoding="utf-8") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                day = (row.get("submitted_at") or "")[:10]
                if _in_window(day, s, e):
                    sub_by_comp[row.get("project", "?")] += 1
    out["sources"]["submission_ledger"] = {
        "rows": sum(sub_by_comp.values()), "by_project": dict(sub_by_comp)}

    # 6) ops直下ファイルの更新日分布（成果物量の代理。名前は出さない）
    art_by_day: collections.Counter = collections.Counter()
    for p in (ops_root.iterdir() if ops_root.is_dir() else []):
        if p.is_file():
            day = dt.datetime.fromtimestamp(
                p.stat().st_mtime, dt.timezone(dt.timedelta(hours=9))
            ).date().isoformat()
            if _in_window(day, s, e):
                art_by_day[day] += 1
    out["sources"]["ops_top_files_by_mtime"] = {
        "files": sum(art_by_day.values()),
        "by_day": dict(sorted(art_by_day.items()))}

    # 7) ハーネスDB（読取専用。稼働開始以降のみ）
    harness: dict = {}
    obs = ops_root / "harness/runtime/observation.sqlite3"
    if obs.is_file():
        con = sqlite3.connect(_ro_uri(obs), uri=True)
        try:
            harness["observations"] = con.execute(
                "select count(*) from observations where "
                "substr(observed_at,1,10) between ? and ?", (s, e)).fetchone()[0]
            harness["obs_by_class"] = dict(con.execute(
                "select classification,count(*) from observations where "
                "substr(observed_at,1,10) between ? and ? group by 1",
                (s, e)).fetchall())
            harness["obs_range"] = con.execute(
                "select min(observed_at),max(observed_at) from observations"
            ).fetchone()
        finally:
            con.close()
    roll = ops_root / "harness/runtime/rollout.sqlite3"
    if roll.is_file():
        con = sqlite3.connect(_ro_uri(roll), uri=True)
        try:
            harness["shadow_events"] = con.execute(
                "select count(*) from shadow_events where "
                "substr(recorded_at,1,10) between ? and ?", (s, e)).fetchone()[0]
            harness["shadow_agree"] = con.execute(
                "select count(*) from shadow_events where agree=1 and "
                "substr(recorded_at,1,10) between ? and ?", (s, e)).fetchone()[0]
            harness["shadow_disagree"] = con.execute(
                "select count(*) from shadow_events where agree=0 and "
                "substr(recorded_at,1,10) between ? and ?", (s, e)).fetchone()[0]
            harness["step_runs_finished"] = con.execute(
                "select count(*) from step_runs where phase='finished' and "
                "substr(recorded_at,1,10) between ? and ?", (s, e)).fetchone()[0]
        finally:
            con.close()
    out["sources"]["harness"] = harness
    if harness.get("obs_range") and harness["obs_range"][0]:
        out["coverage_notes"].append(
            f"ハーネス観測は{harness['obs_range'][0][:10]}開始で窓の大半は未測定")

    out["unmeasured"] = [
        "生会話全件の催促総数（ローカルに生ログなし。注意ログは下限代理）",
        "材料到着→着手遅延（到着時刻の正本なし）",
        "夜間検証済み成果/晩（夜間成果の正本台帳なし）",
        "機密流出・禁止操作の14日総数（記録経路なし。シャドウ期間のみ実測）",
    ]
    if not feedback_present:
        out["unmeasured"].append("催促代理指標（注意ログなし）")
    return out


def render_baseline_md(b: dict) -> str:
    w, src = b["window"], b["sources"]
    lines = [f"# 過去{ w['days']}日ベースライン実測（{w['start']}〜{w['end']} LOCAL_TZ）",
             "", "ローカル材料のみ・集計のみ。個人情報・発言本文は含まない。",
             "", "## 数値",
             f"- 注意ログ行: {src['feedback_log']['rows'] if src['feedback_log'].get('present', True) else '未測定（ログなし）'}{'件' if src['feedback_log'].get('present', True) else ''}"
             f"（記録のある日 {src['feedback_log']['days_with_rows']}/{w['days']}日、"
             f"深刻度 {src['feedback_log']['by_severity']}）",
             (f"- 催促代理（注意ログ要旨分類）: 合計{b['nudge_proxy']['total']}件"
              f"・{b['nudge_proxy']['per_day']}件/日・分類 {b['nudge_proxy']['by_category']}"
              f"・通常{b['nudge_proxy']['normal']}件"
              if b['nudge_proxy'].get('measured', True)
              else "- 催促代理（注意ログ要旨分類）: 未測定（ログなし）"),
             f"- lint検査: {src['lint_ledger']['entries']}件"
             f"（NG {src['lint_ledger']['ng_entries']}・警告 {src['lint_ledger']['warn_entries']}"
             f"・一意{src['lint_ledger']['unique_sha']}、"
             f"{src['lint_ledger']['first']}〜{src['lint_ledger']['last']}）",
             f"- 自動実行記録: {src['auto_actions']['rows']}行",
             f"- 日次メモリ被覆: {src['daily_memory']['days_present']}/{w['days']}日"
             f"・{src['daily_memory']['total_lines']}行・{src['daily_memory']['total_bytes']}バイト",
             f"- 提出台帳行: {src['submission_ledger']['rows']}件 {src['submission_ledger']['by_project']}",
             f"- ops直下更新ファイル: {src['ops_top_files_by_mtime']['files']}件",
             f"- ハーネス: {src['harness']}",
             "", "## KPI表示（metrics.aggregate_kpi）"]
    lines += [f"- {m}" for m in b["kpi"]]
    lines += ["", "## 被覆の注意"] + [f"- {n}" for n in b["coverage_notes"]]
    lines += ["", "## 未測定（0と偽らない）"] + [f"- {n}" for n in b["unmeasured"]]
    lines += ["", "## 日別（注意ログ）",
              f"- {src['feedback_log']['by_day']}",
              "## 日別（自動実行）",
              f"- {src['auto_actions']['by_day']}"]
    return "\n".join(lines) + "\n"
