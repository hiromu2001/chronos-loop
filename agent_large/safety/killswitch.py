"""SAF-02 多段階キルスイッチ: 全体 / 分野別 / スキル別 DISABLED ファイル。

root は呼び出し側指定。本モジュールは本番パスを決め打ちしない(テストは一時ディレクトリ)。
事前レビュー修正D: 睡眠中障害は通知の代わりに分野別 DISABLED を自動で立て、
朝まとめ最上段用の一行を返す(通知自体はしない)。
"""
from __future__ import annotations
import json, re, time
from pathlib import Path

_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


def _check_name(kind: str, name: str) -> str:
    if not _SAFE.match(name or "") or ".." in name:
        raise ValueError(f"不正な{kind}名: {name!r}")
    return name


class KillSwitch:
    def __init__(self, root):
        self.root = Path(root)

    def _path(self, scope: str, name: str = "") -> Path:
        if scope == "global":
            return self.root / "DISABLED"
        if scope == "domain":
            return self.root / f"DISABLED.domain.{_check_name('分野', name)}"
        if scope == "skill":
            return self.root / f"DISABLED.skill.{_check_name('スキル', name)}"
        if scope == "fullauto":
            return self.root / "DISABLED.fullauto"
        raise ValueError(f"未知のscope: {scope}")

    def trip(self, scope: str, name: str = "", reason: str = "", now: float | None = None) -> Path:
        """停止スイッチを立てる。既存なら理由を上書きせず初回を保持(冪等)。"""
        p = self._path(scope, name)
        self.root.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_text(json.dumps({"scope": scope, "name": name, "reason": reason,
                                     "tripped_at": time.time() if now is None else now},
                                    ensure_ascii=False))
        return p

    def clear(self, scope: str, name: str = "") -> bool:
        p = self._path(scope, name)
        if p.exists():
            p.unlink()
            return True
        return False

    def _read(self, scope: str, name: str = "") -> dict | None:
        p = self._path(scope, name)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text())
        except (ValueError, OSError):
            return {"scope": scope, "name": name, "reason": "(理由読取不可)"}

    def check(self, domain: str = "", skill: str = "") -> tuple[bool, str]:
        """(実行可否, 理由)。全体 > 分野 > スキル の順で見る。起動時・実行直前・記録直前の3点で呼ぶ想定。"""
        for scope, name in (("global", ""), ("domain", domain), ("skill", skill)):
            if scope != "global" and not name:
                continue
            rec = self._read(scope, name)
            if rec is not None:
                label = {"global": "全体", "domain": f"分野:{name}", "skill": f"スキル:{name}"}[scope]
                return False, f"DISABLED({label}): {rec.get('reason', '')}"
        return True, ""

    def status(self) -> list[dict]:
        if not self.root.exists():
            return []
        out = []
        for p in sorted(self.root.glob("DISABLED*")):
            if p.is_file():
                try:
                    out.append(json.loads(p.read_text()))
                except (ValueError, OSError):
                    out.append({"scope": "unknown", "name": p.name, "reason": "(理由読取不可)"})
        return out

    def trip_domain_on_failure(self, domain: str, reason: str, now: float | None = None) -> str:
        """修正D: 障害時に分野を自動安全停止し、朝まとめ最上段用の一行を返す。"""
        self.trip("domain", domain, reason=reason, now=now)
        return f"⚠ 自動安全停止: 分野 {domain} を DISABLED 化({reason})。未確定の外部効果は照合が必要。"

    def morning_headlines(self) -> list[str]:
        """朝まとめ最上段に出す停止一覧(立っているもの全件)。"""
        return [f"⚠ 停止中: {r.get('scope')}:{r.get('name') or '全体'} ({r.get('reason', '')})"
                for r in self.status()]
