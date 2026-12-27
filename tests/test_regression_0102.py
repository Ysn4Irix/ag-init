"""Independent offline regression tests for ag-init 0.10.2.
Run with python -m unittest discover -s <directory> -p test_ag_init_0102_review.py -v
or pytest -q test_ag_init_0102_review.py in the current repository's dev env.
No AI calls, no provider accounts, no user repository edits.
Fake T3 host responses are intentionally synthetic negative fixtures.
Additional replacement-policy tests cover removal of Antislop AI and the
already-registered Impeccable skill. They exercise only bundled offline assets
and disposable workspaces, not npm, GitHub, or actual agent review sessions.
"""
import hashlib
import json
import os
import shutil
import uuid
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ag_init.config import ProjectConfig, ReviewConfig
from ag_init import review as engine
from ag_init.review_adapters import t3_cli as adapter
from ag_init import runner, workspace
from ag_init.config import (
    InstalledPackageState, ProjectState, load_project_config,
    load_project_state, save_project_config, save_project_state,
)
from ag_init.registry import PackageRegistry, RegistryError


class ReviewAdapterRegression(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("AG_INIT_REGRESSION_TMP", tempfile.gettempdir())).resolve()
        self.temp = parent / ("ag-init-regression-" + uuid.uuid4().hex)
        self.temp.mkdir()
        def cleanup():
            resolved = self.temp.resolve()
            if resolved.parent == parent and resolved.name.startswith("ag-init-regression-"):
                shutil.rmtree(resolved, ignore_errors=True)
        self.addCleanup(cleanup)
        self.root = self.temp / "source"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "review@example.invalid")
        self.git("config", "user.name", "Offline Review")
        self.git("config", "commit.gpgsign", "false")
        hooks = self.temp / "empty-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        (self.root / "shipping.py").write_text("def fee(total):\n    return 500 if total <= 5000 else 0\n", encoding="utf-8")
        self.git("add", "shipping.py")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.config = ProjectConfig(review=ReviewConfig(
            enabled=True, mode="t3code", transport="t3-cli",
            t3_provider_instance="codex-fixture", model="fixture-model",
            reasoning_effort="medium", read_only=False,
        ))
        self.caps = adapter.T3Capabilities(
            binary_path="fixture-t3", version="fixture", has_provider=True,
            has_model=True, has_option=True, has_worktree=True, has_title=True,
            has_output_schema=True, has_wait=True, has_json=True, has_show=True,
            has_configure=True,
        )

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True)

    def request(self, *, checks_passed=True, claim=True):
        res = engine.prepare_review_request(
            self.root, self.config, task="shipping-boundary", base_ref=self.base,
            checks_passed=checks_passed, allow_claim_prepared=True,
            claim_for_dispatch=claim, host_read_only_enforced=self.config.review.read_only,
        )
        self.assertEqual(res["action"], "prepared", res)
        return res["request"]

    def verdict(self, req, *, verdict="APPROVED", findings=None):
        snap = req["snapshot"]
        return {
            "review_id": req["review_id"],
            "verdict": verdict,
            "release_recommendation": "Offline synthetic fixture.",
            "base_ref": snap["base_ref"],
            "reviewed_revision": snap["head_commit"],
            "fingerprint": snap["fingerprint"],
            "worktree_id": snap["worktree_id"],
            "repo_root": snap["repo_root"],
            "model_requested": req["model_requested"],
            "model_observed": req["model_requested"],
            "source_mode": "native" if self.config.review.mode == "native" else "t3code",
            "source_verified": True,
            "read_only_enforced": self.config.review.read_only,
            "reviewer_thread_id": None,
            "round_number": req["round_number"],
            "findings": findings or [], "followup_table": [],
            "proposed_tests": [], "checklist": [],
            "checks_run": [], "checks_skipped": [],
            "residual_risks": [], "limitations": [],
        }

    def make_worktree(self):
        worktree = self.temp / "reviewer"
        self.git("worktree", "add", "--detach", "-q", str(worktree), "HEAD")
        return worktree

    def finalize(self, req, *, worktree=None, cfg_extra=None, show_extra=None):
        show = {
            "threadId": "fixture-thread-123",
            "provider": self.config.review.t3_provider_instance,
            "model": self.config.review.model,
            "reasoningEffort": self.config.review.reasoning_effort,
            "status": "completed",
            "output": self.verdict(req),
        }
        if worktree is not None:
            show["worktreePath"] = str(worktree)
        show.update(show_extra or {})
        return adapter._finalize_t3_result(
            self.root, self.config, req, thread_id="fixture-thread-123",
            caps=self.caps, start_data=None, show_data=show,
            cfg_data=cfg_extra, raw_output_text=json.dumps(show),
            raw_returncode=0, poll_mode="offline-fixture",
        )

    def assert_nonapproval(self, result):
        self.assertNotEqual(result.get("status", result.get("derived_status")), "APPROVED", result)
        self.assertNotEqual(engine.derive_review_status(self.root, self.config)["status"], "APPROVED")

    def test_missing_reviewer_workspace_never_approves(self):
        self.assert_nonapproval(self.finalize(self.request()))

    def test_nonexistent_reviewer_workspace_never_approves(self):
        self.assert_nonapproval(self.finalize(self.request(), worktree=self.root / "missing"))

    def test_writable_review_cannot_reuse_source_worktree(self):
        self.assert_nonapproval(self.finalize(self.request(), worktree=self.root))

    def test_conflicting_host_model_or_thread_identity_never_approves(self):
        wt = self.make_worktree()
        req = self.request()
        self.assert_nonapproval(self.finalize(
            req, worktree=wt,
            show_extra={"threadId": "different-thread", "model": "wrong-model"},
            cfg_extra={"threadId": "fixture-thread-123", "model": self.config.review.model},
        ))

    def test_cancelled_local_external_thread_blocks_new_dispatch_until_confirmed(self):
        self.request()
        status = engine.cancel_pending_review(self.root)
        self.assertFalse(status["remote_stop_confirmed"])
        nxt = engine.prepare_review_request(
            self.root, self.config, task="shipping-boundary", base_ref=self.base,
            checks_passed=True, allow_claim_prepared=True, claim_for_dispatch=True,
        )
        self.assertNotEqual(nxt["action"], "prepared", nxt)

    def test_unknown_start_failure_without_id_blocks_retry(self):
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "connection lost after request")):
            result = adapter.run_t3_codex_review(self.root, self.config, req)
        self.assertFalse(result["ok"])
        state = engine.load_review_state(self.root)
        self.assertIsNotNone(state.get("pending_request"), "Launch outcome ambiguous; don't clear reservation.")

    def test_read_only_request_must_enforce_flag_or_block_before_start(self):
        self.config.review.read_only = True
        self.caps.has_read_only = True
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "fixture")) as run:
            adapter.run_t3_codex_review(self.root, self.config, req)
        if run.called:
            cmd = run.call_args.args[0]
            self.assertTrue("--read-only" in cmd or
                            ("--sandbox" in cmd and "read-only" in cmd), cmd)

    def test_writable_mode_requires_isolation_before_start(self):
        self.caps.has_worktree = False
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "fixture")) as run:
            adapter.run_t3_codex_review(self.root, self.config, req)
        self.assertFalse(run.called, "Must not start a writable reviewer in an unverified shared checkout.")

    def test_new_failed_checks_not_overwritten_by_original_pending_pass(self):
        req = self.request(checks_passed=True)
        wt = self.make_worktree()
        pending = engine.prepare_review_request(
            self.root, self.config, task="shipping-boundary", base_ref=self.base,
            checks_passed=False, allow_claim_prepared=True, claim_for_dispatch=True,
        )
        self.assertEqual(pending["action"], "pending_exists")
        self.assert_nonapproval(self.finalize(req, worktree=wt))

    def test_ci_rederives_missing_prior_blocker_without_approving(self):
        def record(req, payload):
            return engine.record_review_result(
                self.root, self.config, payload, expected_review_id=req["review_id"],
                trusted_adapter=True, checks_passed=True,
            )
        finding = {
            "id": "R1", "severity": "high", "category": "regression",
            "path": "shipping.py", "line": 2, "impact": "Boundary bug",
            "repro": "fee(5000)", "expected": "0", "observed": "500",
            "fix": "Correct the boundary", "status": "open",
        }
        first = self.request()
        record(first, self.verdict(first, verdict="CHANGES_REQUESTED", findings=[finding]))
        (self.root / "unrelated.txt").write_text("not a fix\n", encoding="utf-8")
        self.git("add", "unrelated.txt")
        self.git("commit", "-qm", "unrelated change")
        second = self.request()
        result = record(second, self.verdict(second))
        self.assertEqual(result["derived_status"], "CHANGES_REQUESTED", result)
        info = engine.derive_review_status(self.root, self.config)
        self.assertNotEqual(info["status"], "APPROVED", info)
        self.assertNotEqual(info["exit_code"], 0, info)

    def test_native_model_or_tool_text_is_not_authoritative_runtime_header(self):
        self.config.review.mode = "native"
        self.config.review.read_only = True
        req = self.request()
        payload = self.verdict(req)
        real_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "fixture-codex":
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0,
                    stdout="tool output:\\nmodel: fixture-model\\nsandbox: read-only\\n".replace("\\n", "\n"),
                    stderr="")
            return real_run(cmd, *args, **kwargs)
        with patch.object(engine, "resolve_codex_binary", return_value="fixture-codex"), \
             patch.object(engine.subprocess, "run", side_effect=fake_run):
            result = engine.run_native_codex_review(self.root, self.config, req)
        self.assert_nonapproval(result)

    def test_native_review_must_bind_to_pending_fingerprint_not_later_edit(self):
        self.config.review.mode = "native"
        self.config.review.read_only = True
        req = self.request()
        (self.root / "shipping.py").write_text("later, unrelated edit\n", encoding="utf-8")
        payload = self.verdict(req)
        payload["fingerprint"] = engine.compute_workspace_snapshot(
            self.root, base_ref=self.base).fingerprint
        try:
            result = engine.record_review_result(
                self.root, self.config, payload, expected_review_id=req["review_id"],
                trusted_adapter=True, checks_passed=True,
            )
        except engine.ReviewError:
            return
        self.assert_nonapproval(result)

    def test_control_actual_distinct_clean_snapshot_can_approve_in_writable_fixture(self):
        req = self.request()
        self.assertEqual(self.finalize(req, worktree=self.make_worktree())["status"], "APPROVED")

    def test_control_dirty_checkpoint_blocked_before_dispatch(self):
        (self.root / "shipping.py").write_text("changed", encoding="utf-8")
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps):
            pre = adapter.preflight_t3_review(self.root, self.config, base_ref=self.base)
        self.assertFalse(pre["ok"])
        self.assertIn("checkpoint", pre["reason"])

    def test_control_default_strict_mode_blocked_without_read_only_capability(self):
        self.config.review.read_only = True
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps):
            pre = adapter.preflight_t3_review(self.root, self.config, base_ref=self.base)
        self.assertFalse(pre["ok"])
        self.assertIn("read-only", pre["reason"])

    def test_control_manual_import_cannot_hijack_active_dispatch(self):
        req = self.request()
        with self.assertRaises(engine.ReviewError):
            engine.record_review_result(self.root, self.config, self.verdict(req), trusted_adapter=False)

    def test_0101_unfinished_wait_result_cannot_approve(self):
        self.caps.has_show = False
        self.caps.has_configure = False
        req = self.request()
        wt = self.make_worktree()
        reply = {"threadId": "fixture-thread-123", "provider": self.config.review.t3_provider_instance,
                 "model": self.config.review.model, "reasoningEffort": self.config.review.reasoning_effort,
                 "worktreePath": str(wt), "status": "running", "output": self.verdict(req)}
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(0, json.dumps(reply), "")):
            result = adapter.run_t3_codex_review(self.root, self.config, req)
        self.assert_nonapproval(result)

    def test_0101_conflicting_nested_thread_metadata_cannot_approve(self):
        wt = self.make_worktree()
        self.assert_nonapproval(self.finalize(self.request(), worktree=wt, show_extra={
            "thread": {"id": "different-thread", "model": "wrong-model"},
        }))

    def test_0101_terminal_envelope_without_observed_thread_id_cannot_approve(self):
        wt = self.make_worktree()
        req = self.request()
        show = {"provider": self.config.review.t3_provider_instance, "model": self.config.review.model,
                "reasoningEffort": self.config.review.reasoning_effort, "worktreePath": str(wt),
                "status": "completed", "output": self.verdict(req)}
        result = adapter._finalize_t3_result(self.root, self.config, req, thread_id="fixture-thread-123",
                    caps=self.caps, start_data=None, show_data=show, cfg_data=None,
                    raw_output_text=json.dumps(show), raw_returncode=0, poll_mode="reconcile")
        self.assert_nonapproval(result)

    def test_0101_wrong_thread_cancellation_cannot_release_active_review(self):
        req = self.request()
        engine._set_pending_fields(self.root, req["snapshot"]["worktree_id"], req["review_id"],
                                   reviewer_thread_id="fixture-thread-123", status="unknown_remote")
        reply = {"threadId": "other-thread-456", "status": "cancelled"}
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_query_thread", return_value=(0, reply, json.dumps(reply), "")):
            adapter.reconcile_t3_review(self.root, self.config)
        pending = engine.load_review_state(self.root).get("pending_request")
        self.assertIsNotNone(pending, "Different thread cannot prove original remote stop.")
        self.assertEqual(pending["review_id"], req["review_id"])

    def test_0101_dispatch_token_cannot_be_replayed_after_ambiguous_start(self):
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "lost connection")) as run:
            adapter.run_t3_codex_review(self.root, self.config, req)
            adapter.run_t3_codex_review(self.root, self.config, req)
        self.assertEqual(run.call_count, 1, "One dispatch claim must authorize at most one launch.")

    def test_0101_bare_stderr_metadata_is_not_authenticated_session_banner(self):
        self.config.review.mode = "native"
        self.config.review.read_only = True
        req = self.request()
        payload = self.verdict(req)
        real_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "fixture-codex":
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="model: fixture-model\nsandbox: read-only\n")
            return real_run(cmd, *args, **kwargs)
        with patch.object(engine, "resolve_codex_binary", return_value="fixture-codex"), \
             patch.object(engine.subprocess, "run", side_effect=fake_run):
            result = engine.run_native_codex_review(self.root, self.config, req)
        self.assert_nonapproval(result)

    def seed_open_blocker(self):
        self.config.review.max_fix_rounds = 4
        req = self.request()
        finding = {"id": "BLOCK-1", "severity": "high", "category": "regression", "path": "shipping.py",
                   "line": 2, "impact": "Boundary bug", "repro": "fee(5000)", "expected": "0", "observed": "500",
                   "fix": "Correct boundary", "status": "open"}
        engine.record_review_result(self.root, self.config, self.verdict(req, verdict="CHANGES_REQUESTED", findings=[finding]),
                                    expected_review_id=req["review_id"], trusted_adapter=True, checks_passed=True)

    def commit_unrelated(self, ordinal):
        name = f"unrelated-{ordinal}.txt"
        (self.root / name).write_text("Not a fix\n", encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-qm", name)

    def test_0101_empty_followup_evidence_does_not_resolve_blocker(self):
        self.seed_open_blocker()
        self.commit_unrelated(1)
        req = self.request()
        payload = self.verdict(req)
        payload["followup_table"] = [{"finding_id": "BLOCK-1", "status": "fixed", "evidence": ""}]
        try:
            result = engine.record_review_result(self.root, self.config, payload, expected_review_id=req["review_id"],
                                                 trusted_adapter=True, checks_passed=True)
        except engine.ReviewError:
            return
        self.assert_nonapproval(result)

    def test_0101_unverified_result_cannot_clear_authoritative_prior_blocker(self):
        self.seed_open_blocker()
        self.commit_unrelated(1)
        req = self.request()
        payload = self.verdict(req)
        payload["source_verified"] = False
        payload["followup_table"] = [{"finding_id": "BLOCK-1", "status": "fixed", "evidence": "Unverified claim."}]
        result = engine.record_review_result(self.root, self.config, payload, expected_review_id=req["review_id"],
                                             trusted_adapter=True, checks_passed=True)
        self.assert_nonapproval(result)
        state = engine.load_review_state(self.root)
        self.assertIn("BLOCK-1", (state.get("open_findings_by_task") or {}).get(req["task_key"], []))

    def test_0101_cancelled_native_request_cannot_launch(self):
        self.config.review.mode = "native"
        self.config.review.read_only = True
        req = self.request()
        engine.cancel_pending_review(self.root)
        real_run = subprocess.run
        launches = []
        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "fixture-codex":
                launches.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fixture")
            return real_run(cmd, *args, **kwargs)
        with patch.object(engine, "resolve_codex_binary", return_value="fixture-codex"), \
             patch.object(engine.subprocess, "run", side_effect=fake_run):
            engine.run_native_codex_review(self.root, self.config, req)
        self.assertFalse(launches, "A cancelled request must not launch a native model call.")

    def test_0102_conflicting_terminal_status_aliases_cannot_approve(self):
        wt = self.make_worktree()
        req = self.request()
        self.assert_nonapproval(self.finalize(req, worktree=wt, show_extra={"state": "running"}))

    def test_0102_conflicting_fixed_finding_and_still_open_followup_stays_blocked(self):
        self.seed_open_blocker()
        self.commit_unrelated(1)
        req = self.request()
        prior = next(f for f in req["prior_findings"] if f["id"] == "BLOCK-1")
        payload = self.verdict(req, findings=[{**prior, "status": "fixed"}])
        payload["followup_table"] = [{"finding_id": "BLOCK-1", "status": "still_open", "evidence": "Boundary remains wrong."}]
        try:
            result = engine.record_review_result(self.root, self.config, payload, expected_review_id=req["review_id"],
                                                trusted_adapter=True, checks_passed=True)
        except engine.ReviewError:
            return
        self.assert_nonapproval(result)
        self.assertIn("BLOCK-1", engine.load_review_state(self.root)["open_findings_by_task"][req["task_key"]])

    def test_0102_control_verified_fix_with_evidence_can_resolve_prior_blocker(self):
        self.seed_open_blocker()
        (self.root / "shipping.py").write_text("def fee(total):\n    return 500 if total < 5000 else 0\n", encoding="utf-8")
        self.git("add", "shipping.py")
        self.git("commit", "-qm", "fix boundary")
        req = self.request()
        payload = self.verdict(req)
        payload["followup_table"] = [{"finding_id": "BLOCK-1", "status": "fixed",
                                      "evidence": "shipping.py:2 now uses total < 5000; fee(5000) is zero."}]
        result = engine.record_review_result(self.root, self.config, payload, expected_review_id=req["review_id"],
                                             trusted_adapter=True, checks_passed=True)
        self.assertEqual(result["derived_status"], "APPROVED")
        self.assertFalse(result["unresolved_blocking_ids"])
        self.assertEqual(engine.derive_review_status(self.root, self.config)["status"], "APPROVED")

    def test_0102_replayed_request_failing_preflight_keeps_unresolved_reservation(self):
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "connection lost")) as run:
            adapter.run_t3_codex_review(self.root, self.config, req)
            self.assertEqual(run.call_count, 1)
        with patch.object(adapter, "resolve_t3_binary", return_value=None):
            adapter.run_t3_codex_review(self.root, self.config, req)
        pending = engine.load_review_state(self.root).get("pending_request")
        self.assertIsNotNone(pending, "Replay preflight failure erased unresolved remote reservation")
        self.assertEqual(pending["review_id"], req["review_id"])

    def test_0102_confirmed_failed_dispatch_attempts_are_bounded(self):
        self.config.review.max_fix_rounds = 0
        req = self.request()
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_run_bounded", return_value=(1, "", "network loss")):
            adapter.run_t3_codex_review(self.root, self.config, req)
        engine.cancel_pending_review(self.root, confirm_remote_stopped=True)
        nxt = engine.prepare_review_request(self.root, self.config, task="shipping-boundary", base_ref=self.base,
                 checks_passed=True, allow_claim_prepared=True, claim_for_dispatch=True)
        self.assertNotEqual(nxt["action"], "prepared", "Consumed failed attempt was not charged to the task budget")

    def test_0102_locally_cancelled_thread_completed_remotely_releases_without_approval(self):
        req = self.request()
        wt = self.make_worktree()
        engine._set_pending_fields(self.root, req["snapshot"]["worktree_id"], req["review_id"],
                                   reviewer_thread_id="fixture-thread-123", status="unknown_remote")
        engine.cancel_pending_review(self.root)
        self.caps.has_configure = False
        reply = {"threadId": "fixture-thread-123", "provider": self.config.review.t3_provider_instance,
                 "model": self.config.review.model, "reasoningEffort": self.config.review.reasoning_effort,
                 "worktreePath": str(wt), "status": "completed", "output": self.verdict(req)}
        with patch.object(adapter, "resolve_t3_binary", return_value="fixture-t3"), \
             patch.object(adapter, "probe_t3_capabilities", return_value=self.caps), \
             patch.object(adapter, "_query_thread", return_value=(0, reply, json.dumps(reply), "")):
            result = adapter.reconcile_t3_review(self.root, self.config)
        self.assert_nonapproval(result)
        self.assertIsNone(engine.load_review_state(self.root).get("pending_request"),
                          "Verified terminal state should release reservation while rejecting cancelled verdict")

    def test_0102_native_banner_with_different_workdir_cannot_approve(self):
        self.config.review.mode = "native"
        self.config.review.read_only = True
        req = self.request()
        other = self.make_worktree()
        payload = self.verdict(req)
        real_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "fixture-codex":
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(payload), encoding="utf-8")
                banner = (f"OpenAI Codex vfixture\n--------\nworkdir: {other}\nmodel: fixture-model\n"
                          "sandbox: read-only\nprovider: openai\nsession id: fixture-session\n--------\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=banner)
            return real_run(cmd, *args, **kwargs)
        with patch.object(engine, "resolve_codex_binary", return_value="fixture-codex"), \
             patch.object(engine.subprocess, "run", side_effect=fake_run):
            result = engine.run_native_codex_review(self.root, self.config, req)
        self.assert_nonapproval(result)

    def test_0102_legacy_approval_is_downgraded_and_not_skipped_as_fresh(self):
        req = self.request()
        wt = self.make_worktree()
        self.assertEqual(self.finalize(req, worktree=wt)["status"], "APPROVED")
        artifact = engine._review_dir(self.root, req["review_id"]) / "verdict.json"
        data = json.loads(artifact.read_text(encoding="utf-8"))
        data.pop("provenance_version", None)
        artifact.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotEqual(engine.derive_review_status(self.root, self.config)["status"], "APPROVED")
        nxt = engine.prepare_review_request(self.root, self.config, task="shipping-boundary", base_ref=self.base,
                  checks_passed=True, allow_claim_prepared=True, claim_for_dispatch=True)
        self.assertNotEqual(nxt["action"], "skipped_unchanged", "Downgraded older approval must not prevent fresh review")


class ImpeccableReplacementRegression(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("AG_INIT_REGRESSION_TMP", tempfile.gettempdir())).resolve()
        self.temp = parent / ("ag-init-regression-" + uuid.uuid4().hex)
        self.temp.mkdir()
        self.addCleanup(lambda: shutil.rmtree(self.temp, ignore_errors=True))
        self.root = self.temp / "project"
        self.root.mkdir()
        self.config = ProjectConfig(
            runtimes=["antigravity", "codex"], t3code=True,
            excluded_packages=[p.id for p in PackageRegistry().list_packages()
                               if p.default_installed and p.id != "impeccable"],
        )

    def update(self, reason="update"):
        with patch.object(runner, "run_command", side_effect=AssertionError("No external installer in offline fixture")):
            return workspace.execute_workspace_operation(
                self.root, self.config, reason=reason, skip_upstream=True,
            )

    def seed_legacy(self, *, modified=False, stale_config=False):
        original = b"---\nname: antislop\ndescription: Old managed skill\n---\nOriginal legacy fixture.\n"
        state = ProjectState()
        state.packages["antislop-ai"] = InstalledPackageState(
            id="antislop-ai", version="4.0.0", source="fixture",
            destination=".agents/skills", skills=["antislop"],
        )
        rels = [".agents/skills/antislop/SKILL.md", ".codex/skills/antislop/SKILL.md"]
        for rel in rels:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
            state.record_file(rel, hashlib.sha256(original).hexdigest(),
                              owner="antislop-ai", source_package="antislop-ai")
        if modified:
            (self.root / rels[0]).write_bytes(original + b"User-authored design constraints.\n")
        (self.root / "AGENTS.md").write_text(
            "# Project instructions\nKeep user-authored instructions.\n\n"
            "<!-- antislop:start -->\n## antislop\n<!-- antislop:end -->\n", encoding="utf-8")
        if stale_config:
            self.config.enabled_integrations.append("antislop-ai")
            self.config.pinned_packages["antislop-ai"] = "4.0.0"
        save_project_state(self.root, state)
        save_project_config(self.root, self.config)
        return rels

    def assert_replacement(self):
        skill = self.root / ".agents/skills/impeccable/SKILL.md"
        self.assertTrue(skill.is_file(), "Expected actual Impeccable skill, not a placeholder pointer.")
        self.assertIn("impeccable", skill.read_text(encoding="utf-8").lower())
        state = load_project_state(self.root)
        self.assertIn("impeccable", state.packages)
        self.assertNotIn("antislop-ai", state.packages)
        self.assertFalse(any(x.source_package == "antislop-ai" for x in state.managed_files.values()))
        for discovery_root in (".agents/skills", ".codex/skills", ".gemini/skills"):
            self.assertFalse(list((self.root / discovery_root).glob("antislop*/SKILL.md")), discovery_root)
        instructions = (self.root / "AGENTS.md").read_text(encoding="utf-8").lower()
        self.assertNotIn("<!-- antislop:", instructions)
        self.assertNotIn("/skills/antislop", instructions)
        self.assertIn("impeccable", instructions)
        return skill

    def test_default_registry_replaces_antislop_with_impeccable_and_keeps_ag_kit(self):
        registry = PackageRegistry()
        self.assertIsNone(registry.get("antislop-ai"))
        self.assertIsNone(registry.get("antislop"))
        self.assertTrue(registry.get("ag-kit").default_installed)
        spec = registry.get("impeccable")
        self.assertIsNotNone(spec)
        self.assertTrue(spec.default_installed)
        self.assertTrue({"antigravity", "codex"}.issubset(spec.runtimes))

    def test_bundled_impeccable_is_real_skill_with_supporting_files(self):
        staged = runner.stage_impeccable(skip_upstream=True)
        self.assertTrue(staged.ok, staged.error)
        self.assertIn(".agents/skills/impeccable/SKILL.md", staged.files)
        self.assertTrue(any("/reference/" in rel for rel in staged.files), "Missing design references")
        self.assertFalse(any("/antislop" in rel.lower() for rel in staged.files))

    def test_retired_antislop_has_no_executable_install_or_pointer_generator(self):
        remaining = [name for name in ("run_antislop", "stage_antislop", "generate_antislop_pointer", "update_antislop_pointer")
                     if callable(getattr(runner, name, None))]
        self.assertFalse(remaining, f"Retired install/pointer functions remain: {remaining}")

    def test_fresh_init_and_repeated_update_keep_impeccable_without_antislop(self):
        first = self.update(reason="init")
        self.assertEqual(first.exit_code, 0, first.warnings)
        skill = self.assert_replacement()
        before = skill.read_bytes()
        second = self.update()
        self.assertEqual(second.exit_code, 0, second.warnings)
        self.assertEqual(self.assert_replacement().read_bytes(), before)

    def test_upgrade_retires_unmodified_legacy_files_and_preserves_user_instructions(self):
        rels = self.seed_legacy()
        result = self.update()
        self.assertEqual(result.exit_code, 0, result.warnings)
        self.assert_replacement()
        self.assertTrue(all(not (self.root / rel).exists() for rel in rels))
        self.assertIn("Keep user-authored instructions.", (self.root / "AGENTS.md").read_text(encoding="utf-8"))

    def test_upgrade_reconciles_obsolete_explicit_enabled_package_and_pin(self):
        self.seed_legacy(stale_config=True)
        try:
            result = self.update()
        except RegistryError as exc:
            self.fail(f"Retired package prevents migration before cleanup: {exc}")
        self.assertEqual(result.exit_code, 0, result.warnings)
        self.assert_replacement()
        config = load_project_config(self.root)
        self.assertNotIn("antislop-ai", config.enabled_integrations)
        self.assertNotIn("antislop-ai", config.pinned_packages)

    def test_modified_legacy_skill_is_not_deleted_or_left_active_after_success(self):
        rels = self.seed_legacy(modified=True)
        legacy = self.root / rels[0]
        custom = legacy.read_bytes()
        result = self.update()
        if result.exit_code != 0:
            self.assertEqual(legacy.read_bytes(), custom)
            self.assertTrue(any("antislop" in str(w).lower() for w in result.warnings), result.warnings)
            return
        self.assert_replacement()
        self.assertFalse(legacy.exists())
        self.assertTrue(any(p.is_file() and not p.is_symlink() and p.read_bytes() == custom
                            for p in self.root.rglob("*") if p.is_file()), "User edit was lost")

    def test_0101_untracked_legacy_skill_without_state_cannot_silently_coexist(self):
        old = self.root / ".codex/skills/antislop/SKILL.md"
        old.parent.mkdir(parents=True)
        custom = b"---\nname: antislop\ndescription: Legacy skill\n---\nUntracked user edits.\n"
        old.write_bytes(custom)
        result = self.update()
        if result.exit_code != 0:
            self.assertEqual(old.read_bytes(), custom)
            self.assertTrue(any("antislop" in str(w).lower() for w in result.warnings), result.warnings)
            return
        self.assert_replacement()
        self.assertFalse(old.exists())
        self.assertTrue(any(p.is_file() and not p.is_symlink() and p.read_bytes() == custom
                            for p in self.root.rglob("*") if p.is_file()), "Untracked user content lost")

    def test_0101_user_reference_outside_managed_block_is_not_silently_broken(self):
        self.seed_legacy()
        agents = self.root / "AGENTS.md"
        line = "Custom workflow: [legacy design checklist](.agents/skills/antislop/SKILL.md)."
        with agents.open("a", encoding="utf-8") as f:
            f.write("\n" + line + "\n")
        result = self.update()
        content = agents.read_text(encoding="utf-8")
        if result.exit_code != 0:
            self.assertIn(line, content)
            return
        self.assertIn("Custom workflow:", content)
        self.assertFalse(".agents/skills/antislop/SKILL.md" in content and
                         not (self.root / ".agents/skills/antislop/SKILL.md").is_file())
        self.assert_replacement()

    def test_0102_nested_agent_instructions_must_not_lose_legacy_reference(self):
        self.seed_legacy()
        agents = self.root / "src/AGENTS.md"
        agents.parent.mkdir(parents=True)
        line = "Custom workflow: [legacy design checklist](../.agents/skills/antislop/SKILL.md)."
        agents.write_text(line + "\n", encoding="utf-8")
        result = self.update()
        content = agents.read_text(encoding="utf-8")
        self.assertIn("Custom workflow:", content)
        if result.exit_code != 0:
            self.assertIn(line, content)
            return
        self.assertFalse("../.agents/skills/antislop/SKILL.md" in content and
                         not (self.root / ".agents/skills/antislop/SKILL.md").is_file())
        self.assert_replacement()


if __name__ == "__main__":
    unittest.main(verbosity=2)
