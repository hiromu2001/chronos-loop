"""INIT-00 契約v2 生成器 (レビュー判定 §5-2, §5-3)。

単一の正本 (MANIFEST + COMPONENTS) から以下を生成する:
- contracts/v2/manifest.yaml   (レビュー §5-2 の初期定義 + 28部品一覧)
- contracts/v2/manifest.json   (機械可読版。yaml と同内容)
- contracts/v2/transitions.json (工程121組・操作25組の期待結果)
- contracts/v2/components/<部品ID>/ の7ファイル
  (input.schema.json, output.schema.json, valid.json, invalid.json,
   expected.json, errors.json, mock.py)

生成物は手で編集しない。契約を変える場合はこの正本を直して再生成し、
ADR を残す (INIT-00 だけが契約を変更できる)。
実行: python3 -m agent_large.contracts.generate_v2  (ops/ から)
Public Core: 個人情報を含まない。サンプルは全て架空値。
"""
from __future__ import annotations

import json
import os

from .transitions import EFFECT_STATES, EFFECT_TRANSITIONS, STEP_STATES, STEP_TRANSITIONS

DOMAINS = ["research", "study", "routine", "schedule", "dev", "hobby", "career"]

# レビュー §5-2: INIT番号 -> 所有部品。全28部品を1つずつ割り当てる。
OWNERS = {
    "01": ["KRN-01"],
    "02": ["KRN-02", "KRN-05"],
    "03": ["AIR-01", "AIR-02", "AIR-03"],
    "04": ["OBS-01", "OBS-04"],
    "05": ["KRN-03", "KRN-04", "OBS-02"],
    "06": ["OBS-03"],
    "07": ["SAF-01", "SAF-02"],
    "08": ["SKL-01", "SKL-02", "SKL-03"],
    "09": ["UIX-01"],
    "10": ["PUB-01"],
    "14": ["VRF-01", "VRF-02", "VRF-03", "VRF-04"],
    "15": ["MEM-01", "MEM-02", "MEM-03", "MEM-04"],
    "16": ["DOM-01"],
}

# 部品仕様: id -> (名称, 入力 [(項目, 型, 架空サンプル)], 出力 [(項目, 型, 架空サンプル)])
# 型は JSON Schema の型名。サンプルは valid.json / expected.json の元になる。
COMPONENTS = {
    "KRN-01": ("統合状態台帳",
               [("task_id", "string", "task-example-1"), ("step", "string", "collect"),
                ("input_version", "string", "0" * 64), ("to_state", "string", "claimed")],
               [("run_id", "string", "run-example-1"), ("state", "string", "claimed"),
                ("revision", "integer", 1)]),
    "KRN-02": ("世代リース排他",
               [("resource", "string", "resource-example"), ("owner_id", "string", "worker-a"),
                ("ttl_seconds", "integer", 300)],
               [("lease_id", "string", "lease-example-1"), ("epoch", "integer", 1),
                ("expires_at", "string", "2030-01-01T00:05:00Z")]),
    "KRN-03": ("目標DAG分解・次目標逆算",
               [("goal_id", "string", "goal-example-1"), ("deadline", "string", "2030-02-01"),
                ("constraints", "object", {"max_parallel": 3})],
               [("steps", "array", ["step-a", "step-b"]), ("ready_steps", "array", ["step-a"])]),
    "KRN-04": ("分野横断優先度調停",
               [("candidates", "array", [{"task_id": "task-example-1", "deadline_days": 3}]),
                ("resource_budget", "object", {"core_hours": 4})],
               [("ranked_task_ids", "array", ["task-example-1"]),
                ("scores", "object", {"task-example-1": 1.5})]),
    "KRN-05": ("二相冪等ランナー",
               [("run_key", "object", {"domain": "dev", "task_id": "task-example-1",
                                       "step": "collect", "input_version": "0" * 64}),
                ("effect_key", "object", {"scope": "local", "target": "example",
                                          "operation": "write", "occurrence_id": "occ-1"})],
               [("status", "string", "confirmed"), ("deduplicated", "boolean", False)]),
    "OBS-01": ("差分監視ポーラー",
               [("target_id", "string", "watch-example-1"),
                ("previous_digest", "string", "a" * 64), ("current_digest", "string", "b" * 64)],
               [("changed", "boolean", True), ("event_kind", "string", "changed")]),
    "OBS-02": ("分岐先回り生成",
               [("waiting_task_id", "string", "task-example-1"),
                ("wait_reason", "string", "blocked-judge"),
                ("branches", "array", ["branch-a", "branch-b"])],
               [("frontload_steps", "array", ["prep-a"]), ("branch", "string", "branch-a")]),
    "OBS-03": ("夜間自律・通知抑制",
               [("now_utc", "string", "2030-01-01T15:00:00Z"),
                ("quiet_window", "object", {"start": "22:00", "end": "06:00"}),
                ("pending_events", "array", ["event-example-1"])],
               [("notify_now", "boolean", False), ("deferred_events", "array", ["event-example-1"])]),
    "OBS-04": ("転記ゼロ取込",
               [("raw_text", "string", "example record 42"), ("source_kind", "string", "text")],
               [("record", "object", {"value": 42}), ("confidence", "number", 0.95),
                ("needs_confirmation", "boolean", False)]),
    "VRF-01": ("証拠・成果物完了検査",
               [("run_id", "string", "run-example-1"), ("artifact_ref", "string", "out/example.json"),
                ("sha256", "string", "c" * 64), ("bytes", "integer", 128)],
               [("verdict", "string", "verified"), ("evidence_ok", "boolean", True)]),
    "VRF-02": ("分野別不変制約検査",
               [("domain", "string", "schedule"),
                ("candidate", "object", {"violations": 0}),
                ("rules_version", "string", "rules-v1")],
               [("ok", "boolean", True), ("violations", "array", [])]),
    "VRF-03": ("シャドウ・リプレイ評価",
               [("candidate_id", "string", "candidate-example-1"),
                ("replay_cases", "array", ["case-a", "case-b"])],
               [("passed_cases", "integer", 2), ("failed_cases", "integer", 0),
                ("promotable", "boolean", True)]),
    "VRF-04": ("出力品質・整合性検査",
               [("report_text", "string", "件名: 例\n結論: 完了"),
                ("required_sections", "array", ["件名", "結論"])],
               [("ok", "boolean", True), ("findings", "array", [])]),
    "MEM-01": ("4層記憶ストア",
               [("layer", "string", "episodic"), ("key", "string", "example-key"),
                ("value", "object", {"note": "example"})],
               [("stored", "boolean", True), ("revision", "integer", 1)]),
    "MEM-02": ("好み・判断傾向学習",
               [("history", "array", [{"choice": "option-a", "adopted": True}]),
                ("question", "string", "which option")],
               [("tendency", "object", {"option-a": 0.8}), ("confidence", "number", 0.7)]),
    "MEM-03": ("失敗原因分析",
               [("cause_key", "string", "example-cause"), ("failure_count", "integer", 3)],
               [("root_cause", "string", "example-cause"), ("escalate", "boolean", True),
                ("next_action", "string", "promote-owner")]),
    "MEM-04": ("自己改善・ルール格上げ提案",
               [("feedback_id", "string", "FB-EXAMPLE"), ("occurrences", "integer", 2)],
               [("proposal", "object", {"canonical_patch": "example", "trigger_row": "example",
                                        "execution_path": "example"}),
                ("needs_approval", "boolean", True)]),
    "AIR-01": ("外部AIルーティング・判定連鎖",
               [("task_kind", "string", "judgment"), ("prompt_ref", "string", "prompt-example-1"),
                ("chain", "array", ["primary", "fallback"])],
               [("chosen_route", "string", "primary"), ("answer_ref", "string", "answer-example-1"),
                ("fallback_used", "boolean", False)]),
    "AIR-02": ("資源プール管理",
               [("pool_id", "string", "pool-example"), ("requested_units", "integer", 10)],
               [("reserved_units", "integer", 10), ("remaining_units", "integer", 90),
                ("exhausted", "boolean", False)]),
    "AIR-03": ("外部AI相互批評・合議",
               [("topic", "string", "example design"), ("participants", "array", ["designer", "critic"])],
               [("consensus", "string", "adopt-with-conditions"),
                ("transcript_ref", "string", "dialogue-example-1")]),
    "SKL-01": ("GitHubスキル定期探索",
               [("query", "string", "example skill"), ("max_candidates", "integer", 5)],
               [("candidates", "array", [{"name": "example-skill", "license": "MIT"}])]),
    "SKL-02": ("スキル審査 (ライセンス・権限)",
               [("candidate", "object", {"name": "example-skill", "license": "MIT"}),
                ("requested_permissions", "array", ["read-local-files"])],
               [("verdict", "string", "pass-to-isolated-test"), ("reasons", "array", [])]),
    "SKL-03": ("スキル隔離試験・旧版復帰",
               [("candidate_id", "string", "skill-example-1"),
                ("test_cases", "array", ["case-a"])],
               [("passed", "boolean", True), ("rollback_ready", "boolean", True),
                ("production_activated", "boolean", False)]),
    "SAF-01": ("越境ゲート・承認束縛",
               [("operation", "string", "local_compute"),
                ("payload_sha256", "string", "d" * 64)],
               [("decision", "string", "ALLOW"), ("category", "string", "local")]),
    "SAF-02": ("停止・復旧管理",
               [("scope", "string", "domain:dev"), ("action", "string", "disable")],
               [("disabled", "boolean", True), ("stop_generation", "integer", 1)]),
    "DOM-01": ("7分野アダプタ",
               [("domain", "string", "dev"),
                ("observation", "object", {"kind": "example", "value": 1})],
               [("next_steps", "array", ["step-example-1"]), ("domain", "string", "dev")]),
    "UIX-01": ("一覧画面・分野別通知",
               [("domains", "array", DOMAINS), ("events", "array", ["event-example-1"])],
               [("dashboard_ref", "string", "dashboard-example-1"),
                ("notifications", "array", [])]),
    "PUB-01": ("公開基盤・個人情報隔離",
               [("source_ref", "string", "core/example"),
                ("scan_rules_version", "string", "scan-v1")],
               [("clean", "boolean", True), ("findings", "array", []),
                ("published", "boolean", False)]),
}

MANIFEST = {
    "version": 2,
    "domains": DOMAINS,
    "owners": OWNERS,
    "components": sorted(COMPONENTS),
    "run_key": ["domain", "task_id", "step", "input_version"],
    "effect_key": ["scope", "target", "operation", "occurrence_id"],
    "fence": ["lineage", "task_epoch", "resource_epoch", "owner_id",
              "revision", "stop_generation"],
    "evidence": ["run_id", "attempt_no", "input_version", "spec_hash", "kind",
                 "artifact_ref", "sha256", "bytes", "verifier_version", "verdict"],
    "allow": ["local_compute", "isolated_write", "local_verify",
              "local_render", "offline_replay"],
    "max_attempts_per_cause": 3,
    "max_depth": 6,
    "external_send": False,
    "production_activation": False,
    "common_event_required": [
        "contract_version", "event_id", "parent_event_id", "goal_id", "domain",
        "task_id", "step", "input_version", "occurred_at_utc", "observed_at_utc",
        "classification", "content_ref", "content_sha256",
    ],
    "component_contract_files": [
        "input.schema.json", "output.schema.json", "valid.json", "invalid.json",
        "expected.json", "errors.json", "mock.py",
    ],
}

# 全部分共通の失敗分類 (errors.json)。retryable は同一原因の上限内でのみ有効。
COMMON_ERRORS = [
    {"code": "invalid_input", "retryable": False,
     "description": "入力が input.schema.json に適合しない"},
    {"code": "unknown_contract_version", "retryable": False,
     "description": "未知の契約版・機密区分は拒否する"},
    {"code": "stale_fence", "retryable": False,
     "description": "旧世代 (fence 不一致) の書込みは拒否し変更0"},
    {"code": "duplicate_effect", "retryable": False,
     "description": "同一 effect_key・異なる内容は競合として拒否"},
    {"code": "unknown_outcome", "retryable": False,
     "description": "成否不明は再実行せず照合 (reconciling) へ回す"},
    {"code": "transient_local_failure", "retryable": True,
     "description": "一時的なローカル失敗。同一原因は max_attempts_per_cause まで"},
    {"code": "gate_hold", "retryable": False,
     "description": "越境操作はユーザー承認ゲートで保留する"},
    {"code": "hard_deny", "retryable": False,
     "description": "持ち出し禁止データ・禁止操作は即時拒否"},
]


def _schema(component_id, kind, fields):
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"{component_id} {kind}",
        "type": "object",
        "additionalProperties": False,
        "required": [name for name, _t, _s in fields],
        "properties": {name: {"type": typ} for name, typ, _s in fields},
    }


def _mock_source(component_id, name, inputs, outputs):
    spec = {
        "component": component_id,
        "inputs": {n: t for n, t, _s in inputs},
        "outputs": {n: s for n, _t, s in outputs},
    }
    return (
        f'"""契約v2 模擬実装: {component_id} {name}。\n\n'
        "他部品の完成を待たずに単体テストするための契約準拠モック。\n"
        "入力が input.schema.json に適合しない場合は ValueError。\n"
        '生成物: 手で編集しない (contracts/generate_v2.py が正本)。\n"""\n'
        "from __future__ import annotations\n\n"
        f"SPEC = {spec!r}\n\n"
        "_TYPE_CHECKS = {\n"
        '    "string": lambda v: isinstance(v, str),\n'
        '    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),\n'
        '    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),\n'
        '    "boolean": lambda v: isinstance(v, bool),\n'
        '    "array": lambda v: isinstance(v, list),\n'
        '    "object": lambda v: isinstance(v, dict),\n'
        "}\n\n\n"
        "def run(payload):\n"
        "    if not isinstance(payload, dict):\n"
        '        raise ValueError("invalid_input: payload must be an object")\n'
        "    for field, typ in SPEC['inputs'].items():\n"
        "        if field not in payload:\n"
        "            raise ValueError(f'invalid_input: missing {field}')\n"
        "        if not _TYPE_CHECKS[typ](payload[field]):\n"
        "            raise ValueError(f'invalid_input: {field} must be {typ}')\n"
        "    extra = sorted(set(payload) - set(SPEC['inputs']))\n"
        "    if extra:\n"
        "        raise ValueError(f'invalid_input: unexpected {extra}')\n"
        "    return {'component': SPEC['component'], 'status': 'ok',\n"
        "            'outputs': dict(SPEC['outputs'])}\n"
    )


def _yaml_scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return str(value)


def _manifest_yaml():
    lines = [
        "# 目的　全28部品を1つずつ割り当て、7分野の実行契約を固定する",
        "# 背景　既存H04の状態名を継承し、旧入力版は書き換えない",
        "# 材料　ops/harness/ledger.py と schema.sql、架空データ",
        "# 生成物: contracts/generate_v2.py が正本。手で編集しない",
        f"version: {MANIFEST['version']}",
        "domains: [" + ", ".join(MANIFEST["domains"]) + "]",
        "",
        "owners:",
    ]
    for owner, comps in OWNERS.items():
        lines.append(f'  "{owner}": [' + ", ".join(comps) + "]")
    lines += ["", "components: [" + ", ".join(MANIFEST["components"]) + "]", ""]
    lines.append("# 出力　契約・実行記録・証拠の各識別子")
    lines.append("run_key: [" + ", ".join(MANIFEST["run_key"]) + "]")
    lines.append("effect_key: [" + ", ".join(MANIFEST["effect_key"]) + "]")
    lines.append("fence:")
    lines += [f"  - {item}" for item in MANIFEST["fence"]]
    lines.append("evidence:")
    lines += [f"  - {item}" for item in MANIFEST["evidence"]]
    lines.append("common_event_required:")
    lines += [f"  - {item}" for item in MANIFEST["common_event_required"]]
    lines.append("component_contract_files:")
    lines += [f"  - {item}" for item in MANIFEST["component_contract_files"]]
    lines += ["", "# 制約　今夜の実行権限。記載のない操作は拒否", "allow:"]
    lines += [f"  - {item}" for item in MANIFEST["allow"]]
    lines += ["",
              f"max_attempts_per_cause: {MANIFEST['max_attempts_per_cause']}",
              f"max_depth: {MANIFEST['max_depth']}",
              f"external_send: {_yaml_scalar(MANIFEST['external_send'])}",
              f"production_activation: {_yaml_scalar(MANIFEST['production_activation'])}",
              ""]
    return "\n".join(lines)


def _json_text(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def build_artifacts():
    """相対パス -> 内容 の辞書を返す (書き込みはしない)。"""
    artifacts = {
        "manifest.yaml": _manifest_yaml(),
        "manifest.json": _json_text(MANIFEST),
        "transitions.json": _json_text({
            "step_states": list(STEP_STATES),
            "step_transitions": STEP_TRANSITIONS,
            "effect_states": list(EFFECT_STATES),
            "effect_transitions": EFFECT_TRANSITIONS,
        }),
    }
    for component_id, (name, inputs, outputs) in sorted(COMPONENTS.items()):
        base = f"components/{component_id}"
        valid = {n: s for n, _t, s in inputs}
        invalid = dict(valid)
        invalid.pop(inputs[0][0])  # 必須項目欠落 = 拒否対象
        expected = {"component": component_id, "status": "ok",
                    "outputs": {n: s for n, _t, s in outputs}}
        artifacts[f"{base}/input.schema.json"] = _json_text(
            _schema(component_id, "input", inputs))
        artifacts[f"{base}/output.schema.json"] = _json_text(
            _schema(component_id, "output", outputs))
        artifacts[f"{base}/valid.json"] = _json_text(valid)
        artifacts[f"{base}/invalid.json"] = _json_text(invalid)
        artifacts[f"{base}/expected.json"] = _json_text(expected)
        artifacts[f"{base}/errors.json"] = _json_text(
            {"component": component_id, "errors": COMMON_ERRORS})
        artifacts[f"{base}/mock.py"] = _mock_source(component_id, name, inputs, outputs)
    return artifacts


def main():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "v2")
    artifacts = build_artifacts()
    for relpath, content in sorted(artifacts.items()):
        path = os.path.join(root, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    print(f"generated {len(artifacts)} files under {root}")


if __name__ == "__main__":
    main()
