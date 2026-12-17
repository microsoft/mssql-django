# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Deterministic lifecycle controller.

Agents (through a runner) propose classifications, patches and review
dispositions. This controller owns state, limits, authorization, validation
gates and every GitHub mutation. It never approves or merges.
"""

import re
import uuid

from . import state as S
from .agent_runner import AgentRequest, HandoffPending
from .contracts import (
    issue_input, read_json_file, repair_input, review_input, validate_repair_result,
    validate_result, validate_review_result, validate_validation_result, validation_input,
)
from .github_client import UncertainWriteError
from .policy import eligibility, label_plan, readiness_gates, triage_disposition
from .validation import django_supported

MARKER = "<!-- devfoundry -->"
BLOCKING_CATEGORIES = ("clarification", "human-only")

TRIAGE_INSTRUCTIONS = (
    "Act as the devfoundry-triage agent using the devfoundry-issue-triage skill. Classify the "
    "issue in 'data'. Return only the triage v1 JSON object. Do not modify files or GitHub.")
REPAIR_INSTRUCTIONS = (
    "Act as the devfoundry-repair agent using the devfoundry-django-reproduction and "
    "devfoundry-regression-testing skills. Work only in the current directory, which is a "
    "disposable checkout pinned to data.base_sha (or the PR head). Add the smallest regression "
    "test, reproduce the failure, then make the smallest backend fix. Do not commit, push, call "
    "GitHub, or edit workflows, packaging, settings or exclusions. Return only the repair v1 JSON.")
REVIEW_INSTRUCTIONS = (
    "Act as the devfoundry-review agent using the devfoundry-pr-review skill. Classify every "
    "comment in data.untrusted_comments exactly once. Return only the review v1 JSON object.")
VALIDATION_INSTRUCTIONS = (
    "Act as the devfoundry-validation agent. Review the diff and deterministic evidence for "
    "weakened tests, scope creep or unsafe behavior. You cannot pass a failing gate; report "
    "concerns only. Return only the validation v1 JSON object.")


class ControllerError(RuntimeError):
    pass


class Controller:
    def __init__(self, *, repository, client, runner, store, workspace, validator, profile,
                 config, authorization, owner, matrix):
        self.repo = repository
        self.client = client
        self.runner = runner
        self.store = store
        self.workspace = workspace
        self.validator = validator
        self.profile = profile
        self.config = config
        self.auth = authorization
        self.owner = owner
        self.matrix = matrix
        self.allowlist = {int(n) for n in config.get("pilot_allowlist", [])}
        self.bot_login = config.get("bot_login")
        self.max_attempts = int(config.get("max_repair_attempts", profile["max_repair_attempts"]))

    # -- helpers -----------------------------------------------------------
    def _branch(self, number):
        return f"{self.profile['branch_prefix']}{number}"

    def _item(self, number):
        item = self.store.get(self.repo, number)
        if item is None:
            raise ControllerError(f"Issue #{number} is not tracked; run triage first.")
        return item

    def _move(self, number, to_state, reason, **fields):
        self.store.transition(self.repo, number, to_state, reason, **fields)
        return self.store.get(self.repo, number)

    def _summary(self, number, **extra):
        item = self.store.get(self.repo, number)
        return {"issue_number": number, "state": item["state"], "reason": item["reason"], **extra}

    def _gated_write(self, key, action):
        """Run a remote write at most once per stable operation key."""
        previous = self.store.operation(key)
        if previous and previous["status"] == "done":
            return previous["result"]
        if previous and previous["status"] == "uncertain":
            raise ControllerError(f"Operation {key} had an uncertain outcome; reconcile it first.")
        self.store.set_operation(key, "started")
        try:
            result = action()
        except UncertainWriteError:
            self.store.set_operation(key, "uncertain")
            raise
        except Exception:
            self.store.set_operation(key, "failed")
            raise
        self.store.set_operation(key, "done", result)
        return result

    def _open_prs_for(self, number):
        linked = set(self.client.linked_open_pull_requests(number))
        branch = [p for p in self.client.pull_requests_for_branch(self._branch(number))
                  if p["state"] == "open"]
        return linked, branch

    def _ineligible(self, issue, result):
        linked, branch = self._open_prs_for(issue["number"])
        return eligibility(
            issue, result, allowlist=self.allowlist,
            open_prs=linked | {p["number"] for p in branch},
            lease_owner=self.store.lease_owner(self.repo, issue["number"]), owner=self.owner,
            supported=django_supported(result["reported_django"], self.matrix))

    def _guard_simulation(self):
        if getattr(self.runner, "simulated", False) and not getattr(self.client, "simulated", False):
            raise ControllerError("Simulated agent output can never be published to a real repository.")

    # -- discovery and triage ------------------------------------------------
    def discover(self, limit):
        out = []
        for issue in self.client.open_issues(limit):
            new = self.store.ensure(self.repo, issue["number"])
            out.append({"issue_number": issue["number"], "title": issue["title"],
                        "labels": issue["labels"], "new": new,
                        "state": self.store.get(self.repo, issue["number"])["state"]})
        return out

    def triage(self, *, limit=10, issue_number=None, result_path=None):
        if result_path is not None and issue_number is None:
            raise ControllerError("--result requires --issue.")
        if issue_number is not None:
            numbers = [issue_number]
        else:
            numbers = [entry["issue_number"] for entry in self.discover(limit)]
        return [self._triage_one(number, result_path) for number in numbers]

    def _triage_one(self, number, result_path):
        self.store.ensure(self.repo, number)
        item = self.store.get(self.repo, number)
        if item["state"] not in (S.DISCOVERED, S.TRIAGED, S.ELIGIBLE, S.BLOCKED):
            return self._summary(number, status="in-lifecycle")
        issue = self.client.issue(number)
        packet = issue_input(self.repo, issue, self.client.comments(number))
        if item["state"] != S.DISCOVERED:
            if item["input_sha256"] == packet["input_sha256"]:
                return self._summary(number, status="unchanged", proposal=item["classification"])
            self._move(number, S.DISCOVERED, "Issue changed since triage; re-triaging.")
        if not self.store.acquire_lease(self.repo, number, self.owner):
            return self._summary(number, status="busy")
        try:
            request = AgentRequest("devfoundry-triage", f"issue-{number}-{packet['input_sha256'][:12]}",
                                   TRIAGE_INSTRUCTIONS, packet)
            try:
                raw = read_json_file(result_path) if result_path else self.runner.run(request)
            except HandoffPending as pending:
                return self._summary(number, status="handoff-pending",
                                     input=str(pending.input_path), result=str(pending.result_path))
            result = validate_result(raw, packet)
            status, reason = triage_disposition(packet, result, self.profile)
            self._move(number, S.TRIAGED, reason, classification=result,
                       input_sha256=packet["input_sha256"])
            if status == "human-triage":
                self._move(number, S.BLOCKED, reason)
            elif status == "candidate":
                reasons = self._ineligible(issue, result)
                if reasons:
                    self._move(number, S.BLOCKED, "Not eligible: " + " ".join(reasons))
                else:
                    self._move(number, S.ELIGIBLE, "Eligible for isolated repair.")
            label = self._label(issue, result, status, packet)
        finally:
            self.store.release_lease(self.repo, number, self.owner)
        item = self.store.get(self.repo, number)
        return self._summary(number, status=status, proposal=result, label=label,
                             eligible=item["state"] == S.ELIGIBLE)

    def _label(self, issue, result, status, packet):
        plan = label_plan(issue, result, status, self.client.labels(), self.profile)
        if plan["action"] != "add":
            return plan
        if not self.auth.allows("label"):
            return {**plan, "applied": False, "reason": "Proposed only (dry run or not authorized)."}
        number = issue["number"]
        fresh = issue_input(self.repo, self.client.issue(number), self.client.comments(number))
        if fresh["input_sha256"] != packet["input_sha256"]:
            return {**plan, "applied": False, "reason": "Issue changed before labeling; re-triage."}
        self._gated_write(f"label:{self.repo}:{number}:{plan['label']}",
                          lambda: bool(self.client.add_labels(number, [plan["label"]])) or True)
        # Our own label is not new human input: re-seal the packet so it does not trigger re-triage.
        labels = list(dict.fromkeys([*issue["labels"], plan["label"]]))
        labeled = issue_input(self.repo, {**issue, "labels": labels},
                              self.client.comments(number))
        self.store.update(self.repo, number, input_sha256=labeled["input_sha256"])
        return {**plan, "applied": True}

    # -- repair ----------------------------------------------------------------
    def repair(self, number, *, execute_local=False):
        item = self._item(number)
        state = item["state"]
        if state in (S.PR_DRAFT, S.WAITING_REVIEW, S.REVIEW_FEEDBACK, S.READY_FOR_HUMAN):
            return self._summary(number, status="use-reconcile", pr_number=item["pr_number"])
        resuming = state in (S.REPRODUCING, S.IMPLEMENTING, S.VALIDATING)
        if state != S.ELIGIBLE and not resuming:
            return self._summary(number, status="not-eligible")
        issue = self.client.issue(number)
        if not resuming:
            reasons = self._ineligible(issue, item["classification"])
            if reasons:
                self._move(number, S.BLOCKED, "Not eligible: " + " ".join(reasons))
                return self._summary(number, status="blocked")
        plan = item["plan"] or self._plan(number, item)
        if not execute_local:
            return self._summary(number, status="planned", dry_run=True, plan=plan)
        validated = (state == S.VALIDATING
                     and item["head_sha"] in self.store.validated_shas(self.repo, number))
        ok, why = self.validator.environment
        if not ok and not validated:
            return self._summary(number, status="blocked", detail=why, plan=plan)
        if not self.store.acquire_lease(self.repo, number, self.owner):
            return self._summary(number, status="busy")
        try:
            if validated:
                return self._after_validation(number, issue)
            if state == S.ELIGIBLE:
                self._move(number, S.REPRODUCING, "Isolated repair started.",
                           base_sha=plan["base_sha"], execution_id=uuid.uuid4().hex[:12],
                           branch=plan["branch"], plan=plan, attempts=0)
            return self._repair_loop(number, issue)
        finally:
            self.store.release_lease(self.repo, number, self.owner)

    def _plan(self, number, item):
        base_ref = self.config.get("base_ref", f"origin/{self.profile['base_branch']}")
        return {
            "base_ref": base_ref,
            "base_sha": self.workspace.resolve(base_ref),
            "branch": self._branch(number),
            "agent": "devfoundry-repair",
            "skills": ["devfoundry-django-reproduction", "devfoundry-regression-testing"],
            "affected_driver": item["classification"]["affected_driver"],
            "drivers": list(self.profile["drivers"]),
            "health_command": self.profile["health_command"],
            "test_command": self.profile["test_command"],
            "max_attempts": self.max_attempts,
            "environment": self.validator.environment[1],
            "remote_writes": sorted(self.auth.operations) if not self.auth.dry_run else [],
        }

    def _attempt(self, number, issue, item, start_sha, feedback, name):
        packet = repair_input(self.repo, issue, item["classification"], item["base_sha"],
                              {k: item["plan"][k] for k in ("branch", "drivers", "test_command")},
                              item["attempts"], feedback)
        tree = self.workspace.existing(name) or self.workspace.create(name, start_sha)
        request = AgentRequest("devfoundry-repair", name, REPAIR_INSTRUCTIONS, packet,
                               workdir=tree, mutating=True)
        try:
            raw = self.runner.run(request)
        except HandoffPending as pending:
            return {"status": "handoff-pending", "worktree": str(tree),
                    "input": str(pending.input_path), "result": str(pending.result_path)}
        # Validate before the try/finally so a malformed result keeps the worktree
        # (and the agent's edits) for the same attempt to be corrected and resumed.
        result = validate_repair_result(raw, packet)
        try:
            self.store.record_evidence(self.repo, number, None, "repair-result",
                                       result["outcome"] == "fixed", result)
            if result["outcome"] != "fixed":
                return {"status": "agent-stopped", "reason": f"Agent reported {result['outcome']}: {result['reason']}"}
            title = re.sub(r"\s+", " ", issue["title"])[:60]
            candidate = self.workspace.commit_all(tree, f"DevFoundry candidate for #{number}: {title}")
            self.workspace.keep(candidate, name)
        finally:
            self.workspace.remove(tree)
        report = self.validator.validate(
            base=item["base_sha"], candidate=candidate, regression=result["regression_tests"],
            targeted=result["targeted_tests"], expected_failure=result["expected_failure"],
            affected_driver=item["classification"]["affected_driver"], name=name)
        self.store.record_evidence(self.repo, number, candidate, "validation",
                                   report["status"] == "passed", report)
        return {"status": "validated", "candidate": candidate, "report": report, "result": result}

    def _next_attempt(self, number, prefix):
        """Resume a pending attempt (worktree still present) or start the next one."""
        item = self.store.get(self.repo, number)
        attempt = item["attempts"]
        if attempt == 0 or not self.workspace.existing(f"{prefix}-a{attempt}"):
            attempt += 1
            self.store.update(self.repo, number, attempts=attempt)
        return attempt, f"{prefix}-a{attempt}", self.store.get(self.repo, number)

    def _repair_loop(self, number, issue):
        feedback = []
        while True:
            item = self.store.get(self.repo, number)
            if item["state"] == S.VALIDATING:
                self._move(number, S.IMPLEMENTING, "Resuming after an unfinished validation.")
            attempt, name, item = self._next_attempt(number, f"issue-{number}-{item['execution_id']}")
            if attempt > self.max_attempts:
                self._move(number, S.FAILED, f"Stopped after {self.max_attempts} repair attempts.")
                return self._summary(number, status="failed")
            outcome = self._attempt(number, issue, item, item["base_sha"], feedback, name)
            if outcome["status"] == "handoff-pending":
                return self._summary(number, status="handoff-pending", **{
                    k: outcome[k] for k in ("worktree", "input", "result")})
            if outcome["status"] == "agent-stopped":
                self._move(number, S.BLOCKED, outcome["reason"])
                return self._summary(number, status="blocked")
            report = outcome["report"]
            if report["status"] == "blocked":
                self._move(number, S.BLOCKED, "Validation blocked: " + " ".join(report["reasons"]))
                return self._summary(number, status="blocked", report=report)
            if report["status"] == "not-reproduced":
                self._move(number, S.BLOCKED, "Bug not reproduced: " + " ".join(report["reasons"]))
                return self._summary(number, status="blocked", report=report)
            if item["state"] == S.REPRODUCING:
                self._move(number, S.REPRODUCED, "Regression test fails on base for the expected reason.")
                self._move(number, S.IMPLEMENTING, "Candidate fix produced.")
            self._move(number, S.VALIDATING, "Independent validation ran.", head_sha=outcome["candidate"])
            if report["status"] == "passed":
                return self._after_validation(number, issue)
            feedback = report["reasons"]
            if attempt >= self.max_attempts:
                self._move(number, S.FAILED, f"Validation failed after {attempt} attempts: "
                           + " ".join(feedback))
                return self._summary(number, status="failed", report=report)
            self._move(number, S.IMPLEMENTING, "Validation failed; retrying: " + " ".join(feedback))

    def _after_validation(self, number, issue):
        item = self.store.get(self.repo, number)
        sha = item["head_sha"]
        reviews = [e for e in self.store.evidence(self.repo, number, sha) if e["kind"] == "validation-review"]
        if not reviews:
            validation = [e for e in self.store.evidence(self.repo, number, sha) if e["kind"] == "validation"][-1]
            packet = validation_input(self.repo, number, item["base_sha"], sha,
                                      self.workspace.diff(item["base_sha"], sha),
                                      {k: validation["detail"][k] for k in ("status", "drivers", "runs")})
            try:
                raw = self.runner.run(AgentRequest(
                    "devfoundry-validation", f"issue-{number}-{sha[:12]}", VALIDATION_INSTRUCTIONS, packet))
            except HandoffPending as pending:
                return self._summary(number, status="handoff-pending",
                                     input=str(pending.input_path), result=str(pending.result_path))
            result = validate_validation_result(raw, packet)
            self.store.record_evidence(self.repo, number, sha, "validation-review",
                                       result["verdict"] == "no-concerns", result)
            reviews = [{"passed": result["verdict"] == "no-concerns", "detail": result}]
        if not reviews[-1]["passed"]:
            self._move(number, S.BLOCKED, "Validation review raised concerns: "
                       + " ".join(reviews[-1]["detail"]["concerns"]))
            return self._summary(number, status="blocked")
        return self._publish(number, issue)

    def _pr_body(self, number, sha):
        evidence = self.store.evidence(self.repo, number)
        repair = [e["detail"] for e in evidence if e["kind"] == "repair-result" and e["passed"]][-1]
        report = [e["detail"] for e in evidence if e["kind"] == "validation" and e["sha"] == sha][-1]
        rows = []
        for driver in report.get("drivers", []):
            runs = {r["phase"]: r for r in report["runs"] if r.get("driver") == driver}
            base, cand = runs.get("base", {}), runs.get("candidate", {})
            rows.append(f"| {driver} | {base.get('summary')} (ran {base.get('ran')}, failures "
                        f"{base.get('failures')}, errors {base.get('errors')}) | "
                        f"{cand.get('summary')} (ran {cand.get('ran')}) |")
        tests = "\n".join(f"- `{label}`" for label in repair["regression_tests"])
        reference = self.profile["issue_reference"].format(number=number)
        return "\n".join([
            f"<!-- devfoundry:issue-{number} -->", MARKER,
            "## Summary",
            f"Automated DevFoundry candidate fix. {reference}",
            "",
            f"**Layer:** {repair['layer']}",
            f"**Root cause (agent analysis; verified only by the tests below):** {repair['root_cause']}",
            "", "## Regression test", tests,
            "", f"## Independent validation for `{sha}` (base `{report['base_sha']}`)",
            "| Driver | Base (must fail) | Candidate (must pass) |", "|---|---|---|", *rows,
            "", "## Limitations",
            "- Required CI must pass on this SHA before human review.",
            "- Generated by an automated factory; it never approves or merges pull requests.",
        ])

    def _publish(self, number, issue):
        item = self.store.get(self.repo, number)
        sha, branch = item["head_sha"], item["branch"]
        if sha not in self.store.validated_shas(self.repo, number):
            return self._summary(number, status="blocked", detail="No passing validation for head.")
        missing = [op for op in ("push", "create-pr") if not self.auth.allows(op)]
        if missing:
            return self._summary(number, status="validated", head_sha=sha,
                                 next="Authorize remote writes to open the draft PR: " + ", ".join(missing))
        self._guard_simulation()
        linked, existing = self._open_prs_for(number)
        linked -= {p["number"] for p in existing}
        if linked:
            self._move(number, S.BLOCKED, "Another open PR references this issue.")
            return self._summary(number, status="blocked")
        if existing:
            pr = existing[0]
            if pr["head_sha"] != sha:
                self._move(number, S.BLOCKED, f"Branch {branch} already has PR #{pr['number']} with a different head.")
                return self._summary(number, status="blocked")
        else:
            self.workspace.push(sha, branch, self.auth, self.repo)
            title = re.sub(r"\s+", " ", f"{self.profile['pr_title_prefix']} {issue['title']}")[:120]
            pr = self._gated_write(f"create-pr:{self.repo}:{number}", lambda: self.client.create_draft_pull_request(
                title=title, head=branch, base=self.profile["base_branch"], body=self._pr_body(number, sha)))
        self._move(number, S.PR_DRAFT, f"Draft PR #{pr['number']} opened.", pr_number=pr["number"],
                   head_sha=sha)
        return self._summary(number, status="draft-pr", pr_number=pr["number"])

    # -- review reconciliation ---------------------------------------------
    def _pr_comments(self, number):
        comments = [{"kind": "issue_comment", **c, "path": None} for c in self.client.comments(number)]
        comments += [{"kind": "review_comment", "id": c["id"], "author": c["author"], "body": c["body"],
                      "path": c["path"]} for c in self.client.review_comments(number)]
        comments += [{"kind": "review", "id": r["id"], "author": r["author"], "body": r["body"], "path": None}
                     for r in self.client.reviews(number) if r["body"].strip()]
        unique = {}
        for comment in comments:
            unique.setdefault((comment["kind"], comment["id"]), comment)
        return list(unique.values())

    def _own(self, comment):
        return (self.bot_login and comment["author"] == self.bot_login) or MARKER in comment["body"]

    def acknowledge(self, pr_number, kind, comment_id):
        """Record a maintainer's decision that a blocking comment is settled."""
        item = self.store.by_pr(self.repo, pr_number)
        if item is None:
            raise ControllerError(f"PR #{pr_number} is not managed by DevFoundry.")
        self.store.record_comment(self.repo, pr_number, kind, comment_id, "acknowledged", item["head_sha"])

    def reconcile(self, pr_number, *, execute_local=False):
        item = self.store.by_pr(self.repo, pr_number)
        if item is None:
            raise ControllerError(f"PR #{pr_number} is not managed by DevFoundry.")
        number = item["issue_number"]
        if not self.store.acquire_lease(self.repo, number, self.owner):
            return self._summary(number, status="busy")
        try:
            return self._reconcile(number, pr_number, execute_local)
        finally:
            self.store.release_lease(self.repo, number, self.owner)

    def _reconcile(self, number, pr_number, execute_local):
        item = self.store.get(self.repo, number)
        if item["state"] in (S.BLOCKED, S.FAILED):
            return self._summary(number, status="needs-human", pr_number=pr_number)
        pr = self.client.pull_request(pr_number)
        if pr["state"] != "open":
            self._move(number, S.BLOCKED, f"PR #{pr_number} is {pr['state']}; human action required.")
            return self._summary(number, status="blocked")
        if item["state"] == S.PR_DRAFT:
            item = self._move(number, S.WAITING_REVIEW, "Awaiting CI and review.")
        actions = []
        if pr["head_sha"] != item["head_sha"]:
            if item["state"] == S.READY_FOR_HUMAN:
                item = self._move(number, S.WAITING_REVIEW, "Head changed; readiness invalidated.")
            actions.append({"action": "head-changed", "head_sha": pr["head_sha"],
                            "detail": "Changed outside the factory; it needs fresh validation."})
            if execute_local and self.validator.environment[0]:
                actions.append(self._revalidate(number, pr))
                item = self.store.get(self.repo, number)

        processed = self.store.processed_comments(self.repo, pr_number)
        new = [c for c in self._pr_comments(pr_number)
               if (c["kind"], c["id"]) not in processed and not self._own(c)]
        if new:
            packet = review_input(self.repo, pr_number, pr["head_sha"], new)
            try:
                raw = self.runner.run(AgentRequest(
                    "devfoundry-review", f"pr-{pr_number}-{packet['input_sha256'][:12]}",
                    REVIEW_INSTRUCTIONS, packet))
            except HandoffPending as pending:
                return self._summary(number, status="handoff-pending", input=str(pending.input_path),
                                     result=str(pending.result_path))
            result = validate_review_result(raw, packet)
            by_key = {(c["kind"], c["id"]): c for c in new}
            actionable = []
            for entry in result["items"]:
                key = (entry["kind"], entry["comment_id"])
                if entry["category"] == "actionable":
                    actionable.append({**by_key[key], "summary": entry["summary"]})
                else:
                    self.store.record_comment(self.repo, pr_number, key[0], key[1],
                                              entry["category"], pr["head_sha"])
            if actionable:
                if item["state"] in (S.WAITING_REVIEW, S.READY_FOR_HUMAN):
                    item = self._move(number, S.REVIEW_FEEDBACK,
                                      f"{len(actionable)} actionable review comment(s).")
                actions.append(self._amend(number, pr, actionable, execute_local))
                pr = self.client.pull_request(pr_number)
                item = self.store.get(self.repo, number)
        return self._gates(number, pr_number, pr, item, actions)

    def _gates(self, number, pr_number, pr, item, actions):
        processed = self.store.processed_comments(self.repo, pr_number)
        unprocessed = [c for c in self._pr_comments(pr_number)
                       if (c["kind"], c["id"]) not in processed and not self._own(c)]
        threads = self.client.review_threads(pr_number)
        resolved = {cid for t in threads if t["resolved"] or t["outdated"] for cid in t["comment_ids"]}
        blocking = [key for key, row in processed.items() if row["category"] in BLOCKING_CATEGORIES
                    and not (key[0] == "review_comment" and key[1] in resolved)]
        gates = readiness_gates(
            pr=pr, expected_branch=item["branch"], expected_sha=item["head_sha"],
            validated_shas=self.store.validated_shas(self.repo, number),
            checks=self.client.checks(pr["head_sha"]),
            required_checks=self.config.get("required_checks", self.profile.get("required_checks", [])),
            unprocessed=unprocessed, threads=threads, reviews=self.client.reviews(pr_number),
            blocking_comments=blocking, own_login=self.bot_login)
        ready = all(g["passed"] for g in gates)
        handoff = None
        if ready and item["state"] == S.WAITING_REVIEW:
            item = self._move(number, S.READY_FOR_HUMAN, f"All readiness gates passed for {pr['head_sha']}.")
        elif not ready and item["state"] == S.READY_FOR_HUMAN:
            failed = ", ".join(g["gate"] for g in gates if not g["passed"])
            item = self._move(number, S.WAITING_REVIEW, f"Readiness invalidated: {failed}.")
        if item["state"] == S.READY_FOR_HUMAN:
            handoff = self._handoff(pr_number, pr["head_sha"])
        return self._summary(number, status="ready" if ready else "waiting", pr_number=pr_number,
                             head_sha=pr["head_sha"], gates=gates, actions=actions, handoff=handoff)

    def _handoff(self, pr_number, head_sha):
        label = self.profile["ready_label"]
        out = {"label": label, "labeled": False, "marked_ready": False}
        if label.casefold() not in {name.casefold() for name in self.client.labels()}:
            out["detail"] = "Ready label does not exist; a maintainer must create it."
            return out
        if not (self.auth.allows("label") or self.auth.allows("ready")):
            out["detail"] = "Proposed only (dry run or not authorized)."
            return out
        self._guard_simulation()
        fresh = self.client.pull_request(pr_number)
        if fresh["head_sha"] != head_sha or fresh["state"] != "open":
            out["detail"] = "PR changed before handoff; reconcile again."
            return out
        if self.auth.allows("label"):
            self._gated_write(f"ready-label:{self.repo}:{pr_number}:{head_sha}",
                              lambda: bool(self.client.add_labels(pr_number, [label])) or True)
            out["labeled"] = True
        if self.auth.allows("ready") and fresh["draft"]:
            self._gated_write(f"ready:{self.repo}:{pr_number}:{head_sha}",
                              lambda: bool(self.client.mark_ready_for_review(pr_number)) or True)
            out["marked_ready"] = True
        return out

    def _revalidate(self, number, pr):
        item = self.store.get(self.repo, number)
        repair = [e["detail"] for e in self.store.evidence(self.repo, number)
                  if e["kind"] == "repair-result" and e["passed"]][-1]
        self.workspace.fetch(item["branch"])
        report = self.validator.validate(
            base=item["base_sha"], candidate=pr["head_sha"], regression=repair["regression_tests"],
            targeted=repair["targeted_tests"], expected_failure=repair["expected_failure"],
            affected_driver=item["classification"]["affected_driver"],
            name=f"pr-{pr['number']}-{pr['head_sha'][:12]}-reval")
        passed = report["status"] == "passed"
        self.store.record_evidence(self.repo, number, pr["head_sha"], "validation", passed, report)
        if passed:
            self.store.update(self.repo, number, head_sha=pr["head_sha"])
        return {"action": "revalidated", "status": report["status"], "reasons": report["reasons"]}

    def _amend(self, number, pr, actionable, execute_local):
        ids = [{"kind": c["kind"], "id": c["id"]} for c in actionable]
        if not execute_local:
            return {"action": "amend", "status": "planned", "comments": ids}
        ok, why = self.validator.environment
        if not ok:
            return {"action": "amend", "status": "blocked", "detail": why}
        item = self.store.get(self.repo, number)
        if pr["head_sha"] != item["head_sha"]:
            return {"action": "amend", "status": "blocked",
                    "detail": "PR head is not the validated factory head; revalidate first."}
        attempt, name, item = self._next_attempt(number, f"pr-{pr['number']}-{pr['head_sha'][:12]}")
        if attempt > int(self.config.get("max_total_attempts", self.max_attempts * 3)):
            self._move(number, S.FAILED, "Repair attempt budget exhausted during review.")
            return {"action": "amend", "status": "failed"}
        feedback = [{k: c[k] for k in ("kind", "id", "path", "body", "summary")} for c in actionable]
        outcome = self._attempt(number, self.client.issue(number), item, pr["head_sha"], feedback, name)
        if outcome["status"] == "handoff-pending":
            return {"action": "amend", **outcome}
        if outcome["status"] != "validated" or outcome["report"]["status"] != "passed":
            detail = outcome.get("reason") or " ".join(outcome["report"]["reasons"])
            return {"action": "amend", "status": "failed", "detail": detail}
        candidate = outcome["candidate"]
        if not self.auth.allows("push"):
            return {"action": "amend", "status": "validated-locally", "candidate": candidate,
                    "detail": "Authorize push and comment to publish the amendment."}
        self._guard_simulation()
        self.workspace.push(candidate, item["branch"], self.auth, self.repo)
        self.store.update(self.repo, number, head_sha=candidate)
        replies = 0
        for comment in actionable:
            if self.auth.allows("comment"):
                body = (f"{MARKER}\nAddressed in {candidate}: {comment['summary']}\n"
                        "Independent validation passed on this commit; CI must pass before handoff.")
                key = f"reply:{self.repo}:{pr['number']}:{comment['kind']}:{comment['id']}"
                if comment["kind"] == "review_comment":
                    self._gated_write(key, lambda c=comment, b=body: bool(
                        self.client.reply_to_review_comment(pr["number"], c["id"], b)) or True)
                else:
                    self._gated_write(key, lambda b=body: bool(
                        self.client.post_comment(pr["number"], b)) or True)
                replies += 1
            self.store.record_comment(self.repo, pr["number"], comment["kind"], comment["id"],
                                      "actionable", pr["head_sha"], candidate)
        self._move(number, S.WAITING_REVIEW, f"Review feedback addressed in {candidate}.")
        return {"action": "amend", "status": "pushed", "candidate": candidate, "replies": replies}

    # -- status ----------------------------------------------------------------
    def status(self):
        return [{k: item[k] for k in ("issue_number", "state", "reason", "pr_number", "head_sha",
                                      "attempts")} for item in self.store.items(self.repo)]
