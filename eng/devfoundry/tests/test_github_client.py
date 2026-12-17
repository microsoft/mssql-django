# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

import inspect
import json
import subprocess
import unittest
from unittest.mock import Mock

from eng.devfoundry import github_client
from eng.devfoundry.github_client import GitHubClient, GitHubError, UncertainWriteError
from eng.devfoundry.policy import Authorization, AuthorizationError

SHA = "a" * 40


def issue(number=12, state="open", labels=()):
    return {"number": number, "state": state, "title": "Synthetic report", "body": None,
            "labels": [{"name": label} for label in labels]}


def response(payload=None, *, stderr=b"", returncode=0):
    return subprocess.CompletedProcess([], returncode, json.dumps(payload).encode(), stderr)


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.execute = Mock()
        self.sleep = Mock()
        self.client = GitHubClient("owner/repo", self.execute, self.sleep)

    def test_paginated_discovery_excludes_prs_and_deduplicates_before_limiting(self):
        self.execute.return_value = response([
            [{"pull_request": {}, "number": 2}, issue()],
            [issue(), issue(13), issue(14)],
        ])
        self.assertEqual([x["number"] for x in self.client.open_issues(2)], [12, 13])
        self.execute.assert_called_once_with([
            "gh", "api", "--hostname", "github.com", "--method", "GET", "--paginate", "--slurp",
            "repos/owner/repo/issues?state=open&per_page=100",
        ])

    def test_empty_backlog_is_not_a_failed_page(self):
        self.execute.return_value = response([[]])
        self.assertEqual(self.client.open_issues(10), [])
        self.execute.return_value = response([[issue()]], returncode=1)
        with self.assertRaisesRegex(GitHubError, "GitHub read failed"):
            self.client.open_issues(10)

    def test_malformed_pages_fail_the_whole_read(self):
        for invalid in ([[issue()], {}], [[issue()], [{"number": 13}]], []):
            with self.subTest(invalid=invalid):
                self.execute.return_value = response(invalid)
                with self.assertRaises(GitHubError):
                    self.client.open_issues(1)
        self.execute.return_value = subprocess.CompletedProcess([], 0, b"{not json", b"")
        with self.assertRaisesRegex(GitHubError, "invalid JSON"):
            self.client.open_issues(1)

    def test_server_failure_retries_but_rate_limit_stops(self):
        self.execute.side_effect = [
            response(returncode=1, stderr=b"gh: Bad Gateway (HTTP 502)"),
            response(returncode=1, stderr=b"gh: API rate limit exceeded (HTTP 403)"),
        ]
        with self.assertRaisesRegex(GitHubError, "rate limit"):
            self.client.open_issues(1)
        self.sleep.assert_called_once_with(1)
        self.assertEqual(self.execute.call_count, 2)

    def test_viewer_access_reads_identity_and_role_for_the_target_repository(self):
        self.execute.side_effect = [
            response({"login": "octo"}),
            response({"full_name": "Owner/Repo", "permissions": {"maintain": True}}),
        ]
        self.assertEqual(self.client.viewer_access(),
                         {"login": "octo", "permissions": {"maintain": True}})
        self.assertEqual(self.execute.call_args_list[1].args[0][-1], "repos/owner/repo")
        self.execute.side_effect = [response({"login": "octo"}),
                                    response({"full_name": "other/repo", "permissions": {}})]
        with self.assertRaisesRegex(GitHubError, "different repository"):
            self.client.viewer_access()

    def test_closed_issues_and_prs_are_not_processed(self):
        for payload in (issue(state="closed"), {**issue(), "pull_request": {}}):
            with self.subTest(payload=payload):
                self.execute.return_value = response(payload)
                with self.assertRaises(GitHubError):
                    self.client.issue(12)

    def test_checks_combine_runs_and_statuses_and_keep_latest_run(self):
        self.execute.side_effect = [
            response([{"check_runs": [
                {"id": 1, "name": "CI", "status": "completed", "conclusion": "failure", "head_sha": SHA},
                {"id": 2, "name": "CI", "status": "completed", "conclusion": "success", "head_sha": SHA},
                {"id": 3, "name": "Lint", "status": "in_progress", "head_sha": SHA}]}]),
            response({"statuses": [{"context": "Azure", "state": "error"}]}),
        ]
        self.assertEqual(self.client.checks(SHA), [
            {"name": "Azure", "state": "failure"}, {"name": "CI", "state": "success"},
            {"name": "Lint", "state": "pending"}])


class WriteTests(unittest.TestCase):
    def client(self, *operations, execute=None):
        auth = Authorization("owner/repo", operations, dry_run=not operations)
        return GitHubClient("owner/repo", execute or Mock(), Mock(), authorization=auth)

    def test_dry_run_and_unauthorized_writes_never_execute(self):
        for client in (self.client(), self.client("comment")):
            with self.subTest(operations=client.authorization.operations):
                with self.assertRaises(AuthorizationError):
                    client.add_labels(12, ["bug"])
                client._execute.assert_not_called()

    def test_authorization_is_bound_to_one_repository(self):
        auth = Authorization("other/repo", {"label"}, dry_run=False)
        client = GitHubClient("owner/repo", Mock(), Mock(), authorization=auth)
        with self.assertRaisesRegex(AuthorizationError, "different repository"):
            client.add_labels(12, ["bug"])
        with self.assertRaises(AuthorizationError):
            Authorization("owner/repo", {"merge"}, dry_run=False)
        with self.assertRaises(AuthorizationError):
            Authorization("owner/repo", {"label"})  # operations while still in dry run

    def test_failed_writes_are_uncertain_and_not_retried(self):
        execute = Mock(return_value=response(returncode=1, stderr=b"(HTTP 502)"))
        client = self.client("comment", execute=execute)
        with self.assertRaises(UncertainWriteError):
            client.post_comment(12, "hello")
        execute.assert_called_once()
        execute = Mock(side_effect=subprocess.TimeoutExpired("gh", 60))
        with self.assertRaises(UncertainWriteError):
            self.client("comment", execute=execute).post_comment(12, "hello")

    def test_authorized_label_write_uses_argument_arrays(self):
        execute = Mock(return_value=response([{"name": "bug"}]))
        self.client("label", execute=execute).add_labels(12, ["bug"])
        execute.assert_called_once_with([
            "gh", "api", "--hostname", "github.com", "--method", "POST",
            "repos/owner/repo/issues/12/labels", "-f", "labels[]=bug"])

    def test_there_is_no_merge_or_approve_path(self):
        source = inspect.getsource(github_client).lower()
        for forbidden in ("/merge", "mergepullrequest", "automerge", "addpullrequestreview",
                          "event=approve", "/reviews\", \"post"):
            self.assertNotIn(forbidden, source)
        self.assertFalse([n for n in dir(GitHubClient) if "merge" in n or "approve" in n])


if __name__ == "__main__":
    unittest.main()
