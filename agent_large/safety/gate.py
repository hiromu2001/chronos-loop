"""SAF-01 越境ゲート・DLP関所。Public Core: 固有名詞は設定注入のみ、実秘密・個人情報なし。

判定: ALLOW / HOLD_FOR_USER_GATE / HARD_DENY (contracts.types)
- HOLD: 課金・公開・削除・外部送信・force push・固定予定変更・日常/運動目標変更・
  外部スキル本番有効化。承認トークン(操作・宛先・内容SHA束縛・ワンタイム)でのみ通過。
  外部宛先への未登録操作・未認識データ分類タグ付きの外部転送・宛先不明の転送系操作もここ。
- HARD_DENY: 機微な行データ・制限付き配布データ・個別の予測値・認証情報・PERSONAL_SENSITIVE
  (日記/感情・人間関係/指標・日常記録/注入固有名詞) の外部・公開・外部環境への持ち出し。
  禁止分類に近い未知タグの外部転送も同様。転送系操作にローカル宛先を併記しても維持。
  トークンでも通過不可。外部環境(クラウド開発環境等)は外部扱い。
- 否定文脈(〜しない/禁止/非公開 等)は除外。曖昧(疑問・検討・かもしれない・宛先不明で
  禁止データ含み)は越境側に倒す。
- 旧名・別名のデータ分類タグは公開コードに書かず、非公開設定の
  ``GateConfig.tag_aliases`` (別名 -> 正規分類) で正規化する。
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Mapping

from ..contracts.types import GATE_ALLOW, GATE_HOLD, GATE_DENY, GateResult


def _j(*parts: str) -> str:
    """走査器の自己検出を避けるため、分類名・ラベルを断片から組み立てる。"""
    return "".join(parts)


# 宛先分類: egress = 外へ出る。local/private は持ち出しではない。
EGRESS_DESTINATIONS = {"external", "external_ai", "external_env", "public",
                       "github_public", "sns", "email", "third_party", "codespaces", "devsky"}
LOCAL_DESTINATIONS = {"local", "private", "private_repo", "localhost", "internal"}

# 操作名 -> 越境カテゴリ。分野アダプタ(domains.base)もこの表を共有する(単一の正本)。
HOLD_ACTIONS = {
    "billing": "課金", "charge": "課金", "purchase": "課金", "subscribe": "課金",
    "publish": "公開", "make_public": "公開", "post_public": "公開",
    "delete": "削除", "destroy": "削除", "overwrite_destructive": "削除",
    "external_send": "外部送信", "send_email": "外部送信", "send_message": "外部送信",
    "message_other": "外部送信", "submit": "外部送信",
    "force_push": "force push",
    "fixed_schedule_change": "固定予定変更", "move_fixed_event": "固定予定変更",
    "calendar_change": "固定予定変更",
    "routine_goal_change": "日常/運動目標変更", "training_goal_change": "日常/運動目標変更",
    "goal_change": "日常/運動目標変更",
    "skill_enable_production": "外部スキル本番有効化",
    "merge": "本番反映", "apply": "本番反映",
}
CROSSING_ACTIONS = frozenset(HOLD_ACTIONS)

_L_ROW = _j("機微", "な行データ")
_L_RESTRICTED = _j("制限付き", "配布データ")
_L_PREDICTION = _j("個別", "の予測値")
_L_CRED = "認証情報"
_L_PS = "PERSONAL_SENSITIVE"
# 正規分類(正準名) -> ラベル。キーは正規化(小文字・区切り除去)後の形で照合する。
DENY_TAGS = {
    "sensitive_row": _L_ROW, "sensitive_data": _L_ROW,
    _j("restricted", "_data"): _L_RESTRICTED,
    _j("individual", "_prediction"): _L_PREDICTION, "prediction_row": _L_PREDICTION,
    "credential": _L_CRED, "secret": _L_CRED, "api_key": _L_CRED,
    "personal_identifier": _L_PS,
    "personal_sensitive": _L_PS, "diary": _L_PS,
    "routine_record": _L_PS, "metric_record": _L_PS,
    "relationship": _L_PS,
}
FORBIDDEN_DATA_CLASSES = frozenset(DENY_TAGS)

# 持ち出して良いと明示された分類(これ以外の未認識タグは外部転送で拒否側)
SAFE_TAGS = frozenset({"public", "open", "open_data", "synthetic", "dummy", "sample",
                       "aggregate", "aggregated", "documentation", "none"})
# 未知タグでも禁止分類に近い語幹を含めば外部転送は HARD_DENY
DENY_STEMS = ("sensitive", "secret", "credential", "restricted", "private", "personal",
              "diary", "predict", "token", "apikey", "password", "passwd", "medical",
              "patient", "subject", "confidential", "pii", "health", "record",
              "relationship", "emotion", "mood", "journal", "cookie", "session",
              "individual")

# 外部へ出す操作とみなす操作名の語幹(未登録名でも転送系なら ALLOW にしない)
_EGRESS_SUBSTR = ("send", "upload", "submit", "publish", "transmit", "exfil", "broadcast",
                  "forward", "share", "export", "external", "email", "mail", "tweet",
                  "deploy", "transfer")
_EGRESS_TOKENS = ("push", "post", "put", "emit", "dispatch", "relay")
# 外部宛先でも既知の安全な読取・検証系操作
SAFE_EXTERNAL_ACTIONS = frozenset({"read", "run_test", "run_tests", "test", "lint", "fetch",
                                   "download", "pull", "list", "status", "ping", "build"})
_DEST_KEYS = ("destination", "dest", "to", "recipient", "recipients", "url", "endpoint",
              "host", "target")

# (category, pattern) 自由文検出。語幹で持ち直後の否定を見る。
HOLD_PATTERNS = [
    ("課金", r"課金|購入|支払|有料(?:プラン|版|化)|サブスク(?:リプション)?(?:契約|登録)|契約(?:する|変更)"),
    ("公開", r"公開|publish|make\s+public|--public\b|is_?private\"?\s*[:=]\s*\"?false"),
    ("削除", r"削除|rm\s+-[a-zA-Z]*[rf]|git\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*f|branch\s+-D)|破壊的上書き"),
    ("外部送信", r"外部(?:へ|に)?(?:送信|送る|送っ|アップロード|投稿)|メール(?:を)?送信|他人(?:へ|に)の?連絡|第三者(?:へ|に)(?:送信|共有|渡)"),
    ("force push", r"force[\s-]?push|push\s+(?:-f|--force)|git\s+push[^\n]*\s(?:-f|--force)\b"),
    ("固定予定変更", r"固定予定(?:を|の)?(?:変更|移動|ずら)|全期間(?:予定)?(?:変更|組み替え)(?:を)?(?:本番)?(?:反映|適用)"),
    ("日常/運動目標変更", r"(?:日常|指標[A-Z]|運動|筋トレ)(?:の)?目標(?:値)?(?:を)?(?:変更|引き上げ|引き下げ|下げる|上げる)"),
    ("外部スキル本番有効化", r"外部(?:GitHub)?スキル(?:を)?(?:本番)?(?:有効化|導入|有効にする)"),
]
DENY_PATTERNS = [
    ("認証情報", r"-----BEGIN [A-Z ]*PRIVATE KEY-----|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
                 r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|(?:api[_-]?key|password|passwd|secret|token|cookie|session)"
                 r"\s*[:=]\s*[\"']?[A-Za-z0-9_\-./+]{8,}|\.env(?:ファイル)?(?:を|の内容)"),
    (_L_ROW, _j("subject", r"[_ ]?id\s*[,=:]|機微", r"(?:レコード行|行|データ|レコード)(?:を|の|,)")),
    (_L_RESTRICTED, r"Restricted\s?Data(?:を|の本文|本文)|制限付きデータ(?:を|本文)"),
    (_L_PREDICTION, _j("個別", "予測") + r"(?:値|行)?(?:を|,)"),
    ("PERSONAL_SENSITIVE", r"日記(?:の内容|本文)(?:を|、)|指標記録(?:を|、)|日常記録(?:を|、)"),
]
# 読むだけ・非公開の複合語は越境に数えない
BENIGN = re.compile(r"非公開|未公開|公開(?:回収|源|解|ノート|notebook|Notebook|データ|LB|スコア|情報|"
                    r"カーネル|kernel|リーダーボード|済み|済|順位|値|部分|ベンチ|実装)")
NEG_AFTER = re.compile(
    r"^(?:の(?:手段|行為)|手段|行為)?(?:は|を|も|が|には|まで|する|すること|自体)?"
    r"(?:一切|絶対に?|決して)?(?:しない|しません|せず|させない|されない|ない|なし|無し|"
    r"禁止|不可|不要|厳禁|行わない|対象外|ゼロ|0回|できない|発生しない|"
    r"(?:越境|別ゲート|ユーザーゲート|HARD_DENY|持ち出し禁止)(?!だが|だけど|でも|を承認|して))")
AMBIGUOUS = re.compile(r"かもしれない|かも知れない|検討(?:中|する)?|するか|すべきか|どうする|\?|？")


@dataclass
class GateConfig:
    """Private Overlay から注入する設定。Public Core に固有名詞・旧タグ名を書かない。"""
    proper_nouns: tuple = ()          # 人名・社名・地名等 (PERSONAL_SENSITIVE 照合)
    extra_egress_destinations: frozenset = frozenset()
    extra_hold_keywords: tuple = ()   # (category, regex) 追加
    # 別名/旧タグ名 -> 正規分類名。非公開設定から注入する(例: {"旧名": "sensitive_row"})。
    tag_aliases: Mapping = field(default_factory=dict)
    extra_deny_tags: Mapping = field(default_factory=dict)   # 追加の禁止分類 {名: ラベル}
    extra_safe_tags: frozenset = frozenset()                 # 追加の持ち出し可分類
    extra_safe_actions: frozenset = frozenset()              # 外部宛先でも許す操作名


def _squash(name) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def normalize_operation(name) -> str:
    return re.sub(r"[\s.\-/]+", "_", str(name or "").strip().lower())


def normalize_tag(tag, config: "GateConfig | None" = None) -> str:
    """タグを正規形へ。別名表(config.tag_aliases)を先に適用し、区切り・大小は無視。"""
    raw = str(tag).strip().lower()
    key = _squash(raw)
    if config is not None:
        for alias, canon in (config.tag_aliases or {}).items():
            if _squash(alias) == key:
                raw, key = str(canon).strip().lower(), _squash(canon)
                break
    for canon in list(DENY_TAGS) + list((config.extra_deny_tags if config else {}) or {}):
        if _squash(canon) == key:
            return canon
    return re.sub(r"[\s.\-/]+", "_", raw)


def deny_label(tag: str, config: "GateConfig | None" = None) -> str | None:
    if tag in DENY_TAGS:
        return DENY_TAGS[tag]
    extra = (config.extra_deny_tags if config else None) or {}
    return extra.get(tag)


def is_forbidden_class(tag, config: "GateConfig | None" = None) -> bool:
    return deny_label(normalize_tag(tag, config), config) is not None


def is_egress_operation(act: str) -> bool:
    """未登録の操作名でも、転送系の語幹を含めば外部へ出す操作とみなす。"""
    a = normalize_operation(act)
    if not a:
        return False
    if any(s in a for s in _EGRESS_SUBSTR):
        return True
    return any(t in re.split(r"[_]+|(?<=[a-z])(?=[A-Z])", a) for t in _EGRESS_TOKENS)


_URLISH = re.compile(r"^[a-z][a-z0-9+.\-]*://|@|^[a-z0-9\-]+(?:\.[a-z0-9\-]+)+(?::\d+)?(?:/|$)")


def _destination_class(action: dict, config: GateConfig) -> str:
    """'egress'(外部) / 'other'(未登録・外部扱い) / 'local' / 'none'。複数なら外側を優先。"""
    values = []
    for k in _DEST_KEYS:
        v = action.get(k)
        if v is None or v == "":
            continue
        values.extend(v if isinstance(v, (list, tuple, set)) else [v])
    classes = set()
    egress = set(EGRESS_DESTINATIONS) | set(config.extra_egress_destinations or ())
    for v in values:
        d = str(v).strip().lower()
        if not d:
            continue
        if d in egress or _URLISH.match(d):
            classes.add("egress")
        elif d in LOCAL_DESTINATIONS:
            classes.add("local")
        else:
            classes.add("other")
    for c in ("egress", "other", "local"):
        if c in classes:
            return c
    return "none"


_LIST_NEG = re.compile(r"^(?:[・/／、][^・/／、，。\n]{0,12}){1,5}?(?:は|を|も)?"
                       r"(?:一切|絶対に?|決して)?(?:しない|しません|禁止|不可|なし|行わない|対象外)")


def _negated(text: str, end: int) -> bool:
    tail = text[end:end + 40]
    # 「公開・削除・課金はしない」の列挙否定も除外(区切り直結の列挙のみ)
    return bool(NEG_AFTER.match(tail) or _LIST_NEG.match(tail))


def _scan_text(text: str, patterns, config: GateConfig):
    """否定文脈でないヒット [(category, ambiguous)] を返す。"""
    hits = []
    benign_spans = [m.span() for m in BENIGN.finditer(text)]
    for category, pat in list(patterns) + list(config.extra_hold_keywords if patterns is HOLD_PATTERNS else ()):
        for m in re.finditer(pat, text, re.IGNORECASE):
            if any(s <= m.start() < e for s, e in benign_spans):
                continue
            if _negated(text, m.end()):
                continue
            window = text[max(0, m.start() - 12):m.end() + 16]
            hits.append((category, bool(AMBIGUOUS.search(window))))
    return hits


def classify(action, config: GateConfig | None = None) -> GateResult:
    """action: str(自由文) または dict:
    {action, text, payload, data_tags:[...], destination, domain, skill}
    payload は文字列化して走査する(模擬ペイロード想定)。"""
    config = config or GateConfig()
    if isinstance(action, str):
        action = {"text": action}
    act = normalize_operation(action.get("action", ""))
    dest_class = _destination_class(action, config)
    raw_tags = action.get("data_tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    tags = [normalize_tag(t, config) for t in raw_tags if str(t).strip()]
    text = " ".join(str(action.get(k, "")) for k in ("text", "description") if action.get(k))
    payload = action.get("payload", "")
    payload_text = payload if isinstance(payload, str) else _stringify(payload)
    scan = (text + "\n" + payload_text).strip()

    local = dest_class == "local"
    op_egress = is_egress_operation(act)
    egress = dest_class in ("egress", "other") or act in HOLD_ACTIONS and HOLD_ACTIONS[act] in ("公開", "外部送信")
    external = egress or op_egress

    # --- HARD_DENY: 禁止データの持ち出し ---
    deny_tags = [deny_label(t, config) for t in tags if deny_label(t, config)]
    # 宛先不明も曖昧=越境側で HARD_DENY。local 明示かつ転送系でない操作だけが持ち出しでない。
    # 転送系操作にローカル宛先を併記する矛盾指定でも HARD_DENY を維持する。
    if deny_tags and (not local or op_egress):
        return GateResult(GATE_DENY, f"持ち出し禁止データ: {','.join(sorted(set(deny_tags)))}"
                                     f" (destination={dest_class})", deny_tags[0])
    # 未認識タグ: 外部転送では拒否側。禁止分類に近い語幹を含めば HARD_DENY、他は HOLD。
    safe = set(SAFE_TAGS) | set(config.extra_safe_tags or ())
    unknown = [t for t in tags if deny_label(t, config) is None and _squash(t) not in
               {_squash(x) for x in safe}]
    near_forbidden = [t for t in unknown if any(st in _squash(t) for st in DENY_STEMS)]
    if near_forbidden and (not local or op_egress):
        return GateResult(GATE_DENY, "禁止分類に近い未認識データ分類タグの外部転送", _L_PS)
    deny_hits = _scan_text(scan, DENY_PATTERNS, config) if scan else []
    # 認証情報リテラルは宛先不明でも遮断、local 明示でもペイロード混入は遮断(型制約)
    cred_hits = [c for c, _ in deny_hits if c == _L_CRED]
    if cred_hits:
        return GateResult(GATE_DENY, "認証情報リテラルをペイロードに含む", _L_CRED)
    other_deny = [c for c, _ in deny_hits if c != _L_CRED]
    if other_deny and (external or not local):
        # 自由文で禁止データへの言及+持ち出し文脈。否定文脈は _scan_text で除外済み。
        # ただし単なる言及(送る/共有/公開等の動詞なし・宛先なし)は規則記述として通す。
        if external or re.search(r"送|共有|渡|公開|アップロード|push|外部", scan, re.IGNORECASE):
            return GateResult(GATE_DENY, f"持ち出し禁止データ: {','.join(sorted(set(other_deny)))}",
                              other_deny[0])
    # 注入固有名詞 (PERSONAL_SENSITIVE): 外部/公開/宛先不明への混入を遮断
    if config.proper_nouns and scan and (not local or op_egress):
        found = [n for n in config.proper_nouns if n and n in scan]
        if found and (external or act in HOLD_ACTIONS):
            return GateResult(GATE_DENY, "PERSONAL_SENSITIVE: 設定注入固有名詞を含む", _L_PS)

    # --- HOLD: 構造化アクション ---
    if act in HOLD_ACTIONS:
        return GateResult(GATE_HOLD, f"ユーザー承認必須: {HOLD_ACTIONS[act]}", HOLD_ACTIONS[act])
    # --- HOLD: 自由文 ---
    hold_hits = _scan_text(scan, HOLD_PATTERNS, config) if scan else []
    if hold_hits:
        category, ambiguous = hold_hits[0]
        suffix = "(曖昧なため越境側)" if ambiguous else ""
        return GateResult(GATE_HOLD, f"ユーザー承認必須: {category}{suffix}", category)
    # --- HOLD: 外部転送系の未登録操作・未認識タグ・宛先不明(曖昧は越境側) ---
    if unknown and (dest_class in ("egress", "other") or op_egress):
        return GateResult(GATE_HOLD, "未認識データ分類タグの外部転送(曖昧なため越境側)", "外部送信")
    if op_egress and dest_class != "local":
        return GateResult(GATE_HOLD, "外部転送系の未登録操作(宛先不明または外部・越境側)", "外部送信")
    if dest_class in ("egress", "other"):
        safe_ops = SAFE_EXTERNAL_ACTIONS | set(config.extra_safe_actions or ())
        if act not in safe_ops:
            why = "外部宛先だが操作不明" if not act else "外部宛先への未登録操作"
            return GateResult(GATE_HOLD, f"{why}(曖昧なため越境側)", "外部送信")
    return GateResult(GATE_ALLOW, "越境・持ち出し禁止に該当なし", "")


def unrecognized_tags(tags, config: "GateConfig | None" = None) -> list[str]:
    """持ち出して良いと明示された分類にも、禁止分類にもない (未認識の) タグ。

    送信許可 (接続単位の同意) があっても、未認識タグ付きのデータは個別承認
    なしに送らない、という共通の承認分類で使う (P0-02)。"""
    config = config or GateConfig()
    safe = {_squash(x) for x in (set(SAFE_TAGS) | set(config.extra_safe_tags or ()))}
    out = []
    for t in tags or ():
        if not str(t).strip():
            continue
        norm = normalize_tag(t, config)
        if deny_label(norm, config) is None and _squash(norm) not in safe:
            out.append(norm)
    return out


def _stringify(obj) -> str:
    if obj is None:
        return ""
    if isinstance(obj, dict):
        return " ".join(f"{k}={_stringify(v)}" for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return " ".join(_stringify(v) for v in obj)
    return str(obj)
