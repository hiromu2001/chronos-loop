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
        """停止世代を永続カウンタで単調増加させる（解除後も巻き戻らない）。

        カウンタファイルが存在するのに読めない場合は 0 へ戻さず失敗させる
        (P0-08: 停止世代不明を黙って処理しない)。"""
        counter = self.root / ".killswitch-generation"
        if self._present(counter):
            try:
                raw = counter.read_text(encoding="utf-8").strip()
                current = int(raw)
                if current < 0:
                    raise ValueError("negative generation")
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError("停止世代カウンタを読めないため保留") from exc
        else:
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

    def _counter_corrupt(self) -> bool:
        counter = self.root / ".killswitch-generation"
        if not self._present(counter):
            return False
        try:
            if int(counter.read_text(encoding="utf-8").strip()) < 0:
                return True
        except (OSError, ValueError, UnicodeDecodeError):
            return True
        return False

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

    def clear(self, scope: str, name: str = "", *,
              expected_generation: int | None = None) -> bool:
        """解除。trip と同じロックの下で行い、期待世代 (expected_generation) を
        必須とする。世代不明・不一致では解除しない (P0-08)。"""
        p = self._path(scope, name)
        if not self.root.exists():
            return False
        if expected_generation is None or isinstance(expected_generation, bool) \
                or not isinstance(expected_generation, int):
            raise ValueError("停止解除には expected_generation (整数) が必須")
        with open(self.root / ".killswitch.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not self._present(p):
                return False
            rec = self._read(scope, name)
            gen = rec.get("generation") if isinstance(rec, dict) else None
            if isinstance(gen, bool) or not isinstance(gen, int) \
                    or gen != expected_generation:
                return False
            p.unlink()
            return True

    @staticmethod
    def _present(p: Path) -> bool:
        """停止ファイルの有無。確認できない (権限・I/O) ときは「ある」とみなす。"""
        try:
            p.lstat()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True

    @staticmethod
    def _parse(raw_text: str, scope: str, name: str) -> dict:
        """停止ファイルの解釈。dict 以外 (null・配列・数値・文字列) や
        破損は「停止情報の形式不明」の停止として扱う (停止なしにしない)。"""
        try:
            data = json.loads(raw_text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        return {"scope": scope, "name": name, "reason": "(停止情報の形式不明)",
                "unreadable": True}

    def _read(self, scope: str, name: str = "") -> dict | None:
        p = self._path(scope, name)
        if not self._present(p):
            return None
        try:
            text = p.read_text()
        except (OSError, UnicodeDecodeError):
            return {"scope": scope, "name": name, "reason": "(理由読取不可)",
                    "unreadable": True}
        return self._parse(text, scope, name)

    def check(self, domain: str = "", skill: str = "", *,
              fullauto: bool = False,
              require_target: bool = False) -> tuple[bool, str]:
        """(実行可否, 理由)。全体 > 全自動 > 分野 > スキル の順で見る。

        fullauto=True は自動経路の判定で、DISABLED.fullauto も止める。
        手動の読取・復旧は fullauto=False のまま残す。起動時・選択時・
        実行直前の3点で呼ぶ想定。破損した停止ファイルも停止として扱う。"""
        # 停止世代カウンタが破損していれば、停止情報の整合が取れないので
        # 自動実行を止める (P0-08: 新規停止登録時だけでなく通常判定にも反映)。
        if fullauto and self._counter_corrupt():
            return False, "DISABLED(停止世代カウンタ破損): 保留"
        if require_target and not str(domain or "").strip():
            # 停止対象 (分野) を解決できない実行は、分野別の停止を確認できない
            # ので保留する。空の対象を停止判定から除外しない (Astra第5回)。
            return False, "DISABLED(停止対象不明): 分野を解決できない実行は保留"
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

    def check_automatic(self, domain: str = "", skill: str = "", *,
                        require_target: bool = False) -> tuple[bool, str]:
        """自動経路用（fullauto 停止を含む）。require_target=True は、停止対象
        (分野) を解決できない実行を保留にする。"""
        return self.check(domain, skill, fullauto=True,
                          require_target=require_target)

    def status(self) -> list[dict]:
        if not self.root.exists():
            return []
        out = []
        for p in sorted(self.root.glob("DISABLED*")):
            if p.is_file() or not self._present(p) is False:
                try:
                    rec = self._parse(p.read_text(), "unknown", p.name)
                except (OSError, UnicodeDecodeError):
                    rec = {"scope": "unknown", "name": p.name,
                           "reason": "(理由読取不可)", "unreadable": True}
                out.append(rec)
        return out

    def summary(self) -> dict:
        """全経路が共通で使う停止の要約。全体・全自動・不明/破損は「全体停止」。

        {"all": bool, "domains": [...], "skills": [...], "reason": str,
         "unreadable": bool}
        """
        all_stop, domains, skills, reasons, unreadable = False, [], [], [], False
        try:
            records = self.status()
        except OSError:
            records = [{"scope": "unknown", "reason": "(停止状態を読めない)",
                        "unreadable": True}]
        for rec in records:
            scope = rec.get("scope")
            reasons.append(str(rec.get("reason", "")))
            if rec.get("unreadable"):
                unreadable = True
            if scope == "domain" and rec.get("name") and not rec.get("unreadable"):
                domains.append(str(rec["name"]))
            elif scope == "skill" and rec.get("name") and not rec.get("unreadable"):
                skills.append(str(rec["name"]))
            else:  # global / fullauto / unknown / 破損
                all_stop = True
        return {"all": all_stop, "domains": sorted(set(domains)),
                "skills": sorted(set(skills)),
                "reason": "; ".join(r for r in reasons if r),
                "unreadable": unreadable}

    def trip_domain_on_failure(self, domain: str, reason: str, now: float | None = None) -> str:
        """修正D: 障害時に分野を自動安全停止し、朝まとめ最上段用の一行を返す。"""
        self.trip("domain", domain, reason=reason, now=now)
        return f"⚠ 自動安全停止: 分野 {domain} を DISABLED 化({reason})。未確定の外部効果は照合が必要。"

    def morning_headlines(self) -> list[str]:
        """朝まとめ最上段に出す停止一覧(立っているもの全件)。"""
        return [f"⚠ 停止中: {r.get('scope')}:{r.get('name') or '全体'} ({r.get('reason', '')})"
                for r in self.status()]
