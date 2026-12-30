"""R14-R16・第6節CLI・第7節移行の受け入れテスト（ローカルのみ・外部送信なし）。"""
import hashlib
import json
import time
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_large.domains.config_loader import (
    DomainConfigError, default_domain_config_dict, load_domain_config,
    parse_domain_config,
)
from agent_large.local_loop import doctor, init_root, run_once, status
from agent_large.migration import (
    MigrationError, migrate_ledger, restore_to_separate_path,
    schema_version_of, unresolved_effects,
)
from agent_large.prodshadow import (
    ShadowPreflightError, preflight_shadow, run_cycle, run_demo,
)


def cli(*args, cwd=ROOT):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-B", "-m", "agent_large", *args],
        cwd=cwd, env=env, text=True, capture_output=True, timeout=60)


def tree_hashes(root: Path):
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return out


class ConfigLoaderTest(unittest.TestCase):
    def test_example_matches_default_and_loads(self):
        example = json.loads(
            (ROOT / "config" / "domains.example.json").read_text("utf-8"))
        self.assertEqual(example["domains"],
                         default_domain_config_dict()["domains"])
        cfg = load_domain_config(ROOT / "config" / "domains.example.json")
        self.assertEqual(cfg.label("study"), "学習")
        self.assertEqual(set(cfg.adapters()), set(cfg.labels))

    def test_study_threshold_and_label_take_effect(self):
        raw = default_domain_config_dict()
        for entry in raw["domains"]:
            if entry["id"] == "study":
                entry["thresholds"]["pass_threshold"] = 0.8
                entry["label"] = "受験勉強"
        cfg = parse_domain_config(raw)
        self.assertEqual(cfg.label("study"), "受験勉強")
        obs = cfg.adapters()["study"].normalize(
            {"ts": 100, "planned_units": 40, "completed_units": 20,
             "total_units": 80, "deadline_ts": 432100, "mock_score": 0.7})
        actions = {p.action for p in cfg.adapters()["study"].propose(obs)}
        self.assertIn("focus_weak_areas", actions)
        self.assertNotIn("mock_gate_passed", actions)

    def test_rejects_duplicate_alias_unknown_and_unused(self):
        raw = default_domain_config_dict()
        raw["domains"].append(dict(raw["domains"][4], id="personal_dev"))
        with self.assertRaises(DomainConfigError):
            parse_domain_config(raw)
        raw = default_domain_config_dict()
        raw["domains"][0]["id"] = "unknown-domain"
        with self.assertRaises(DomainConfigError):
            parse_domain_config(raw)
        raw = default_domain_config_dict()
        for entry in raw["domains"]:
            if entry["id"] == "dev":
                entry["thresholds"] = {"budget": 10}
        with self.assertRaises(DomainConfigError) as ctx:
            parse_domain_config(raw)
        self.assertIn("削除", str(ctx.exception))
        raw = default_domain_config_dict()
        raw["domains"] = raw["domains"][:-1]
        with self.assertRaises(DomainConfigError):
            parse_domain_config(raw)

    def test_rejects_bad_threshold_values(self):
        for value in ("0.6", True, 1.5, float("nan")):
            raw = default_domain_config_dict()
            for entry in raw["domains"]:
                if entry["id"] == "study":
                    entry["thresholds"]["pass_threshold"] = value
            with self.subTest(value=value):
                with self.assertRaises(DomainConfigError):
                    parse_domain_config(raw)


class LocalCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "run-root"

    def init_example(self):
        result = cli("init", "--root", str(self.root), "--example", "research")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_doctor_read_only_and_status_missing(self):
        self.root.mkdir(parents=True)
        before = tree_hashes(self.root)
        result, code = doctor(self.root, probe=False)
        self.assertEqual(code, 0)
        self.assertFalse(result["initialized"])
        self.assertTrue(result["features"]["local_loop"]["available"])
        self.assertEqual(tree_hashes(self.root), before)
        missing = Path(self.tmp.name) / "missing"
        proc = cli("status", "--root", str(missing), "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(missing.exists())

    def test_acceptance_flow_and_rerun_no_duplicate(self):
        self.root.mkdir(parents=True)
        proc = cli("doctor", "--root", str(self.root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tree_hashes(self.root), {})
        self.init_example()
        config_bytes = (self.root / "config/domains.local.json").read_bytes()
        goals_bytes = (self.root / "private/goals.json").read_bytes()
        self.init_example()
        self.assertEqual((self.root / "config/domains.local.json").read_bytes(),
                         config_bytes)
        self.assertEqual((self.root / "private/goals.json").read_bytes(),
                         goals_bytes)

        before = tree_hashes(self.root)
        proc = cli("run", "--root", str(self.root), "--once", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("would_compare", proc.stdout)
        self.assertEqual(tree_hashes(self.root), before)

        proc = cli("run", "--root", str(self.root), "--once", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = json.loads(proc.stdout)
        self.assertEqual((first["executed"], first["done"],
                          first["waiting_for_user"],
                          first["needs_reconcile"]), (1, 1, 1, 0))

        proc = cli("status", "--root", str(self.root), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        st = json.loads(proc.stdout)
        for key in ("revision", "running", "done", "waiting_for_user",
                    "needs_reconcile", "disabled", "last_success_at",
                    "reports"):
            self.assertIn(key, st)
        self.assertEqual(len(st["reports"]), 4)
        morning = (self.root / "private/reports/digest-morning.md").read_text(
            "utf-8")
        self.assertIn("0.550から0.540", morning)
        self.assertIn("f2では0.010悪化", morning)
        self.assertIn("外部への提出は0件", morning)
        comparison = next((self.root / "private/artifacts").rglob(
            "comparison.json"))
        data = json.loads(comparison.read_text("utf-8"))
        self.assertAlmostEqual(data["baseline_mean"], 0.550)
        self.assertAlmostEqual(data["candidate_mean"], 0.540)
        self.assertAlmostEqual(data["delta"], -0.010)
        self.assertEqual((data["wins"], data["losses"]), (2, 1))

        proc = cli("run", "--root", str(self.root), "--once", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        second = json.loads(proc.stdout)
        self.assertEqual(second["executed"], 0)
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(second["done"], 1)
        self.assertEqual(second["waiting_for_user"], 1)

    def test_changed_input_new_version_supersedes_review(self):
        self.init_example()
        run_once(self.root)
        inbox = self.root / "private/inbox/exp-001.json"
        data = json.loads(inbox.read_text("utf-8"))
        data["folds"][1]["candidate"] = 0.58
        inbox.write_text(json.dumps(data), encoding="utf-8")
        result, code = run_once(self.root)
        self.assertEqual(code, 0)
        self.assertEqual(result["executed"], 1)
        self.assertEqual(result["done"], 2)
        self.assertEqual(result["waiting_for_user"], 1)
        summary = result["outcomes"][0]["summary"]
        self.assertAlmostEqual(summary["candidate_mean"], 0.530)
        self.assertAlmostEqual(summary["delta"], -0.020)
        self.assertEqual(summary["wins"], 3)
        comparisons = list((self.root / "private/artifacts").rglob(
            "comparison.json"))
        self.assertEqual(len(comparisons), 2)  # 前の比較を履歴として残す

    def test_invalid_input_not_confirmed(self):
        self.init_example()
        inbox = self.root / "private/inbox/exp-001.json"
        data = json.loads(inbox.read_text("utf-8"))
        data["folds"].append(dict(data["folds"][0]))
        inbox.write_text(json.dumps(data), encoding="utf-8")
        result, code = run_once(self.root)
        self.assertEqual(code, 1)
        self.assertEqual(result["executed"], 0)
        self.assertEqual(result["done"], 0)
        self.assertEqual(result["outcomes"][0]["outcome"], "invalid_input")
        self.assertIn("重複", result["outcomes"][0]["reason"])

    def test_parallel_run_executes_once(self):
        self.init_example()
        procs = [subprocess.Popen(
            [sys.executable, "-B", "-m", "agent_large", "run", "--root",
             str(self.root), "--once", "--json"],
            cwd=ROOT, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(2)]
        executed = 0
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            executed += json.loads(out)["executed"]
        self.assertEqual(executed, 1)
        st, _ = status(self.root)
        self.assertEqual((st["done"], st["waiting_for_user"]), (1, 1))

    def test_disabled_and_corrupt_stop_state(self):
        self.init_example()
        disabled = self.root / "private/disabled.json"
        disabled.write_text(json.dumps(
            {"all": True, "domains": [], "reason": "点検中"}), encoding="utf-8")
        result, code = run_once(self.root)
        self.assertEqual(code, 3)
        self.assertEqual(result["executed"], 0)
        morning = (self.root / "private/reports/digest-morning.md").read_text(
            "utf-8")
        self.assertIn("停止中", morning.splitlines()[2])
        disabled.write_text("{", encoding="utf-8")
        result, code = run_once(self.root)
        self.assertEqual(code, 3)
        self.assertEqual(result["executed"], 0)
        self.assertTrue(result["disabled"]["corrupt"])

    def test_unknown_handler_and_input_escape_rejected(self):
        init_root(self.root)
        goals = {"goals": [{"goal_id": "g", "domain": "research",
                            "steps": [{"step_id": "x", "handler": "shell",
                                       "depends_on": []}]}]}
        (self.root / "private/goals.json").write_text(
            json.dumps(goals), encoding="utf-8")
        proc = cli("run", "--root", str(self.root), "--once")
        self.assertEqual(proc.returncode, 2)
        goals["goals"][0]["steps"] = [{
            "step_id": "compare", "handler": "experiment_compare",
            "input_ref": "../outside.json", "depends_on": []}]
        (self.root / "private/goals.json").write_text(
            json.dumps(goals), encoding="utf-8")
        proc = cli("run", "--root", str(self.root), "--once")
        self.assertEqual(proc.returncode, 2)

    def test_crash_recovery_reconciles_without_rerun(self):
        # 成果物保存後・台帳確定前に落ちた状態: 照合だけで完了し再実行しない。
        from agent_large.kernel import Ledger, TwoPhaseRunner
        from agent_large.local_loop import (
            _effect_input, _load_goals, _paths, _pin_spec, _plans,
            _write_artifact)
        for mode, expected_executed in (("saved", 0), ("absent", 1)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "r"
                init_root(root, example="research")
                plan = _plans(root, _load_goals(root))[0]
                # 100秒前に落ちた処理を再現する (P0-01: 元のリースは失効済み)
                t0 = time.time() - 100
                ledger = Ledger(str(_paths(root)["ledger"]), clock=lambda: t0)
                runner = TwoPhaseRunner(ledger, clock=lambda: t0)
                crashed_lease = ledger.acquire_lease(
                    plan["task_id"], "crashed-worker", 10)
                ledger.create_task(
                    plan["task_id"], "比較", "research", state="ready",
                    payload={"goal_id": plan["goal"]["goal_id"],
                             "step_id": "compare",
                             "handler": "experiment_compare",
                             "input_version": plan["input_version"]})
                ledger.transition(plan["task_id"], "running")

                def boom():
                    if mode == "saved":
                        _write_artifact(root, plan)
                    raise TimeoutError()

                # 安全側更新 (PRE-C01): 実関数を登録してから local_only 実行
                runner.register_local_builtin("run", boom)

                # 実際の実行と同じく、実行開始と同時に完了条件を固定して落ちる
                # (P0-06: 結果を見てから固定する経路は無い)。
                # 安全側更新 (PRE-C02): 本番経路と同じく spec_hash も束縛する
                runner.run(plan["task_id"], _effect_input(plan), boom,
                           lease=crashed_lease, local_only=True,
                           spec_hash=plan["spec_hash"],
                           pin=_pin_spec(root, plan))
                result, code = run_once(root)
                self.assertEqual(code, 0)
                self.assertEqual(result["executed"], expected_executed)
                self.assertEqual((result["done"],
                                  result["waiting_for_user"]), (1, 1))

    def test_run_requires_once(self):
        self.init_example()
        proc = cli("run", "--root", str(self.root))
        self.assertEqual(proc.returncode, 2)


class SetupScriptTest(unittest.TestCase):
    def test_setup_twice_preserves_config_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            shutil.copytree(ROOT / "agent_large", root / "agent_large",
                            ignore=shutil.ignore_patterns("__pycache__"))
            (root / "config").mkdir(parents=True)
            shutil.copyfile(ROOT / "config/domains.example.json",
                            root / "config/domains.example.json")
            (root / "scripts").mkdir()
            shutil.copyfile(ROOT / "scripts/setup_muse.py",
                            root / "scripts/setup_muse.py")
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            for _ in range(2):
                proc = subprocess.run(
                    [sys.executable, "-B", "scripts/setup_muse.py",
                     "--skip-tests"], cwd=root, env=env, text=True,
                    capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                local = root / "config/domains.local.json"
                data = local.read_bytes()
            self.assertEqual(local.read_bytes(), data)
            cfg = json.loads(data)
            cfg["domains"][0]["thresholds"]["bogus"] = 1
            local.write_text(json.dumps(cfg), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", "scripts/setup_muse.py", "--skip-tests"],
                cwd=root, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("汎用設定では継続しません", proc.stdout)


class MigrationTest(unittest.TestCase):
    def make_old_db(self, path: Path):
        conn = sqlite3.connect(path)
        conn.executescript("""
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
            depends_on TEXT NOT NULL DEFAULT '[]', deadline REAL,
            expected_value REAL NOT NULL DEFAULT 1.0,
            burden_reduction REAL NOT NULL DEFAULT 1.0,
            cost REAL NOT NULL DEFAULT 1.0,
            payload TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE, ts REAL NOT NULL,
            component TEXT NOT NULL, type TEXT NOT NULL,
            task_id TEXT NOT NULL DEFAULT '', epoch INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL DEFAULT '{}', prev_hash TEXT NOT NULL,
            hash TEXT NOT NULL UNIQUE);
        CREATE TABLE leases (resource_id TEXT PRIMARY KEY,
            worker_id TEXT NOT NULL DEFAULT '', epoch INTEGER NOT NULL DEFAULT 0,
            token TEXT NOT NULL DEFAULT '', expires_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE effects (effect_key TEXT PRIMARY KEY,
            task_id TEXT NOT NULL, input_version TEXT NOT NULL,
            status TEXT NOT NULL, result TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            epoch INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL);
        """)
        for task_id, state in (("ready1", "ready"), ("done1", "done"),
                               ("gate1", "blocked-gate")):
            conn.execute(
                "INSERT INTO tasks(task_id,title,domain,state,created_at,"
                "updated_at) VALUES(?,?,'research',?,1,1)",
                (task_id, task_id, state))
        for key, status_, result in (
                ("k1", "confirmed", '{"id": "ok"}'), ("k2", "unknown", None),
                ("k3", "intent", None), ("k4", "failed", None)):
            conn.execute(
                "INSERT INTO effects VALUES(?,?,?,?,?,1,0,1,1)",
                (key, "ready1", "v1", status_, result))
        conn.execute(
            "INSERT INTO events(event_id,ts,component,type,payload,prev_hash,"
            "hash) VALUES('e1',1,'KRN-01','task_created','{}',?,?)",
            ("0" * 64, "a" * 64))
        conn.commit()
        conn.close()

    def test_migrate_twice_backup_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite"
            self.make_old_db(db)
            self.assertEqual(schema_version_of(db), 1)
            self.assertEqual(len(unresolved_effects(db)), 2)
            first = migrate_ledger(db, backup_dir=Path(tmp) / "backups",
                                   legacy_payloads=[{"seed": 7}])
            self.assertTrue(first["changed"])
            self.assertTrue(Path(first["backup"]).is_file())
            self.assertEqual(first["needs_reconcile"], 2)
            self.assertEqual(first["legacy_unverified_done"], 1)
            self.assertEqual(first["attempts_backfilled"], 4)
            self.assertEqual(first["legacy_mapped"], 1)
            self.assertEqual(schema_version_of(db), 2)
            backups = list((Path(tmp) / "backups").glob("*.sqlite"))
            second = migrate_ledger(db, backup_dir=Path(tmp) / "backups")
            self.assertFalse(second["changed"])
            self.assertIsNone(second["backup"])
            self.assertEqual(list((Path(tmp) / "backups").glob("*.sqlite")),
                             backups)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute(
                "SELECT result FROM effects WHERE effect_key='k1'"
            ).fetchone()[0], '{"id": "ok"}')
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM events").fetchone()[0], 1)
            conn.close()
            restored = Path(tmp) / "restored.sqlite"
            report = restore_to_separate_path(
                first["backup"], restored, current_db=db)
            self.assertEqual(report["integrity_check"], "ok")
            self.assertEqual(len(report["unresolved_in_backup"]), 2)
            with self.assertRaises(MigrationError):
                restore_to_separate_path(first["backup"], restored)

    def test_migrate_missing_db_does_not_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "nope.sqlite"
            with self.assertRaises(MigrationError):
                migrate_ledger(db)
            self.assertFalse(db.exists())


class ProdShadowPreflightTest(unittest.TestCase):
    def test_missing_reference_stops_before_replica(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops, state = Path(tmp) / "ops", Path(tmp) / "state"
            ops.mkdir()
            (ops / "work-queue.md").write_text(
                "- a | ready | 作業 | 次 | x | - | -\n", encoding="utf-8")
            with self.assertRaises(ShadowPreflightError) as ctx:
                preflight_shadow(ops)
            self.assertIn("demo", str(ctx.exception))
            with self.assertRaises(ShadowPreflightError):
                run_cycle(ops, state)
            self.assertFalse(state.exists())

    def test_demo_fixed_input_known_expected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_demo(Path(tmp) / "state")
            self.assertTrue(result["ok"])
            self.assertEqual(result["matched"], result["total"])
            self.assertGreater(result["total"], 0)


    def test_shadow_cli_demo_and_missing_reference_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "agent_large.prodshadow",
                 "demo", "--state", str(Path(tmp) / "state")],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("SHADOW_DEMO ok=1", proc.stdout)
            ops = Path(tmp) / "ops"; ops.mkdir()
            (ops / "work-queue.md").write_text(
                "- a | ready | 作業 | 次 | x | - | -\n", encoding="utf-8")
            state = Path(tmp) / "state2"
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "agent_large.prodshadow",
                 "cycle", "--ops", str(ops), "--state", str(state)],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("queue-advance.py", proc.stderr)
            self.assertFalse(state.exists())


class DependencyTest(unittest.TestCase):
    def test_yaml_missing_names_dependency_json_still_works(self):
        from agent_large.airoute.config import ConfigError, load_policy
        with mock.patch.dict(sys.modules, {"yaml": None}):
            with self.assertRaises(ConfigError) as ctx:
                load_policy("judge_chain_order: [a]\nmodels:\n  a: {model: x}\n")
            self.assertIn("PyYAML", str(ctx.exception))
            policy = load_policy(
                '{"judge_chain_order": ["a"], "models": {"a": {"model": "x"}}}')
            self.assertEqual(policy.judge_chain_order, ("a",))

    def test_isolation_probe_never_downgrades(self):
        from agent_large.skill import SandboxTester, audit_source, probe_isolation
        probe = probe_isolation()
        self.assertIn("available", probe)
        if probe["available"]:
            self.assertIn("net", probe["isolation"])
        else:
            self.assertTrue(probe["reason"])
            src = "print(1)\n"
            res = SandboxTester().run(
                src, audit_source(src, "MIT", ("fs:tmp",)),
                require_isolation=True)
            self.assertFalse(res.passed)
            self.assertEqual(res.isolation, "refused")


if __name__ == "__main__":
    unittest.main()
