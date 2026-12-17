# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Versioned, strictly validated contracts exchanged with agents."""

import hashlib
import json
import re
from pathlib import Path

SCHEMA_VERSION = 1
CLASSIFICATIONS = {"bug", "enhancement", "feature", "needs-information"}
COMPONENTS = {
    "query-compilation", "schema-migrations", "introspection", "field-conversion",
    "connection-authentication", "transactions", "driver-compatibility",
    "performance", "documentation", "security", "unknown",
}
DRIVERS = {"pyodbc", "mssql_python", "both", "unknown"}
RISKS = {"low", "medium", "high"}
REPAIR_OUTCOMES = {
    "fixed", "not-reproduced", "environment-failure", "upstream-defect", "unsafe-scope",
}
REVIEW_CATEGORIES = {"actionable", "clarification", "informational", "human-only"}
VALIDATION_VERDICTS = {"no-concerns", "concerns"}
MAX_INPUT_BYTES = 256 * 1024
MAX_RESULT_BYTES = 64 * 1024
SHA_PATTERN = re.compile(r"[0-9a-f]{7,64}")
TEST_LABEL_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
VERSION_PATTERN = re.compile(r"\d+\.\d+(\.\d+)?")

TRIAGE_KEYS = {
    "schema_version", "repository", "issue_number", "input_sha256", "classification",
    "component", "affected_driver", "evidence", "reason", "reproducible_detail", "risk",
    "upstream_suspected", "reported_django",
}
REPAIR_KEYS = {
    "schema_version", "repository", "issue_number", "input_sha256", "outcome", "layer",
    "root_cause", "regression_tests", "targeted_tests", "expected_failure", "evidence",
    "reason",
}
REVIEW_KEYS = {"schema_version", "repository", "pr_number", "input_sha256", "items"}
VALIDATION_KEYS = {"schema_version", "repository", "input_sha256", "verdict", "concerns"}


class ContractError(ValueError):
    pass


def repository_name(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+", value,
    ) or value.split("/")[1] in {".", ".."}:
        raise ContractError("Repository must have the form OWNER/REPO.")
    return value.lower()


def fingerprint(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(encoded) > MAX_INPUT_BYTES:
        raise ContractError("Agent input exceeds the handoff limit; handle it manually.")
    return hashlib.sha256(encoded).hexdigest()


def _sealed(payload):
    payload["input_sha256"] = fingerprint(payload)
    return payload


def issue_input(repository, issue, comments):
    """Build the triage packet. Everything under ``untrusted_issue`` is data."""
    return _sealed({
        "schema_version": SCHEMA_VERSION,
        "repository": repository,
        "issue_number": issue["number"],
        "untrusted_issue": {
            "title": issue["title"],
            "body": issue["body"],
            "labels": sorted(issue["labels"], key=str.casefold),
            "comments": [
                {"id": c["id"], "body": c["body"]}
                for c in sorted(comments, key=lambda comment: comment["id"])
            ],
        },
    })


def repair_input(repository, issue, triage, base_sha, plan, attempt, feedback):
    return _sealed({
        "schema_version": SCHEMA_VERSION,
        "repository": repository,
        "issue_number": issue["number"],
        "base_sha": base_sha,
        "attempt": attempt,
        "plan": plan,
        "triage": {k: triage[k] for k in ("classification", "component", "affected_driver")},
        "untrusted_issue": {"title": issue["title"], "body": issue["body"]},
        "untrusted_feedback": feedback,
    })


def review_input(repository, pr_number, head_sha, comments):
    return _sealed({
        "schema_version": SCHEMA_VERSION,
        "repository": repository,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "untrusted_comments": sorted(comments, key=lambda c: (c["kind"], c["id"])),
    })


def validation_input(repository, issue_number, base_sha, head_sha, diff, evidence):
    return _sealed({
        "schema_version": SCHEMA_VERSION,
        "repository": repository,
        "issue_number": issue_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff": diff[:MAX_INPUT_BYTES // 2],
        "evidence": evidence,
    })


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("Agent result JSON contains a duplicate key.")
        result[key] = value
    return result


def parse_result(raw):
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if len(raw) > MAX_RESULT_BYTES:
        raise ContractError("Agent result exceeds the size limit.")
    try:
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ContractError("Agent result must be one UTF-8 JSON object.") from None


def read_json_file(path: Path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_RESULT_BYTES + 1)
    return parse_result(raw)


def read_result(path: Path, packet):
    return validate_result(read_json_file(path), packet)


def _identity(result, packet, keys, name):
    for key in keys:
        expected = packet[key]
        if type(result.get(key)) is not type(expected) or result[key] != expected:
            raise ContractError(f"{name} result has a mismatched {key}.")


def _choice(result, key, choices, name):
    if not isinstance(result[key], str) or result[key] not in choices:
        raise ContractError(f"{name} result has an invalid {key}.")


def _short_text(value, limit=500):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _text_list(value, low, high, limit=500):
    return (
        isinstance(value, list) and low <= len(value) <= high
        and all(_short_text(item, limit) for item in value)
    )


def _shape(result, keys, name):
    if not isinstance(result, dict) or result.keys() != keys:
        raise ContractError(f"{name} result does not match the v1 contract.")


def validate_result(result, packet):
    """Validate a triage (classification) result against its packet."""
    name = "Classification"
    _shape(result, TRIAGE_KEYS, name)
    _identity(result, packet, ("schema_version", "repository", "issue_number", "input_sha256"), name)
    _choice(result, "classification", CLASSIFICATIONS, name)
    _choice(result, "component", COMPONENTS, name)
    _choice(result, "affected_driver", DRIVERS, name)
    _choice(result, "risk", RISKS, name)
    if not _text_list(result["evidence"], 1, 5):
        raise ContractError("Classification evidence must contain 1 to 5 short strings.")
    if not _short_text(result["reason"]):
        raise ContractError("Classification result requires a short reason.")
    for key in ("reproducible_detail", "upstream_suspected"):
        if type(result[key]) is not bool:
            raise ContractError(f"Classification result has an invalid {key}.")
    reported = result["reported_django"]
    if reported is not None and not (
        isinstance(reported, str) and VERSION_PATTERN.fullmatch(reported)
    ):
        raise ContractError("Classification result has an invalid reported_django.")
    return result


def _test_labels(value, low, high):
    return (
        isinstance(value, list) and low <= len(value) <= high
        and all(isinstance(v, str) and len(v) <= 300 and TEST_LABEL_PATTERN.fullmatch(v)
                for v in value)
    )


def validate_repair_result(result, packet):
    name = "Repair"
    _shape(result, REPAIR_KEYS, name)
    _identity(result, packet, ("schema_version", "repository", "issue_number", "input_sha256"), name)
    _choice(result, "outcome", REPAIR_OUTCOMES, name)
    _choice(result, "layer", COMPONENTS, name)
    if not _short_text(result["root_cause"], 4000) or not _short_text(result["reason"]):
        raise ContractError("Repair result requires a root cause and a short reason.")
    if not _text_list(result["evidence"], 1, 10):
        raise ContractError("Repair evidence must contain 1 to 10 short strings.")
    fixed = result["outcome"] == "fixed"
    if not _test_labels(result["regression_tests"], 1 if fixed else 0, 10):
        raise ContractError("Repair result has invalid regression_tests.")
    if not _test_labels(result["targeted_tests"], 0, 20):
        raise ContractError("Repair result has invalid targeted_tests.")
    expected = result["expected_failure"]
    if not (_short_text(expected, 200) if fixed else expected is None or _short_text(expected, 200)):
        raise ContractError("A fixed repair must name its expected failure signature.")
    return result


def validate_review_result(result, packet):
    name = "Review"
    _shape(result, REVIEW_KEYS, name)
    _identity(result, packet, ("schema_version", "repository", "pr_number", "input_sha256"), name)
    items = result["items"]
    expected = {(c["kind"], c["id"]) for c in packet["untrusted_comments"]}
    if not isinstance(items, list):
        raise ContractError("Review result items must be a list.")
    seen = set()
    for item in items:
        if (
            not isinstance(item, dict) or item.keys() != {"kind", "comment_id", "category", "summary"}
            or type(item["comment_id"]) is not int or not isinstance(item["kind"], str)
            or item["category"] not in REVIEW_CATEGORIES or not _short_text(item["summary"])
        ):
            raise ContractError("Review result has an invalid item.")
        key = (item["kind"], item["comment_id"])
        if key in seen:
            raise ContractError("Review result classifies a comment twice.")
        seen.add(key)
    if seen != expected:
        raise ContractError("Review result must classify exactly the supplied comments.")
    return result


def validate_validation_result(result, packet):
    name = "Validation review"
    _shape(result, VALIDATION_KEYS, name)
    _identity(result, packet, ("schema_version", "repository", "input_sha256"), name)
    _choice(result, "verdict", VALIDATION_VERDICTS, name)
    concerns = result["concerns"]
    if not _text_list(concerns, 0, 10) or (result["verdict"] == "concerns") != bool(concerns):
        raise ContractError("Validation review concerns must match its verdict.")
    return result


def is_sha(value):
    return isinstance(value, str) and bool(SHA_PATTERN.fullmatch(value))
