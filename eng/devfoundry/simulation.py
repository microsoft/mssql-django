# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Offline simulation: discovery to human-ready with fakes only.

No network, credentials, Agency, git remote or database is used. Fake results
are marked ``simulated`` and the controller refuses to publish them to a real
GitHub client.
"""

import difflib
import hashlib
from pathlib import PurePosixPath

from . import state as S
from .agent_runner import FakeRunner
from .controller import Controller
from .policy import Authorization, WRITE_OPERATIONS
from .state import Store
from .validation import Validator, load_profile, parse_test_output

REPOSITORY = "example/mssql-django-sim"
SIM_TEST = "testapp/tests/test_devfoundry_sim.py"
SIM_LABEL = "testapp.tests.test_devfoundry_sim.SimulationTests.test_quoting"


class FakeGitHub:
    """In-memory GitHub with the same interface as GitHubClient."""

    simulated = True

    def __init__(self, repository, authorization, *, issues=(), labels=()):
        self.repository = repository
        self.authorization = authorization
        self.issues = {i["number"]: dict(i) for i in issues}
        self.issue_comments = {}
        self.timeline = {}
        self.repo_labels = set(labels)
        self.branches = {}
        self.prs = {}
        self.review_comment_items = {}
        self.review_items = {}
        self.threads = {}
        self.check_results = {}
        self.mutations = []
        self._ids = 5000

    def next_id(self):
        self._ids += 1
        return self._ids

    # reads
    def open_issues(self, limit):
        return [dict(i) for i in self.issues.values() if i["state"] == "open"][:limit]

    def issue(self, number):
        issue = self.issues[number]
        if issue["state"] != "open":
            raise RuntimeError("Only open issues can be processed.")
        return dict(issue)

    def comments(self, number):
        return [dict(c) for c in self.issue_comments.get(number, [])]

    def labels(self):
        return set(self.repo_labels)

    def linked_open_pull_requests(self, number):
        return sorted(self.timeline.get(number, []))

    def pull_requests_for_branch(self, branch):
        return [self.pull_request(n) for n, pr in self.prs.items() if pr["head_ref"] == branch]

    def pull_request(self, number):
        pr = dict(self.prs[number])
        pr["head_sha"] = self.branches[pr["head_ref"]]
        return pr

    def reviews(self, number):
        return [dict(r) for r in self.review_items.get(number, [])]

    def review_comments(self, number):
        return [dict(c) for c in self.review_comment_items.get(number, [])]

    def review_threads(self, number):
        return [dict(t) for t in self.threads.get(number, [])]

    def checks(self, sha):
        return [{"name": name, "state": state}
                for name, state in sorted(self.check_results.get(sha, {}).items())]

    # writes
    def _record(self, operation, **detail):
        self.authorization.require(operation, self.repository)
        self.mutations.append({"operation": operation, **detail})

    def add_labels(self, number, labels):
        self._record("label", number=number, labels=list(labels))
        target = self.issues.get(number) or self.prs.get(number)
        target.setdefault("labels", []).extend(labels)
        return labels

    def create_draft_pull_request(self, *, title, head, base, body):
        self._record("create-pr", head=head, base=base, title=title)
        number = 1000 + len(self.prs) + 1
        self.prs[number] = {"number": number, "state": "open", "draft": True, "head_ref": head,
                            "base_ref": base, "node_id": f"PR_{number}", "author": "devfoundry-bot",
                            "merged": False, "body": body, "labels": []}
        return self.pull_request(number)

    def post_comment(self, number, body):
        self._record("comment", number=number)
        self.issue_comments.setdefault(number, []).append(
            {"id": self.next_id(), "body": body, "author": "devfoundry-bot"})

    def reply_to_review_comment(self, number, comment_id, body):
        self._record("comment", number=number, in_reply_to=comment_id)
        self.review_comment_items.setdefault(number, []).append(
            {"id": self.next_id(), "author": "devfoundry-bot", "body": body, "path": None,
             "commit_id": None})

    def mark_ready_for_review(self, number):
        self._record("ready", number=number)
        self.prs[number]["draft"] = False


class FakeWorkspace:
    """In-memory commits and worktrees with git-like semantics."""

    simulated = True

    def __init__(self, files, github):
        self.commits = {}
        self.parents = {}
        self.trees = {}
        self.refs = {}
        self.github = github
        self.base = self._store(dict(files), None)
        self.remote = "origin"

    def _store(self, files, parent):
        digest = hashlib.sha1(repr((sorted(files.items()), parent)).encode()).hexdigest()
        self.commits[digest] = files
        self.parents[digest] = parent
        return digest

    def resolve(self, ref):
        if ref in self.commits:
            return ref
        if ref == "origin/dev":
            return self.base
        raise RuntimeError(f"Unknown ref {ref}")

    def fetch(self, branch):
        if branch not in self.github.branches:
            raise RuntimeError("Unknown branch.")

    def existing(self, name):
        path = f"/sim/worktrees/{name}"
        return path if path in self.trees else None

    def create(self, name, sha):
        path = f"/sim/worktrees/{name}"
        if path in self.trees:
            raise RuntimeError("Worktree exists.")
        self.trees[path] = {"head": sha, "files": dict(self.commits[sha])}
        return path

    def remove(self, path):
        del self.trees[str(path)]

    def checkout_paths(self, path, sha, paths):
        for item in paths:
            self.trees[str(path)]["files"][item] = self.commits[sha][item]

    def commit_all(self, path, message):
        tree = self.trees[str(path)]
        if tree["files"] == self.commits[tree["head"]]:
            raise RuntimeError("The agent produced no changes.")
        tree["head"] = self._store(dict(tree["files"]), tree["head"])
        return tree["head"]

    def keep(self, sha, name):
        self.refs[name] = sha

    def changed_paths(self, base, head):
        a, b = self.commits[base], self.commits[head]
        return sorted(p for p in set(a) | set(b) if a.get(p) != b.get(p))

    def deleted_paths(self, base, head):
        return sorted(set(self.commits[base]) - set(self.commits[head]))

    def diff(self, base, head):
        a, b = self.commits[base], self.commits[head]
        out = []
        for path in self.changed_paths(base, head):
            out.extend(difflib.unified_diff(
                a.get(path, "").splitlines(), b.get(path, "").splitlines(),
                f"a/{path}", f"b/{path}", lineterm=""))
        return "\n".join(out)

    def is_ancestor(self, ancestor, descendant):
        while descendant:
            if descendant == ancestor:
                return True
            descendant = self.parents.get(descendant)
        return False

    def push(self, sha, branch, authorization, repository):
        authorization.require("push", repository)
        current = self.github.branches.get(branch)
        if current and not self.is_ancestor(current, sha):
            raise RuntimeError("Remote branch has diverged; refusing to force push.")
        self.github.branches[branch] = sha
        self.github.mutations.append({"operation": "push", "branch": branch, "sha": sha})


class FakeExecutor:
    """Pretends to run Django tests: red without the fix, green with it."""

    simulated = True

    def __init__(self, workspace, fixed_marker="FIXED", healthy=True):
        self.workspace = workspace
        self.fixed_marker = fixed_marker
        self.healthy = healthy
        self.calls = []

    def health(self, worktree, driver):
        self.calls.append(("health", driver))
        if not self.healthy:
            return False, "Login failed for user 'sa'."
        return True, f"default: {driver} (simulated)"

    def tests(self, worktree, labels, driver):
        self.calls.append(("tests", driver, tuple(labels)))
        files = self.workspace.trees[str(worktree)]["files"]
        modules = {str(PurePosixPath(*label.split(".")[:3])) + ".py" for label in labels}
        if not all(m in files for m in modules):
            output = ("ERROR: test (unittest.loader._FailedTest)\nImportError\n"
                      "Ran 1 test in 0.001s\n\nFAILED (errors=1)\n")
            return parse_test_output(output, 1)
        if self.fixed_marker in files.get("mssql/operations.py", ""):
            return parse_test_output(f"Ran {len(labels)} test{'s' if len(labels) > 1 else ''} in 0.01s\n\nOK\n", 0)
        output = ("FAIL: test_quoting\nAssertionError: '[a]]b]' != '[a]b]'\n"
                  "----------------------------------------------------------------------\n"
                  f"Ran {len(labels)} test in 0.01s\n\nFAILED (failures=1)\n")
        return parse_test_output(output, 1)


BASE_FILES = {
    "mssql/operations.py": "def quote_name(name):\n    return '[%s]' % name\n",
    "testapp/tests/test_existing.py": "class Existing:\n    def test_ok(self):\n        self.assertTrue(True)\n",
    "README.md": "simulated\n",
}


def repair_agent(workspace, change):
    def respond(request):
        tree = workspace.trees[str(request.workdir)]["files"]
        change(tree)
        packet = request.packet
        return {
            "schema_version": 1, "repository": packet["repository"],
            "issue_number": packet["issue_number"], "input_sha256": packet["input_sha256"],
            "outcome": "fixed", "layer": "query-compilation",
            "root_cause": "quote_name does not escape a closing bracket in identifiers.",
            "regression_tests": [SIM_LABEL], "targeted_tests": [],
            "expected_failure": "AssertionError", "evidence": ["Regression test fails on base."],
            "reason": "Escaped ']' as ']]' in quote_name.",
        }
    return respond


def initial_fix(tree):
    tree[SIM_TEST] = ("class SimulationTests:\n    def test_quoting(self):\n"
                      "        self.assertEqual(quote_name('a]b'), '[a]]b]')\n")
    tree["mssql/operations.py"] = (
        "def quote_name(name):\n    # FIXED: escape closing brackets\n"
        "    return '[%s]' % name.replace(']', ']]')\n")


def review_fix(tree):
    tree["mssql/operations.py"] += "# Reviewed: documented escaping per review feedback.\n"


def triage_agent(classifications):
    def respond(request):
        packet = request.packet
        classification, component, risk = classifications[packet["issue_number"]]
        return {
            "schema_version": 1, "repository": packet["repository"],
            "issue_number": packet["issue_number"], "input_sha256": packet["input_sha256"],
            "classification": classification, "component": component,
            "affected_driver": "unknown", "evidence": ["Synthetic evidence."],
            "reason": "Synthetic classification.", "reproducible_detail": True, "risk": risk,
            "upstream_suspected": False, "reported_django": "5.2",
        }
    return respond


def review_agent(category):
    def respond(request):
        packet = request.packet
        return {
            "schema_version": 1, "repository": packet["repository"], "pr_number": packet["pr_number"],
            "input_sha256": packet["input_sha256"],
            "items": [{"kind": c["kind"], "comment_id": c["id"], "category": category,
                       "summary": "Document the escaping rule."} for c in packet["untrusted_comments"]],
        }
    return respond


def validation_agent(request):
    packet = request.packet
    return {"schema_version": 1, "repository": packet["repository"],
            "input_sha256": packet["input_sha256"], "verdict": "no-concerns", "concerns": []}


def build(state_path=":memory:", *, operations=WRITE_OPERATIONS, healthy=True):
    profile = load_profile()
    auth = Authorization(REPOSITORY, operations, dry_run=not operations)
    github = FakeGitHub(REPOSITORY, auth, labels={"bug", "enhancement", profile["ready_label"]}, issues=[
        {"number": 101, "title": "Identifiers containing ] break quoting", "body": "Synthetic.",
         "state": "open", "labels": []},
        {"number": 102, "title": "Support a new lookup", "body": "Synthetic.", "state": "open",
         "labels": []},
        {"number": 103, "title": "Login problem", "body": "Synthetic.", "state": "open",
         "labels": ["area: connectivity-auth"]},
    ])
    workspace = FakeWorkspace(BASE_FILES, github)
    executor = FakeExecutor(workspace, healthy=healthy)
    runner = FakeRunner({
        "devfoundry-triage": [triage_agent({
            101: ("bug", "query-compilation", "low"),
            102: ("enhancement", "query-compilation", "low"),
            103: ("bug", "connection-authentication", "low")})] * 3,
        "devfoundry-repair": [repair_agent(workspace, initial_fix), repair_agent(workspace, review_fix)],
        "devfoundry-validation": [validation_agent, validation_agent],
        "devfoundry-review": [review_agent("actionable")],
    })
    validator = Validator(workspace, executor, profile, (True, "Simulated disposable database."))
    matrix = {"django_versions": ["5.2", "6.0", "6.1"], "drivers": ["mssql_python", "pyodbc"]}
    controller = Controller(
        repository=REPOSITORY, client=github, runner=runner, store=Store(state_path),
        workspace=workspace, validator=validator, profile=profile,
        config={"pilot_allowlist": [101], "bot_login": "devfoundry-bot", "required_checks": ["CI"]},
        authorization=auth, owner="simulation", matrix=matrix)
    return controller, github, workspace


def run_simulation(state_path=":memory:"):
    """Drive one bug from discovery to READY_FOR_HUMAN; return a transcript."""
    controller, github, workspace = build(state_path)
    transcript = []

    def step(name, result):
        transcript.append({"step": name, "result": result})
        return result

    step("discover", controller.discover(10))
    step("triage", controller.triage(limit=10))
    step("repair-dry-run", controller.repair(101))
    draft = step("repair", controller.repair(101, execute_local=True))
    pr = draft["pr_number"]
    step("reconcile-ci-pending", controller.reconcile(pr))

    head = github.pull_request(pr)["head_sha"]
    github.check_results[head] = {"CI": "success"}
    comment_id = github.next_id()
    github.review_comment_items[pr] = [{"id": comment_id, "author": "maintainer", "path": "mssql/operations.py",
                                        "body": "Please document the escaping rule.", "commit_id": head}]
    github.threads[pr] = [{"id": "T1", "resolved": False, "outdated": False, "comment_ids": [comment_id]}]
    step("reconcile-review-feedback", controller.reconcile(pr, execute_local=True))

    new_head = github.pull_request(pr)["head_sha"]
    step("reconcile-new-head-ci-pending", controller.reconcile(pr))
    github.check_results[new_head] = {"CI": "success"}
    github.threads[pr][0]["resolved"] = True  # the human reviewer resolves the thread
    final = step("reconcile-ready", controller.reconcile(pr))
    transcript.append({"step": "status", "result": controller.status()})
    transcript.append({"step": "mutations", "result": github.mutations})
    controller.store.close()
    if final["state"] != S.READY_FOR_HUMAN:
        raise RuntimeError("Simulation did not reach READY_FOR_HUMAN.")
    return transcript
