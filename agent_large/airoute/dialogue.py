"""AIR-03 外部AI相互批評・合議エンジン。

参加者 (設計役・批評役など) の発言を構造化して回し、全員の発言全文を
保存する。要約で原文を置き換えない: サマリは「誰が何を批判し、どう
修正されたか」の抽出であり、原文ログへの参照を必ず伴う。
実行器は注入式 executor(participant, prompt) -> str。本モジュールは
外部AIを直接呼ばない。
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ..contracts.types import sha256_hex

ROLES = ("designer", "critic", "reviewer", "synthesizer")
MAX_ROUNDS = 5
MAX_PARTICIPANTS = 4


@dataclass(frozen=True)
class Participant:
    name: str
    model_key: str = ""
    role: str = "critic"
    effort: str = "high"

    def __post_init__(self):
        if self.role not in ROLES:
            raise ValueError(f"未知の役割: {self.role!r} (許容 {ROLES})")


@dataclass
class Utterance:
    round_no: int
    participant: str
    role: str
    model_key: str
    effort: str
    prompt: str
    text: str
    ts: float


@dataclass
class DialogueResult:
    dialogue_id: str
    topic: str
    utterances: list[Utterance] = field(default_factory=list)
    summary: str = ""
    log_path: str = ""
    log_sha256: str = ""
    final_text: str = ""      # 最終発言 (合意案) の原文

    def full_transcript(self) -> str:
        parts = [f"# 相互批評対話: {self.topic}", f"dialogue_id: {self.dialogue_id}", ""]
        for u in self.utterances:
            parts += [f"## Round {u.round_no} — {u.participant} ({u.role}, "
                      f"{u.model_key}/{u.effort})", "", u.text, ""]
        return "\n".join(parts)


_CRITIQUE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:批判|指摘|問題|critique)\s*[:：]\s*(.+)$",
                          re.MULTILINE | re.IGNORECASE)
_REVISION_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:修正|反映|改訂|revision)\s*[:：]\s*(.+)$",
                          re.MULTILINE | re.IGNORECASE)


def extract_summary(result: DialogueResult) -> str:
    """批判・修正サマリを決定的に抽出する (原文は別途全文保存)。"""
    lines = [f"対話サマリ: {result.topic}",
             f"参加者: {', '.join(dict.fromkeys(u.participant for u in result.utterances))}",
             f"発言数: {len(result.utterances)} (原文ログ参照必須)"]
    any_point = False
    for u in result.utterances:
        for label, regex in (("批判", _CRITIQUE_RE), ("修正", _REVISION_RE)):
            for point in regex.findall(u.text):
                lines.append(f"- [{label}] {u.participant} (R{u.round_no}): {point.strip()}")
                any_point = True
    if not any_point:
        lines.append("- 構造化された批判/修正行なし (原文を確認すること)")
    return "\n".join(lines)


class DialogueHeld(RuntimeError):
    """参加者の資源・実行可否判定で保留。呼出は行っていない。"""

    def __init__(self, participant: str, reason: str, result=None):
        super().__init__(f"dialogue held: {participant}: {reason}")
        self.participant, self.reason, self.result = participant, reason, result


class DialogueEngine:
    def __init__(self, executor, *, log_dir=None, clock=time.time,
                 summarizer=None, pool=None, cost_pct: float = 0.0,
                 participant_check=None):
        if executor is None:
            raise ValueError("実行器 (executor) の注入が必要")
        self._executor = executor
        self.log_dir = Path(log_dir) if log_dir else None
        self._clock = clock
        self._summarizer = summarizer  # 任意: callable(DialogueResult)->str
        # Router と同じ資源管理: pool 指定時は費用0でもロック/上限を
        # 参加者ごとに呼出直前に確認し、不可なら呼ばずに保留する。
        self.pool = pool
        self.cost_pct = cost_pct
        # 任意: callable(Participant)->bool|(bool,reason)
        self._participant_check = participant_check

    def run(self, topic: str, participants, *, rounds: int = 2,
            constraints: str = "", seed_text: str = "") -> DialogueResult:
        participants = list(participants)
        if not 2 <= len(participants) <= MAX_PARTICIPANTS:
            raise ValueError(f"参加者は 2〜{MAX_PARTICIPANTS} 名: {len(participants)}")
        if len({p.name for p in participants}) != len(participants):
            raise ValueError("参加者名が重複")
        if not 1 <= rounds <= MAX_ROUNDS:
            raise ValueError(f"rounds は 1〜{MAX_ROUNDS}: {rounds}")
        result = DialogueResult(dialogue_id=uuid.uuid4().hex, topic=topic)
        history: list[Utterance] = []
        for round_no in range(1, rounds + 1):
            for p in participants:
                prompt = self._build_prompt(topic, constraints, seed_text,
                                            history, p, round_no, rounds)
                if self._participant_check is not None:
                    verdict = self._participant_check(p)
                    ok, reason = (verdict if isinstance(verdict, tuple)
                                  else (bool(verdict), "participant_check"))
                    if not ok:
                        raise DialogueHeld(p.name, str(reason), result)
                if self.pool is not None and p.model_key:
                    decision = self.pool.can_use(
                        p.model_key, cost_pct=self.cost_pct, now=self._clock())
                    if not decision.allowed:
                        raise DialogueHeld(p.name, decision.reason, result)
                text = str(self._executor(p, prompt))
                if self.pool is not None and p.model_key and self.cost_pct:
                    self.pool.consume(p.model_key, cost_pct=self.cost_pct)
                utterance = Utterance(round_no=round_no, participant=p.name,
                                      role=p.role, model_key=p.model_key,
                                      effort=p.effort, prompt=prompt, text=text,
                                      ts=self._clock())
                history.append(utterance)
                result.utterances.append(utterance)
        result.final_text = result.utterances[-1].text if result.utterances else ""
        result.summary = (self._summarizer(result) if self._summarizer
                          else extract_summary(result))
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / f"dialogue-{result.dialogue_id}.md"
            body = result.full_transcript() + "\n## サマリ (原文の代替ではない)\n\n" \
                + result.summary + "\n"
            log_path.write_text(body, encoding="utf-8")
            result.log_path = str(log_path)
            result.log_sha256 = sha256_hex(body.encode())
        return result

    @staticmethod
    def _build_prompt(topic, constraints, seed_text, history, participant,
                      round_no, rounds) -> str:
        lines = [f"テーマ: {topic}"]
        if constraints:
            lines.append(f"制約: {constraints}")
        if seed_text and round_no == 1 and not history:
            lines.append(f"初期案:\n{seed_text}")
        if history:
            lines.append("これまでの発言 (全文):")
            for u in history:
                lines.append(f"[{u.participant}/{u.role} R{u.round_no}]\n{u.text}")
        instruction = {
            "designer": "案を提示・改訂せよ。修正点は「修正: ...」の行で明示せよ。",
            "critic": "具体的に批判せよ。各指摘は「批判: ...」の行で明示せよ。",
            "reviewer": "検証し、問題は「批判: ...」、反映は「修正: ...」で明示せよ。",
            "synthesizer": "合意案をまとめよ。取り込んだ修正は「修正: ...」で明示せよ。",
        }[participant.role]
        lines.append(f"あなたは {participant.name} ({participant.role})、"
                     f"Round {round_no}/{rounds}。{instruction}")
        return "\n\n".join(lines)
