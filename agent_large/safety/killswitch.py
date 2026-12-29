"""SAF-02 多段階キルスイッチ: 全体 / 分野別 / スキル別 DISABLED ファイル。

root は呼び出し側指定。本モジュールは本番パスを決め打ちしない(テストは一時ディレクトリ)。
事前レビュー修正D: 睡眠中障害は通知の代わりに分野別 DISABLED を自動で立て、
朝まとめ最上段用の一行を返す(通知自体はしない)。
"""
from __future__ import annotations
import fcntl, json, os, re, time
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

    def _next_generation(self) -> int:
        """停止世代を永続カウンタで単調増加させる（解除後も巻き戻らない）。"""
        counter = self.root / ".killswitch-generation"
        try:
            current = int(counter.read_text(encoding="utf-8").strip() or 0)
        except (OSError, ValueError):
            current = 0
            for rec in self.status():
                gen = rec.get("generation")
                if isinstance(gen, int):
                    current = max(current, gen)
        generation = current + 1
        tmp = counter.with_name(f".{counter.name}.{os.getpid()}.tmp")
        tmp.write_text(str(generation), encoding="utf-8")
        os.replace(tmp, counter)
        return generation

    def trip(self, scope: str, name: str = "", reason: str = "", now: float | None = None) -> Path:
        """停止スイッチを立てる。既存なら理由を上書きせず初回を保持(冪等)。"""
        p = self._path(scope, name)
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".killswitch.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not p.exists():
                generation = self._next_generation()
                tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(
                    {"scope": scope, "name": name, "reason": reason,
                     "generation": generation,
                     "tripped_at": time.time() if now is None else now},
                    ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, p)
        return p

    def generation(self) -> int:
        """現在の停止世代（立っている停止の最大世代。なければ0）。"""
        gens = [r["generation"] for r in self.status()
                if isinstance(r.get("generation"), int)]
        return max(gens) if gens else 0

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

    def check(self, domain: str = "", skill: str = "", *,
              fullauto: bool = False) -> tuple[bool, str]:
        """(実行可否, 理由)。全体 > 全自動 > 分野 > スキル の順で見る。

        fullauto=True は自動経路の判定で、DISABLED.fullauto も止める。
        手動の読取・復旧は fullauto=False のまま残す。起動時・選択時・
        実行直前の3点で呼ぶ想定。破損した停止ファイルも停止として扱う。"""
        scopes = [("global", "")]
        if fullauto:
            scopes.append(("fullauto", ""))
        scopes += [("domain", domain), ("skill", skill)]
        for scope, name in scopes:
            if scope in ("domain", "skill") and not name:
                continue
            rec = self._read(scope, name)
            if rec is not None:
                label = {"global": "全体", "fullauto": "全自動",
                         "domain": f"分野:{name}",
                         "skill": f"スキル:{name}"}[scope]
                return False, f"DISABLED({label}): {rec.get('reason', '')}"
        return True, ""

    def check_automatic(self, domain: str = "", skill: str = "") -> tuple[bool, str]:
        """自動経路用（fullauto 停止を含む）。"""
        return self.check(domain, skill, fullauto=True)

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
