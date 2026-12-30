"""事前監査反例 PRE-C01〜C11 の回帰テスト (敵対的監査で再現確認済み)。"""
import copy
import dataclasses
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_large.airoute import consent
from agent_large.airoute.adapters import ExecutorResult, UnknownResultError
from agent_large.airoute.journal import OperationJournal
from agent_large.airoute.resources import FileResourcePool, ResourcePool
from agent_large.airoute.workflow import StageWorkflow
from agent_large.kernel.ledger import EvidenceRequired, InvalidTransition, Ledger
from agent_large.kernel.runner import DefinitiveFailure, NotApplied, TwoPhaseRunner
from agent_large.publish.excludes import _REPO_ROOT, private_store_path
from agent_large.skill import (
    SandboxTester, SkillCandidate, SkillRegistry, audit_source, bundle_digest,
    probe_isolation)
from agent_large.ui import atomic
from agent_large.ui.atomic import PublishError, publish_set, read_published_set

NOW = 1_800_000_000.0


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)


class PreC01(Tmp):
    def test_tuple_registration_cannot_run_arbitrary_fn(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        lease = led.acquire_lease("res", "w", 600, now=NOW)
        runner = TwoPhaseRunner(led, clock=lambda: NOW,
                                local_builtin_steps=("run",))
        calls = []

        def arbitrary():
            calls.append(1)
            raise RuntimeError("dropped")

        with self.assertRaises(ValueError):
            runner.run("t", "v1", arbitrary, local_only=True, lease=lease)
        self.assertEqual(calls, [])

    def test_unknown_cannot_be_unapplied_with_name_only_runner(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        lease = led.acquire_lease("res", "w", 10, now=NOW)

        def builtin():
            raise RuntimeError("dropped")

        runner = TwoPhaseRunner(led, clock=lambda: NOW,
                                local_builtin_steps={"run": builtin})
        runner.run("t", "v1", builtin, local_only=True, lease=lease)
        eff = runner.get_effect("t", "v1")
        self.assertEqual(eff["status"], "unknown")
        # 新リース世代でも、工程名だけ登録のランナーでは未適用化できない
        new_lease = led.acquire_lease("res", "w2", 600, now=NOW + 100)
        name_only = TwoPhaseRunner(led, clock=lambda: NOW + 100,
                                   local_builtin_steps=("run",))
        proof = NotApplied.for_effect("local_artifact_absent", "absent", eff)
        rec = name_only.reconcile("t", "v1", lambda: proof, lease=new_lease)
        self.assertFalse(rec["reconciled"])
        self.assertEqual(rec["status"], "unknown")
        # 実関数を登録したランナーでは未適用化できる
        rec2 = runner.reconcile("t", "v1", lambda: proof, lease=new_lease)
        self.assertTrue(rec2["reconciled"])
        self.assertEqual(rec2["status"], "failed")


class PreC02(Tmp):
    def _evidence(self, led, attempt):
        body = b"chosen-after"
        path = self.root / "out.txt"
        path.write_bytes(body)
        return [{"path": str(path),
                 "sha256": hashlib.sha256(body).hexdigest(),
                 "size": len(body), "kind": "file", "verified": True,
                 "task_id": "t", "run_id": "r", "attempt_no": attempt,
                 "input_version": "v1", "spec_hash": "s"}]

    def test_pin_after_failed_is_rejected(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        runner = TwoPhaseRunner(led, clock=lambda: NOW)
        with self.assertRaises(DefinitiveFailure):
            runner.run("t", "v1",
                       lambda: (_ for _ in ()).throw(DefinitiveFailure("no")))
        with self.assertRaises(InvalidTransition):
            led.pin_run("t", run_id="r", attempt_no=1, input_version="v1",
                        spec_hash="s",
                        required=[{"path": "out.txt", "kind": "file"}])

    def test_unexecuted_pin_cannot_complete(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        led.pin_run("t", run_id="r", attempt_no=99, input_version="v1",
                    spec_hash="s",
                    required=[{"path": "out.txt", "kind": "file"}])
        with self.assertRaises(EvidenceRequired):
            led.transition("t", "done", evidence=self._evidence(led, 99))
        self.assertEqual(led.get_task("t")["state"], "running")

    def test_other_attempt_confirmed_cannot_complete(self):
        led = Ledger(str(self.root / "l.db"), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        # 試行1を pin 付きで実行・確定する
        TwoPhaseRunner(led, clock=lambda: NOW).run(
            "t", "v1", lambda: {"ok": True}, spec_hash="s",
            pin={"run_id": "r", "input_version": "v1", "spec_hash": "s",
                 "required": [{"path": "out.txt", "kind": "file"}]})
        # 試行2の pin を後から足しても、試行2の confirmed が無いため完了不可
        led.pin_run("t", run_id="r", attempt_no=2, input_version="v1",
                    spec_hash="s",
                    required=[{"path": "out.txt", "kind": "file"}])
        with self.assertRaises(EvidenceRequired):
            led.transition("t", "done", evidence=self._evidence(led, 2))
        self.assertEqual(led.get_task("t")["state"], "running")


def _profile():
    return {
        "schema_version": 1, "revision": 1, "allow_metered": False,
        "require_distinct_reviewer": False,
        "connections": {"one": {"adapter": "demo_one",
                                "billing": "subscription_only",
                                "enabled": True}},
        "candidates": {"a": {"connection": "one", "model": "model-a",
                             "enabled": True}},
        "roles": {"design": {"target": "a", "effort": "high",
                             "mode": "manual", "on_unavailable": "ask"},
                  "implementation": {"target": "a", "effort": "high",
                                     "mode": "manual",
                                     "on_unavailable": "ask"}}}


class _Store:
    def __init__(self):
        self.data = {}

    def load_consent(self):
        return self.data

    def save_consent(self, d):
        self.data = d


class WorkflowCase(Tmp):
    def make_wf(self, executor, *, profile=None, pending_store=None,
                supported_efforts=None, strict_order=False):
        profile = profile or _profile()
        store = _Store()
        consent.grant_consent(store, "send", ["one"], profile)
        auth = consent.ConsentAuthority(store, lambda: profile, user_id="u",
                                        clock=lambda: NOW)
        journal = OperationJournal(self.root / f"j-{id(executor)}.json",
                                   clock=lambda: NOW)
        return StageWorkflow(
            copy.deepcopy(profile), executors={"a": executor},
            runtime={"a": "ready"}, host=None, audit=[], send_approved=auth,
            journal=journal, pending_store=pending_store, user_id="u",
            vm_id="vm", vm_generation=1, now_fn=lambda: NOW,
            strict_order=strict_order, supported_efforts=supported_efforts)


class PreC03(WorkflowCase):
    def test_stage_id_change_does_not_resend_after_unknown(self):
        calls = []

        def exec_unknown(spec, prompt):
            calls.append(spec["stage_id"])
            if len(calls) == 1:
                raise UnknownResultError("unknown")
            return ExecutorResult(status="ok", answer="ok", sent=True)

        wf = self.make_wf(exec_unknown)
        r1 = wf.run_stage("design", "same prompt", job_id="job",
                          stage_id="s1", input_digest="d1")
        r2 = wf.run_stage("design", "same prompt", job_id="job",
                          stage_id="s2", input_digest="d1")
        self.assertEqual(r1["reason_code"], "unknown_result")
        self.assertEqual(r2["status"], "held")
        self.assertEqual(r2["reason_code"], "unknown_result")
        self.assertEqual(calls, ["s1"])

    def test_stage_id_change_does_not_resend_after_completion(self):
        calls = []

        def exec_ok(spec, prompt):
            calls.append(spec["stage_id"])
            return ExecutorResult(status="ok", answer="ok", sent=True)

        wf = self.make_wf(exec_ok)
        r1 = wf.run_stage("design", "same prompt", job_id="job",
                          stage_id="s1", input_digest="d1")
        r2 = wf.run_stage("design", "same prompt", job_id="job",
                          stage_id="s2", input_digest="d1")
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "held")
        self.assertEqual(calls, ["s1"])


class PreC04(WorkflowCase):
    def _valid_record(self, **over):
        rec = {"completion_id": "cmp-job-design-1", "seq": 1,
               "user_id": "u", "vm_id": "vm", "vm_generation": 1,
               "revision": 1, "input_digest": "d-design",
               "actual_target": "a", "model": "model-a",
               "connection": "one", "parent_completed_ids": {}}
        rec.update(over)
        return rec

    def test_foreign_or_incomplete_completion_does_not_release(self):
        variants = [
            {"user_id": "other"}, {"vm_id": "other-vm"},
            {"vm_generation": 999}, {"revision": 999},
            {"input_digest": ""}, {"model": "model-x"},
            {"connection": "other"}, {"actual_target": "zzz"},
            {"completion_id": ""}, {"parent_completed_ids": None},
        ]
        for over in variants:
            with self.subTest(over=over):
                calls = []

                def exec_ok(spec, prompt):
                    calls.append(spec["role"])
                    return ExecutorResult(status="ok", answer="ok", sent=True)

                pending = {"completed_stages": {
                    "job": {"design": self._valid_record(**over)}},
                    "requests": {}, "seq": 1}
                wf = self.make_wf(exec_ok, pending_store=pending,
                                  strict_order=True)
                r = wf.run_stage("implementation", "impl", job_id="job",
                                 input_digest="current")
                self.assertEqual(r["status"], "held")
                self.assertEqual(calls, [])

    def test_valid_completion_releases(self):
        calls = []

        def exec_ok(spec, prompt):
            calls.append(spec["role"])
            return ExecutorResult(status="ok", answer="ok", sent=True)

        pending = {"completed_stages": {
            "job": {"design": self._valid_record()}},
            "requests": {}, "seq": 1}
        wf = self.make_wf(exec_ok, pending_store=pending, strict_order=True)
        r = wf.run_stage("implementation", "impl", job_id="job",
                         input_digest="current")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(calls, ["implementation"])


class PreC05(Tmp):
    def test_bundle_omitted_audit_mismatch_and_replace_forgery(self):
        if not probe_isolation()["available"]:
            self.skipTest("bwrap unavailable")
        files = {"mod.py": "def add(a, b): return a + b\n"}
        audits = {p: audit_source(s, "MIT", ("fs:tmp",))
                  for p, s in files.items()}
        harness = "import mod; assert mod.add(1, 2) == 3\n"
        ha = audit_source(harness, "MIT", ("fs:tmp",))
        sha = "a" * 40
        cand = SkillCandidate(name="demo", repo="o/r", sha=sha, license="MIT",
                              declared_permissions=("fs:tmp",), gap="g",
                              burden_minutes_per_week=10, automation_rate=.5)
        sb = SandboxTester(timeout=20).run_files(files, harness, audits, ha,
                                                 candidate_sha=sha)
        self.assertTrue(sb.passed, sb.stderr)
        reg = SkillRegistry()
        tok_hash = hashlib.sha256(b"tok").hexdigest()
        # bundle_files 省略は拒否
        with self.assertRaises(PermissionError):
            reg.approval_card(cand, ha, sb,
                              expected_bundle_sha256=bundle_digest(files),
                              file_audits=audits,
                              card_approval_token_hash=tok_hash)
        # 実内容と異なる監査 (source_sha256 不一致) は拒否
        wrong = {"mod.py": audit_source("def add(a, b): return 999\n",
                                        "MIT", ("fs:tmp",))}
        with self.assertRaises(PermissionError):
            reg.approval_card(cand, ha, sb,
                              expected_bundle_sha256=bundle_digest(files),
                              file_audits=wrong, bundle_files=files,
                              card_approval_token_hash=tok_hash)
        # replace で候補SHA / bundle を差し替えた結果は拒否
        forged = dataclasses.replace(
            sb, candidate_sha="b" * 40,
            bundle_sha256=bundle_digest({"evil.py": "x = 1\n"}))
        cand_b = SkillCandidate(name="demo", repo="o/r", sha="b" * 40,
                                license="MIT",
                                declared_permissions=("fs:tmp",), gap="g",
                                burden_minutes_per_week=10,
                                automation_rate=.5)
        with self.assertRaises(PermissionError):
            reg.approval_card(
                cand_b, ha, forged,
                expected_bundle_sha256=bundle_digest({"evil.py": "x = 1\n"}),
                file_audits={"evil.py": audit_source("x = 1\n", "MIT",
                                                     ("fs:tmp",))},
                bundle_files={"evil.py": "x = 1\n"},
                card_approval_token_hash=tok_hash)
        # 正規カードでも activate 時の実ファイル省略は拒否
        card = reg.approval_card(cand, ha, sb,
                                 expected_bundle_sha256=bundle_digest(files),
                                 file_audits=audits, bundle_files=files,
                                 card_approval_token_hash=tok_hash,
                                 card_approver="test-user")
        self.assertTrue(card["file_sha256"])
        with self.assertRaises(PermissionError):
            reg.activate("demo", "tok", expected_sha=sha,
                         expected_bundle_sha256=bundle_digest(files),
                         card_id=card["card_id"])
        act = reg.activate("demo", "tok", expected_sha=sha,
                           expected_bundle_sha256=bundle_digest(files),
                           card_id=card["card_id"], bundle_files=files)
        self.assertEqual(act.status, "active")


class PreC06(Tmp):
    def _origin(self):
        origin = self.root / "origin.db"
        led = Ledger(str(origin), clock=lambda: NOW)
        led.create_task("t", "T", state="running")
        TwoPhaseRunner(led, clock=lambda: NOW).run(
            "t", "v1", lambda: {"ok": True}, spec_hash="s",
            pin={"run_id": "r", "input_version": "v1", "spec_hash": "s",
                 "required": [{"path": "out.txt", "kind": "file"}]})
        return origin

    def _copy(self, origin, name):
        dest = self.root / name
        src, dst = sqlite3.connect(str(origin)), sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return dest

    def test_manual_copy_is_unreconciled_and_tamper_fails(self):
        origin = self._origin()
        for name, sql in (
                ("copy-task.db", "UPDATE tasks SET title='tampered'"),
                ("copy-pin.db",
                 "UPDATE run_pins SET spec_hash='tampered'"),
                ("copy-ev.db",
                 "INSERT INTO evidence_records(task_id,sha256,bytes,"
                 "created_at) VALUES('t','" + "0" * 64 + "',1,0)")):
            with self.subTest(name=name):
                dest = self._copy(origin, name)
                restored = Ledger(str(dest), clock=lambda: NOW)
                self.assertTrue(restored.restore_unreconciled)
                con = sqlite3.connect(str(dest))
                con.execute(sql)
                con.commit()
                con.close()
                rec = restored.reconcile_restore(str(origin))
                self.assertFalse(rec["reconciled"])
                self.assertTrue(restored.restore_unreconciled)

    def test_missing_origin_id_and_self_reconcile_fail(self):
        origin = self._origin()
        dest = self._copy(origin, "copy.db")
        restored = Ledger(str(dest), clock=lambda: NOW)
        self.assertFalse(restored.reconcile_restore(str(dest))["reconciled"])
        # 元台帳ID欠落は照合成功にしない
        no_id = self._copy(origin, "origin-noid.db")
        con = sqlite3.connect(str(no_id))
        con.execute("DELETE FROM ledger_settings WHERE key='ledger_id'")
        con.commit()
        con.close()
        rec = restored.reconcile_restore(str(no_id))
        self.assertFalse(rec["reconciled"])
        self.assertIn("origin_ledger_id_missing", rec["differences"])


class PreC07(Tmp):
    def test_mark_cannot_unapply_unknown_without_evidence(self):
        j = OperationJournal(self.root / "j.json", clock=lambda: NOW)
        rsv = j.reserve("op", body_sha256="b", target="t")
        self.assertTrue(j.mark("op", "unknown", attempt=rsv["attempt"],
                               reservation_id=rsv["reservation_id"]))
        # 証拠なし mark not_sent / completed は拒否され再予約もできない
        self.assertFalse(j.mark("op", "not_sent", attempt=rsv["attempt"],
                                reservation_id=rsv["reservation_id"]))
        self.assertFalse(j.mark("op", "completed", attempt=rsv["attempt"],
                                reservation_id=rsv["reservation_id"]))
        self.assertEqual(j.reserve("op", body_sha256="b", target="t")["before"],
                         "unknown")

    def test_mark_requires_attempt_and_reservation(self):
        j = OperationJournal(self.root / "j.json", clock=lambda: NOW)
        j.reserve("op", body_sha256="b", target="t")
        with self.assertRaises(ValueError):
            j.mark("op", "not_sent")
        with self.assertRaises(ValueError):
            j.mark("op", "completed", attempt=1)


class PreC08(Tmp):
    def test_failed_publish_keeps_complete_set(self):
        out = self.root / "dash"
        publish_set(out, {"a.html": b"v1", "b.html": b"v1"})
        (out / "b.html").unlink()
        (out / "b.html").mkdir()
        with self.assertRaises(PublishError):
            publish_set(out, {"a.html": b"v2", "b.html": b"v2"})
        _, data = read_published_set(out)
        self.assertEqual(data, {"a.html": b"v1", "b.html": b"v1"})

    def test_post_switch_link_failure_rolls_back_current(self):
        out = self.root / "dash"
        publish_set(out, {"a.html": b"v1"})
        with mock.patch.object(atomic, "_ensure_link",
                               side_effect=OSError("link failed")):
            with self.assertRaises(OSError):
                publish_set(out, {"a.html": b"v2"})
        _, data = read_published_set(out)
        self.assertEqual(data, {"a.html": b"v1"})

    def test_read_traversal_rejected(self):
        out = self.root / "dash"
        publish_set(out, {"a.html": b"v1"})
        (self.root / "secret.txt").write_text("SECRET")
        for name in ("../../../secret.txt", "../secret.txt", "..\\secret.txt"):
            with self.assertRaises(PublishError):
                read_published_set(out, [name])


class PreC09(Tmp):
    def test_arbitrary_and_repo_paths_rejected(self):
        with self.assertRaises(ValueError):
            private_store_path(self.root / "public" / "x")
        with self.assertRaises(ValueError):
            private_store_path(_REPO_ROOT / "public-subdir")
        with self.assertRaises(ValueError):
            private_store_path(_REPO_ROOT / "public-subdir",
                               trusted_root=_REPO_ROOT)
        with self.assertRaises(ValueError):
            private_store_path(_REPO_ROOT / "dialogue-logs",
                               trusted_root=_REPO_ROOT)

    def test_symlink_escape_rejected(self):
        trusted = self.root / "trusted"
        trusted.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        link = trusted / "link"
        os.symlink(outside, link)
        with self.assertRaises(ValueError):
            private_store_path(link, trusted_root=trusted)
        ok = private_store_path(trusted / "x", trusted_root=trusted)
        self.assertEqual(ok.name, "dialogue-logs")


class PreC10(Tmp):
    def test_invalid_costs_rejected(self):
        pool = ResourcePool(clock=lambda: NOW)
        pool.upsert({"name": "x", "remaining_pct": 10, "floor_pct": 5})
        for bad in (-50, math.nan, math.inf, -math.inf, True, "1", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pool.reserve("x", cost_pct=bad)
                with self.assertRaises(ValueError):
                    pool.can_use("x", cost_pct=bad)
                with self.assertRaises(ValueError):
                    pool.consume("x", cost_pct=0, cost_units=bad)
        self.assertEqual(pool.get("x").remaining_pct, 10)

    def test_invalid_resource_and_persisted_pool_rejected(self):
        pool = ResourcePool(clock=lambda: NOW)
        for bad in ({"name": "x", "remaining_pct": 101},
                    {"name": "x", "remaining_pct": -1},
                    {"name": "x", "remaining_units": math.nan},
                    {"name": "x", "floor_pct": "5"}):
            with self.assertRaises(ValueError):
                pool.upsert(bad)
        path = self.root / "pool.json"
        path.write_text(json.dumps({
            "resources": {"x": {"name": "x", "remaining_pct": -50}},
            "reservations": {}}), encoding="utf-8")
        file_pool = FileResourcePool(path, clock=lambda: NOW)
        with self.assertRaises(RuntimeError):
            file_pool.get("x")
        path.write_text(json.dumps({
            "resources": {"x": {"name": "x", "remaining_pct": 50}},
            "reservations": {"r1": ["x", -5, 1]}}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            file_pool.get("x")


class PreC11(WorkflowCase):
    def test_unknown_adapter_effort_none_is_held(self):
        calls = []

        def exec_ok(spec, prompt):
            calls.append(spec)
            return ExecutorResult(status="ok", answer="ok", sent=True)

        profile = _profile()
        profile["roles"]["design"]["effort"] = None
        wf = self.make_wf(exec_ok, profile=profile,
                          supported_efforts={"other": ("low",)})
        r = wf.run_stage("design", "prompt", job_id="job",
                         input_digest="d1")
        self.assertEqual(r["status"], "held")
        self.assertEqual(r["reason_code"], "unsupported_effort")
        self.assertEqual(calls, [])
        self.assertFalse(wf._effort_supported("a", None))


if __name__ == "__main__":
    unittest.main()
