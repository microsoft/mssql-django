# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from eng.devfoundry import state as S
from eng.devfoundry.__main__ import main
from eng.devfoundry.agent_runner import ManualRunner
from eng.devfoundry.controller import ControllerError
from eng.devfoundry.policy import AuthorizationError
from eng.devfoundry.simulation import (
    SIM_TEST, repair_agent, review_agent, run_simulation,
)
from eng.devfoundry import simulation

_OPEN = []


def build(*args, **kwargs):
    built = simulation.build(*args, **kwargs)
    _OPEN.append(built[0])
    return built


def tearDownModule():
    for controller in _OPEN:
        controller.store.close()


def to_draft(**kwargs):
    controller, github, workspace = build(**kwargs)
    controller.triage(limit=10)
    result = controller.repair(101, execute_local=True)
    return controller, github, workspace, result


def ready(controller, github):
    pr = controller.store.get(controller.repo, 101)["pr_number"]
    github.check_results[github.pull_request(pr)["head_sha"]] = {"CI": "success"}
    result = controller.reconcile(pr)
    assert result["state"] == S.READY_FOR_HUMAN, result
    return pr


class LifecycleTests(unittest.TestCase):
    def test_simulated_lifecycle_reaches_human_handoff_without_merge(self):
        transcript = {step["step"]: step["result"] for step in run_simulation()}
        self.assertEqual(transcript["repair"]["status"], "draft-pr")
        self.assertEqual(transcript["reconcile-ci-pending"]["state"], S.WAITING_REVIEW)
        amend = transcript["reconcile-review-feedback"]["actions"][0]
        self.assertEqual((amend["action"], amend["status"], amend["replies"]), ("amend", "pushed", 1))
        self.assertEqual(transcript["reconcile-ready"]["state"], S.READY_FOR_HUMAN)
        handoff = transcript["reconcile-ready"]["handoff"]
        self.assertTrue(handoff["labeled"] and handoff["marked_ready"])
        operations = [m["operation"] for m in transcript["mutations"]]
        self.assertEqual(operations, ["label", "label", "push", "create-pr", "push", "comment",
                                      "label", "ready"])
        self.assertFalse({"merge", "approve"} & set(operations))

    def test_triage_routes_each_issue(self):
        controller, github, _ = build()
        results = {r["issue_number"]: r for r in controller.triage(limit=10)}
        self.assertEqual(results[101]["state"], S.ELIGIBLE)
        self.assertEqual(results[102]["state"], S.TRIAGED)
        self.assertEqual(results[103]["state"], S.BLOCKED)  # connectivity-auth: human triage
        self.assertNotIn(103, [m["number"] for m in github.mutations])
        # Unchanged issues are not re-sent to the agent.
        again = {r["issue_number"]: r["status"] for r in controller.triage(limit=10)}
        self.assertEqual(again, {101: "unchanged", 102: "unchanged", 103: "unchanged"})

    def test_dry_run_never_mutates_github(self):
        controller, github, workspace, result = to_draft(operations=())
        self.assertEqual(result["status"], "validated")
        self.assertEqual(result["state"], S.VALIDATING)
        self.assertEqual(github.mutations, [])
        self.assertEqual(github.branches, {})
        planned = controller.triage(issue_number=102)[0]
        self.assertEqual(planned["status"], "unchanged")

    def test_repair_dry_run_only_plans(self):
        controller, github, workspace = build()
        controller.triage(limit=10)
        github.mutations.clear()
        plan = controller.repair(101)
        self.assertEqual((plan["status"], plan["state"]), ("planned", S.ELIGIBLE))
        self.assertEqual(plan["plan"]["drivers"], ["pyodbc", "mssql_python"])
        self.assertEqual((github.mutations, workspace.trees), ([], {}))

    def test_missing_test_environment_blocks_repair(self):
        controller, github, _ = build()
        controller.triage(limit=10)
        controller.validator.environment = (False, "No approved disposable SQL Server.")
        result = controller.repair(101, execute_local=True)
        self.assertEqual((result["status"], result["state"]), ("blocked", S.ELIGIBLE))
        self.assertEqual(controller.runner.requests[-1].agent, "devfoundry-triage")

    def test_retries_stop_after_limit(self):
        controller, github, workspace = build()
        controller.triage(limit=10)

        def wrong_fix(tree):
            tree[SIM_TEST] = "class SimulationTests:\n    def test_quoting(self):\n        self.assertTrue(1)\n"
            tree["mssql/operations.py"] += "# still broken\n"

        controller.runner._responses["devfoundry-repair"] = [repair_agent(workspace, wrong_fix)] * 5
        result = controller.repair(101, execute_local=True)
        self.assertEqual((result["status"], result["state"]), ("failed", S.FAILED))
        repairs = [r for r in controller.runner.requests if r.agent == "devfoundry-repair"]
        self.assertEqual(len(repairs), controller.max_attempts)
        self.assertEqual(github.mutations[-1]["operation"], "label")  # nothing published
        self.assertEqual(controller.repair(101, execute_local=True)["status"], "not-eligible")

    def test_existing_linked_pr_makes_issue_ineligible(self):
        controller, github, _ = build()
        github.timeline[101] = [77]
        result = controller.triage(issue_number=101)[0]
        self.assertEqual(result["state"], S.BLOCKED)
        self.assertIn("#77", result["reason"])

    def test_restart_after_pr_creation_does_not_open_a_duplicate(self):
        controller, github, workspace = build()
        controller.triage(limit=10)
        original = controller.store.transition

        def crash_on_draft(repo, number, to_state, *args, **kwargs):
            if to_state == S.PR_DRAFT:
                raise RuntimeError("simulated crash after creating the PR")
            return original(repo, number, to_state, *args, **kwargs)

        controller.store.transition = crash_on_draft
        with self.assertRaises(RuntimeError):
            controller.repair(101, execute_local=True)
        controller.store.transition = original
        self.assertEqual(controller.store.get(controller.repo, 101)["state"], S.VALIDATING)
        result = controller.repair(101, execute_local=True)
        self.assertEqual(result["status"], "draft-pr")
        self.assertEqual([m["operation"] for m in github.mutations].count("create-pr"), 1)
        self.assertEqual(len(github.prs), 1)

    def test_simulated_output_is_never_published_to_a_real_client(self):
        controller, github, _ = build()
        controller.triage(limit=10)
        github.simulated = False
        with self.assertRaisesRegex(ControllerError, "Simulated"):
            controller.repair(101, execute_local=True)
        self.assertNotIn("create-pr", [m["operation"] for m in github.mutations])


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.controller, self.github, self.workspace, _ = to_draft()
        self.pr = ready(self.controller, self.github)
        self.mutations = len(self.github.mutations)

    def comment(self, body="Why this approach?"):
        comment_id = self.github.next_id()
        self.github.issue_comments.setdefault(self.pr, []).append(
            {"id": comment_id, "body": body, "author": "maintainer"})
        return comment_id

    def test_reconcile_is_idempotent(self):
        again = self.controller.reconcile(self.pr)
        self.assertEqual(again["state"], S.READY_FOR_HUMAN)
        self.assertEqual(len(self.github.mutations), self.mutations)

    def test_changed_head_invalidates_readiness(self):
        branch = self.github.prs[self.pr]["head_ref"]
        tree = self.workspace.trees
        outside = self.workspace._store({"x": "y"}, self.github.branches[branch])
        self.github.branches[branch] = outside
        self.github.check_results[outside] = {"CI": "success"}
        result = self.controller.reconcile(self.pr)
        self.assertEqual(result["state"], S.WAITING_REVIEW)
        failed = {g["gate"] for g in result["gates"] if not g["passed"]}
        self.assertEqual(failed, {"expected-head", "validated-current-head"})
        self.assertEqual(result["actions"][0]["action"], "head-changed")
        self.assertEqual(tree, {})

    def test_failed_or_pending_ci_invalidates_readiness(self):
        head = self.github.pull_request(self.pr)["head_sha"]
        for state in ("failure", "pending"):
            with self.subTest(state=state):
                self.github.check_results[head] = {"CI": state}
                result = self.controller.reconcile(self.pr)
                self.assertEqual(result["state"], S.WAITING_REVIEW)
                self.github.check_results[head] = {"CI": "success"}
                self.assertEqual(self.controller.reconcile(self.pr)["state"], S.READY_FOR_HUMAN)

    def test_human_only_comment_blocks_until_acknowledged(self):
        self.controller.runner._responses["devfoundry-review"] = [review_agent("human-only")]
        comment_id = self.comment()
        result = self.controller.reconcile(self.pr)
        self.assertEqual(result["state"], S.WAITING_REVIEW)
        self.assertIn("no-human-only-feedback", {g["gate"] for g in result["gates"] if not g["passed"]})
        # The same comment is not classified twice (the runner has no more responses).
        self.assertEqual(self.controller.reconcile(self.pr)["state"], S.WAITING_REVIEW)
        self.controller.acknowledge(self.pr, "issue_comment", comment_id)
        self.assertEqual(self.controller.reconcile(self.pr)["state"], S.READY_FOR_HUMAN)

    def test_actionable_comment_planned_in_dry_run(self):
        self.controller.runner._responses["devfoundry-review"] = [review_agent("actionable")]
        self.comment("Please rename the test.")
        result = self.controller.reconcile(self.pr)
        self.assertEqual(result["state"], S.REVIEW_FEEDBACK)
        self.assertEqual(result["actions"][0]["status"], "planned")
        self.assertEqual(len(self.github.mutations), self.mutations)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.config = Path(self.directory.name) / "config.json"
        self.state = str(Path(self.directory.name) / "state.sqlite3")
        self.calls = []
        self.controllers = []
        self.checked = []
        self.role_denied = False

    def tearDown(self):
        for controller in self.controllers:
            controller.store.close()
        self.directory.cleanup()

    def factory(self, args, config, authorization):
        self.calls.append((args, config, authorization))
        controller, github, _ = build(self.state, operations=sorted(authorization.operations))
        self.controllers.append(controller)
        return controller

    def maintainer_check(self, args):
        self.checked.append(args.command)
        if self.role_denied:
            raise AuthorizationError("contributor does not have the 'maintain' role")
        return "maintainer"

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--state", self.state, "--config", str(self.config), *argv],
                        factory=self.factory, maintainer_check=self.maintainer_check)
        return code, out.getvalue(), err.getvalue()

    def test_flow_commands_require_a_verified_maintainer(self):
        self.role_denied = True
        for argv in (("triage", "--limit", "3", "--dry-run"), ("repair", "--issue", "101"),
                     ("reconcile", "--pr", "1")):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("maintain", err)
        self.assertEqual(self.calls, [])  # nothing was built, read, or run
        self.config.write_text(json.dumps({"write_repositories": ["microsoft/mssql-django"]}))
        code, _, _ = self.run_cli("--execute-remote", "--authorize", "label", "status")
        self.assertEqual((code, self.calls), (1, []))

    def test_read_only_commands_do_not_need_the_maintainer_role(self):
        self.role_denied = True
        self.assertEqual(self.run_cli("status")[0], 0)
        self.assertEqual(self.checked, [])
        self.role_denied = False
        self.run_cli("triage", "--issue", "101", "--dry-run")
        self.assertEqual(self.checked, ["triage"])
        self.assertEqual(self.calls[-1][0].owner, "maintainer:local")

    def test_commands_default_to_dry_run(self):
        code, out, _ = self.run_cli("triage", "--limit", "3", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)), 3)
        self.assertTrue(self.calls[-1][2].dry_run)
        code, out, _ = self.run_cli("repair", "--issue", "101", "--dry-run")
        self.assertEqual(json.loads(out)["status"], "planned")
        code, out, _ = self.run_cli("status")
        self.assertEqual({i["issue_number"] for i in json.loads(out)}, {101, 102, 103})

    def test_remote_writes_require_explicit_local_authorization(self):
        rejected = [
            ("--authorize", "label", "status"),
            ("--execute-remote", "status"),
            ("--execute-remote", "--authorize", "label", "triage", "--dry-run"),
            ("--execute-remote", "--authorize", "label", "status"),  # repo not in local config
        ]
        for argv in rejected:
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("DevFoundry:", err)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["--authorize", "merge", "status"])
        self.config.write_text(json.dumps({"write_repositories": ["microsoft/mssql-django"]}))
        code, _, _ = self.run_cli("--execute-remote", "--authorize", "label", "status")
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[-1][2].operations, {"label"})

    def test_simulate_command(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["simulate"]), 0)
        self.assertEqual(json.loads(out.getvalue())[-3]["result"]["state"], S.READY_FOR_HUMAN)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--execute-remote", "--authorize", "push", "simulate"]), 1)


class ManualHandoffTests(unittest.TestCase):
    def test_manual_runner_pauses_then_consumes_saved_result(self):
        with tempfile.TemporaryDirectory() as directory:
            controller, github, _ = build(operations=())
            controller.runner = ManualRunner(directory)
            pending = controller.triage(issue_number=101)[0]
            self.assertEqual((pending["status"], pending["state"]), ("handoff-pending", S.DISCOVERED))
            packet = json.loads(Path(pending["input"]).read_text())["data"]
            result = {
                "schema_version": 1, "repository": packet["repository"], "issue_number": 101,
                "input_sha256": packet["input_sha256"], "classification": "bug",
                "component": "query-compilation", "affected_driver": "pyodbc", "evidence": ["e"],
                "reason": "r", "reproducible_detail": True, "risk": "low",
                "upstream_suspected": False, "reported_django": None,
            }
            Path(pending["result"]).write_text(json.dumps(result))
            self.assertEqual(controller.triage(issue_number=101)[0]["state"], S.ELIGIBLE)
            self.assertEqual(github.mutations, [])

    def test_malformed_repair_result_keeps_the_attempt_worktree(self):
        with tempfile.TemporaryDirectory() as directory:
            controller, github, workspace = build(operations=())
            controller.triage(issue_number=101)
            controller.runner = ManualRunner(directory)
            pending = controller.repair(101, execute_local=True)
            self.assertEqual(pending["status"], "handoff-pending")
            packet = json.loads(Path(pending["input"]).read_text())["data"]
            Path(pending["result"]).write_text(json.dumps({
                "schema_version": 1, "repository": packet["repository"], "issue_number": 101,
                "input_sha256": packet["input_sha256"], "outcome": "fixed", "layer": "not-a-layer",
                "root_cause": "r", "regression_tests": ["t"], "targeted_tests": [],
                "expected_failure": "e", "evidence": ["e"], "reason": "r",
            }))
            with self.assertRaises(ValueError):
                controller.repair(101, execute_local=True)
            self.assertEqual(controller.store.get(controller.repo, 101)["attempts"], 1)
            self.assertIsNotNone(workspace.existing(Path(pending["worktree"]).name))


if __name__ == "__main__":
    unittest.main()
