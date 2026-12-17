# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""GitHub access through the ``gh`` CLI with argument arrays (no shell).

Reads retry transient server errors; a failed page fails the whole read.
Writes require an explicit :class:`~eng.devfoundry.policy.Authorization` and are
never retried automatically: an uncertain outcome must be reconciled first.
"""

import json
import os
import re
import subprocess
import time

from .contracts import repository_name
from .policy import Authorization

MAX_TEXT = 60000

REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $endCursor) {
        nodes { id isResolved isOutdated
          comments(first: 100) { nodes { databaseId } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

READY_MUTATION = """
mutation($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { isDraft } }
}
"""


class GitHubError(RuntimeError):
    pass


class UncertainWriteError(GitHubError):
    """A write may or may not have happened; reconcile before repeating it."""


def _execute(command, timeout=60):
    environment = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    return subprocess.run(
        command, env=environment, capture_output=True, timeout=timeout, check=False,
        stdin=subprocess.DEVNULL,
    )


def _positive(number, what="Issue"):
    if type(number) is not int or number < 1:
        raise GitHubError(f"{what} number must be a positive integer.")
    return number


class GitHubClient:
    simulated = False

    def __init__(self, repository, execute=_execute, sleep=time.sleep, authorization=None):
        self.repository = repository_name(repository)
        self.owner, self.name = self.repository.split("/")
        self._execute = execute
        self._sleep = sleep
        self.authorization = authorization or Authorization(self.repository)

    # -- transport -------------------------------------------------------
    def _run(self, command, *, write=False):
        for attempt in range(1 if write else 3):
            try:
                response = self._execute(command)
            except FileNotFoundError:
                raise GitHubError("GitHub CLI (gh) was not found.") from None
            except subprocess.TimeoutExpired:
                if write:
                    raise UncertainWriteError("GitHub write timed out; reconcile before retrying.") from None
                raise GitHubError("GitHub read timed out; results are incomplete.") from None
            if response.returncode == 0:
                break
            error = response.stderr.lower()
            if b"rate limit" in error or re.search(rb"\(http 429\)", error):
                raise GitHubError("GitHub rate limit reached; wait for it to reset and retry.")
            if re.search(rb"\(http 50[0234]\)", error):
                if write:
                    raise UncertainWriteError("GitHub write failed with a server error; reconcile before retrying.")
                if attempt < 2:
                    self._sleep(2 ** attempt)
                    continue
            raise GitHubError(
                "GitHub " + ("write" if write else "read")
                + " failed; check gh auth status and repository access.")
        try:
            return json.loads(response.stdout) if response.stdout.strip() else None
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            raise GitHubError("GitHub returned invalid JSON; results are incomplete.") from None

    def _get(self, resource, *, paginated=False, pages=False):
        command = ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        if paginated or pages:
            command.extend(["--paginate", "--slurp"])
        command.append(f"repos/{self.repository}/{resource}")
        data = self._run(command)
        if not (paginated or pages):
            return data
        if not isinstance(data, list) or not data:
            raise GitHubError("GitHub returned an invalid paginated response.")
        if pages:
            return data
        if not all(isinstance(page, list) for page in data):
            raise GitHubError("GitHub returned an invalid paginated response.")
        return [item for page in data for item in page]

    def _write(self, operation, method, resource, fields):
        self.authorization.require(operation, self.repository)
        command = ["gh", "api", "--hostname", "github.com", "--method", method,
                   f"repos/{self.repository}/{resource}"]
        for flag, key, value in fields:
            command.extend([flag, f"{key}={value}"])
        return self._run(command, write=True)

    # -- identity --------------------------------------------------------
    def viewer_access(self):
        """The authenticated login and its role flags on this repository, as GitHub reports them."""
        user = self._run(["gh", "api", "--hostname", "github.com", "--method", "GET", "user"])
        repo = self._run(["gh", "api", "--hostname", "github.com", "--method", "GET",
                          f"repos/{self.repository}"])
        if not isinstance(user, dict) or not isinstance(repo, dict):
            raise GitHubError("GitHub returned an invalid identity response.")
        if str(repo.get("full_name", "")).casefold() != self.repository.casefold():
            raise GitHubError("GitHub returned a different repository than requested.")
        return {"login": user.get("login"), "permissions": repo.get("permissions")}

    # -- issues ----------------------------------------------------------
    def open_issues(self, limit):
        issues = {}
        for item in self._get("issues?state=open&per_page=100", paginated=True):
            if isinstance(item, dict) and "pull_request" in item:
                continue
            issue = _issue(item)
            if issue["state"] != "open":
                raise GitHubError("GitHub returned a non-open issue in open issue discovery.")
            issues.setdefault(issue["number"], issue)
        return list(issues.values())[:limit]

    def issue(self, number):
        _positive(number)
        item = self._get(f"issues/{number}")
        if isinstance(item, dict) and "pull_request" in item:
            raise GitHubError("The requested number belongs to a pull request, not an issue.")
        issue = _issue(item)
        if issue["number"] != number:
            raise GitHubError("GitHub returned a different issue than requested.")
        if issue["state"] != "open":
            raise GitHubError("Only open issues can be processed.")
        return issue

    def comments(self, number):
        """Issue (or PR conversation) comments, paginated and deduplicated."""
        _positive(number)
        comments = {}
        for item in self._get(f"issues/{number}/comments?per_page=100", paginated=True):
            if (
                not isinstance(item, dict) or type(item.get("id")) is not int
                or item["id"] < 1 or not isinstance(item.get("body"), str)
            ):
                raise GitHubError("GitHub returned an invalid issue comment.")
            comment = {"id": item["id"], "body": item["body"], "author": _login(item)}
            if comments.setdefault(item["id"], comment) != comment:
                raise GitHubError("A comment changed during ingestion; retry.")
        return list(comments.values())

    def labels(self):
        items = self._get("labels?per_page=100", paginated=True)
        if not all(isinstance(i, dict) and isinstance(i.get("name"), str) for i in items):
            raise GitHubError("GitHub returned an invalid label.")
        return {item["name"] for item in items}

    def linked_open_pull_requests(self, number):
        _positive(number)
        linked = set()
        for event in self._get(f"issues/{number}/timeline?per_page=100", paginated=True):
            if not isinstance(event, dict):
                raise GitHubError("GitHub returned an invalid timeline event.")
            source = (event.get("source") or {}).get("issue") or {}
            if (event.get("event") == "cross-referenced" and "pull_request" in source
                    and source.get("state") == "open" and type(source.get("number")) is int):
                linked.add(source["number"])
        return sorted(linked)

    # -- pull requests ----------------------------------------------------
    def pull_requests_for_branch(self, branch):
        items = self._get(
            f"pulls?state=all&head={self.owner}:{branch}&per_page=100", paginated=True)
        return [_pull(item) for item in items]

    def pull_request(self, number):
        _positive(number, "Pull request")
        pr = _pull(self._get(f"pulls/{number}"))
        if pr["number"] != number:
            raise GitHubError("GitHub returned a different pull request than requested.")
        return pr

    def reviews(self, number):
        _positive(number, "Pull request")
        out = []
        for item in self._get(f"pulls/{number}/reviews?per_page=100", paginated=True):
            if not isinstance(item, dict) or type(item.get("id")) is not int:
                raise GitHubError("GitHub returned an invalid review.")
            out.append({"id": item["id"], "author": _login(item), "state": item.get("state"),
                        "commit_id": item.get("commit_id"), "body": item.get("body") or ""})
        return out

    def review_comments(self, number):
        _positive(number, "Pull request")
        out = []
        for item in self._get(f"pulls/{number}/comments?per_page=100", paginated=True):
            if (not isinstance(item, dict) or type(item.get("id")) is not int
                    or not isinstance(item.get("body"), str)):
                raise GitHubError("GitHub returned an invalid review comment.")
            out.append({"id": item["id"], "author": _login(item), "body": item["body"],
                        "path": item.get("path"), "commit_id": item.get("commit_id")})
        return out

    def review_threads(self, number):
        _positive(number, "Pull request")
        command = [
            "gh", "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
            "-f", f"query={REVIEW_THREADS_QUERY}", "-f", f"owner={self.owner}",
            "-f", f"name={self.name}", "-F", f"number={number}",
        ]
        pages = self._run(command)
        threads = {}
        try:
            for page in pages:
                connection = page["data"]["repository"]["pullRequest"]["reviewThreads"]
                for node in connection["nodes"]:
                    threads[node["id"]] = {
                        "id": node["id"], "resolved": bool(node["isResolved"]),
                        "outdated": bool(node["isOutdated"]),
                        "comment_ids": [c["databaseId"] for c in node["comments"]["nodes"]],
                    }
        except (TypeError, KeyError):
            raise GitHubError("GitHub returned invalid review threads.") from None
        return list(threads.values())

    def checks(self, sha):
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise GitHubError("Checks require a full commit SHA.")
        runs = {}
        for page in self._get(f"commits/{sha}/check-runs?per_page=100", pages=True):
            if not isinstance(page, dict) or not isinstance(page.get("check_runs"), list):
                raise GitHubError("GitHub returned invalid check runs.")
            for run in page["check_runs"]:
                if run.get("head_sha") not in (None, sha):
                    continue
                name, run_id = run.get("name"), run.get("id", 0)
                if name not in runs or run_id > runs[name][0]:
                    runs[name] = (run_id, _check_state(run))
        status = self._get(f"commits/{sha}/status")
        if not isinstance(status, dict) or not isinstance(status.get("statuses"), list):
            raise GitHubError("GitHub returned an invalid commit status.")
        states = {name: state for name, (_, state) in runs.items()}
        for item in status["statuses"]:
            state = item.get("state")
            states[item.get("context")] = (
                "success" if state == "success" else "pending" if state == "pending" else "failure")
        return [{"name": name, "state": state} for name, state in sorted(states.items())]

    # -- gated writes (no merge, no approve) -------------------------------
    def add_labels(self, number, labels):
        _positive(number)
        return self._write("label", "POST", f"issues/{number}/labels",
                           [("-f", "labels[]", label) for label in labels])

    def create_draft_pull_request(self, *, title, head, base, body):
        data = self._write("create-pr", "POST", "pulls", [
            ("-f", "title", title[:250]), ("-f", "head", head), ("-f", "base", base),
            ("-f", "body", body[:MAX_TEXT]), ("-F", "draft", "true"),
        ])
        return _pull(data)

    def post_comment(self, number, body):
        _positive(number)
        return self._write("comment", "POST", f"issues/{number}/comments",
                           [("-f", "body", body[:MAX_TEXT])])

    def reply_to_review_comment(self, number, comment_id, body):
        _positive(number, "Pull request")
        _positive(comment_id, "Comment")
        return self._write("comment", "POST", f"pulls/{number}/comments/{comment_id}/replies",
                           [("-f", "body", body[:MAX_TEXT])])

    def mark_ready_for_review(self, number):
        pr = self.pull_request(number)
        self.authorization.require("ready", self.repository)
        return self._run([
            "gh", "api", "graphql", "--hostname", "github.com",
            "-f", f"query={READY_MUTATION}", "-f", f"id={pr['node_id']}",
        ], write=True)


def _login(item):
    user = item.get("user") or {}
    return user.get("login") if isinstance(user, dict) else None


def _check_state(run):
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion")
    return conclusion if conclusion in ("success", "neutral", "skipped") else "failure"


def _issue(item):
    if (
        not isinstance(item, dict) or type(item.get("number")) is not int or item["number"] < 1
        or not isinstance(item.get("title"), str)
        or item.get("state") not in ("open", "closed")
        or "body" not in item
        or (item["body"] is not None and not isinstance(item["body"], str))
        or not isinstance(item.get("labels"), list)
        or not all(isinstance(label, dict) and isinstance(label.get("name"), str)
                   for label in item["labels"])
    ):
        raise GitHubError("GitHub returned an invalid issue.")
    return {
        "number": item["number"],
        "title": item["title"],
        "body": item["body"],
        "state": item["state"],
        "labels": [label["name"] for label in item["labels"]],
    }


def _pull(item):
    try:
        return {
            "number": item["number"], "state": item["state"], "draft": bool(item.get("draft")),
            "head_ref": item["head"]["ref"], "head_sha": item["head"]["sha"],
            "base_ref": item["base"]["ref"], "node_id": item.get("node_id"),
            "author": _login(item), "merged": bool(item.get("merged_at")),
        }
    except (TypeError, KeyError):
        raise GitHubError("GitHub returned an invalid pull request.") from None
