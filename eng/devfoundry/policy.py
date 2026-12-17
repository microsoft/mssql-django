# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Deterministic authorization, eligibility and readiness policy.

Agents propose; this module decides. Nothing here calls GitHub or an agent.
"""

TYPE_CLASSIFICATIONS = ("bug", "enhancement", "feature", "needs-information")
ESCALATE_COMPONENTS = frozenset({"security", "connection-authentication"})
# Remote mutations the factory can ever perform. Merge and approve are
# deliberately absent: no authorization can enable them.
WRITE_OPERATIONS = frozenset({"label", "push", "create-pr", "comment", "ready"})


class AuthorizationError(PermissionError):
    pass


class Authorization:
    """Explicit, per-operation remote-write authorization. Dry run by default."""

    def __init__(self, repository, operations=(), *, dry_run=True):
        unknown = set(operations) - WRITE_OPERATIONS
        if unknown:
            raise AuthorizationError(
                "Unsupported write operation(s): " + ", ".join(sorted(unknown)))
        if operations and dry_run:
            raise AuthorizationError("Write authorization requires disabling dry run.")
        self.repository = repository
        self.operations = frozenset(operations)
        self.dry_run = dry_run

    def allows(self, operation):
        return not self.dry_run and operation in self.operations

    def require(self, operation, repository):
        if operation not in WRITE_OPERATIONS:
            raise AuthorizationError(f"'{operation}' is never performed by DevFoundry.")
        if self.dry_run:
            raise AuthorizationError(f"Dry run: '{operation}' was not performed.")
        if repository != self.repository:
            raise AuthorizationError("Write authorization targets a different repository.")
        if operation not in self.operations:
            raise AuthorizationError(f"'{operation}' is not authorized for this run.")


# GitHub repository roles, lowest to highest, as reported in ``permissions``.
REPOSITORY_ROLES = ("pull", "triage", "push", "maintain", "admin")


def require_maintainer(access, required, repository):
    """Fail closed unless GitHub reports ``required`` (or higher) for the caller."""
    if required not in REPOSITORY_ROLES:
        raise AuthorizationError(f"Unknown repository role '{required}' in the profile.")
    login = access.get("login") if isinstance(access, dict) else None
    permissions = access.get("permissions") if isinstance(access, dict) else None
    if not isinstance(login, str) or not login or not isinstance(permissions, dict):
        raise AuthorizationError("Could not verify the GitHub identity running DevFoundry.")
    granted = REPOSITORY_ROLES[REPOSITORY_ROLES.index(required):]
    if not any(permissions.get(role) is True for role in granted):
        raise AuthorizationError(
            f"{login} does not have the '{required}' role on {repository}; "
            "only repository maintainers can run the DevFoundry flow.")
    return login


def _labels(issue_or_packet):
    labels = issue_or_packet.get("labels")
    if labels is None:
        labels = issue_or_packet["untrusted_issue"]["labels"]
    return {label.casefold() for label in labels}


def human_type_labels(labels, profile):
    mapping = profile["classification_labels"]
    return {
        cls for cls in TYPE_CLASSIFICATIONS
        if mapping.get(cls) and mapping[cls].casefold() in labels
    }


def triage_disposition(packet, result, profile):
    """Return (status, reason); status is human-triage, triaged or candidate."""
    labels = _labels(packet)
    escalation = {label.casefold() for label in profile["escalation_labels"]}
    if labels & escalation or result["component"] in ESCALATE_COMPONENTS:
        return "human-triage", "Security and authentication reports require human triage."
    if human_type_labels(labels, profile) - {result["classification"]}:
        return "human-triage", "Existing classification labels conflict with the proposal."
    if result["upstream_suspected"]:
        return "human-triage", "Suspected upstream (Django, driver or SQL Server) defect."
    if result["classification"] != "bug":
        return "triaged", "Not a bug; triage complete, no repair."
    return "candidate", "Bug proposal; eligibility is decided by policy."


def eligibility(issue, result, *, allowlist, open_prs, lease_owner, owner, supported):
    """Return a list of reasons the issue is ineligible (empty when eligible)."""
    reasons = []
    if issue["state"] != "open":
        reasons.append("Issue is not open.")
    if result["classification"] != "bug":
        reasons.append("Only bugs are eligible for automated repair.")
    if not result["reproducible_detail"]:
        reasons.append("Insufficient reproduction detail.")
    if result["risk"] != "low":
        reasons.append(f"Scope risk is {result['risk']}; only low-risk issues are eligible.")
    if result["component"] in ESCALATE_COMPONENTS:
        reasons.append("Component requires human handling.")
    if issue["number"] not in allowlist:
        reasons.append("Issue is not in the pilot allowlist.")
    if open_prs:
        reasons.append("An open pull request already references this issue: "
                       + ", ".join(f"#{n}" for n in sorted(open_prs)))
    if lease_owner and lease_owner != owner:
        reasons.append("Another execution holds the issue lease.")
    if not supported:
        reasons.append("Reported Django version is outside the supported matrix.")
    return reasons


def label_plan(issue, result, status, repo_labels, profile):
    """Propose an existing classification label; never invent labels."""
    label = profile["classification_labels"].get(result["classification"])
    if status == "human-triage":
        return {"action": "none", "reason": "Human triage required."}
    if not label:
        return {"action": "none", "reason": "No label is mapped for this classification."}
    if label.casefold() not in {name.casefold() for name in repo_labels}:
        return {"action": "missing-label", "label": label,
                "reason": "Repository lacks this label; creation requires a maintainer."}
    if label.casefold() in _labels(issue):
        return {"action": "none", "label": label, "reason": "Label already present."}
    return {"action": "add", "label": label}


def required_drivers(affected_driver, changed_paths, profile):
    """Drivers whose test runs are mandatory for this change."""
    supported = list(profile["drivers"])
    shared = profile["shared_paths"]
    if affected_driver in ("both", "unknown") or any(
        path.startswith(prefix) for path in changed_paths for prefix in shared
    ):
        return supported
    return [affected_driver] if affected_driver in supported else supported


def readiness_gates(*, pr, expected_branch, expected_sha, validated_shas, checks,
                    required_checks, unprocessed, threads, reviews, blocking_comments,
                    own_login):
    """Evaluate every mandatory gate; all must pass for human handoff."""
    gates = []

    def gate(name, passed, detail=""):
        gates.append({"gate": name, "passed": bool(passed), "detail": detail})

    gate("pr-open", pr["state"] == "open", pr["state"])
    gate("expected-branch", pr["head_ref"] == expected_branch, pr["head_ref"])
    gate("expected-head", pr["head_sha"] == expected_sha,
         "head changed outside the factory" if pr["head_sha"] != expected_sha else "")
    gate("validated-current-head", pr["head_sha"] in validated_shas,
         "" if pr["head_sha"] in validated_shas else "no independent validation for this SHA")

    states = {check["name"]: check["state"] for check in checks}
    missing = [name for name in required_checks if name not in states]
    bad = sorted(name for name, state in states.items()
                 if state not in ("success", "neutral", "skipped"))
    gate("ci-success", states and not missing and not bad,
         "no CI reported" if not states else
         "; ".join(filter(None, [
             "missing: " + ", ".join(missing) if missing else "",
             "not successful: " + ", ".join(bad) if bad else ""])))

    gate("no-new-comments", not unprocessed, f"{len(unprocessed)} unprocessed")
    open_threads = [t["id"] for t in threads if not t["resolved"] and not t["outdated"]]
    gate("threads-resolved", not open_threads, f"{len(open_threads)} unresolved")

    latest = {}
    for review in reviews:
        if review["author"] == own_login or review["state"] in ("COMMENTED", "PENDING"):
            continue
        latest[review["author"]] = review["state"]
    requested = sorted(a for a, s in latest.items() if s == "CHANGES_REQUESTED")
    gate("no-change-requests", not requested, ", ".join(requested))
    gate("no-human-only-feedback", not blocking_comments,
         f"{len(blocking_comments)} comment(s) need a human")
    return gates
