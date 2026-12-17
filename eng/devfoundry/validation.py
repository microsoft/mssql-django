# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Independent, deterministic validation of candidate repairs.

Runs the repository's own Django test runner in fresh worktrees: the
regression test must fail on the base (for the expected reason) and pass on
the candidate, on every required driver. Agent claims are never evidence.
"""

import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .agent_runner import redact, worker_environment
from .policy import required_drivers

PROFILE_PATH = Path(__file__).with_name("driver_profile.json")

ENVIRONMENT_MARKERS = (
    "Login failed", "Data source name not found", "Can't open lib", "Unable to connect",
    "TCP Provider", "Login timeout expired", "Named Pipes Provider", "SSL Provider",
    "Got an error creating the test database", "ImproperlyConfigured",
    "No module named 'django'", "No module named 'pyodbc'", "No module named 'mssql_python'",
    "('08001'", "[08001]", "Connection refused",
)
COLLECTION_MARKERS = ("unittest.loader._FailedTest", "unittest.loader.ModuleImportFailure")
SKIP_ADDED = re.compile(
    r"@(unittest\.)?(skip|skipIf|skipUnless|skipIfDBFeature|skipUnlessDBFeature|expectedFailure)\b"
    r"|\.skipTest\(|pytest\.mark\.(skip|xfail)")
ASSERTION = re.compile(r"\bself\.assert\w*\(|^\s*assert\b|\bself\.fail\(")
FLAG_LOWERED = re.compile(r"^\s*((supports|has|can|uses)_\w+)\s*=\s*False\b")
FLAG_TRUE = re.compile(r"^\s*((supports|has|can|uses)_\w+)\s*=\s*True\b")


def load_profile(path=PROFILE_PATH):
    with Path(path).open(encoding="utf-8") as stream:
        profile = json.load(stream)
    required = {"base_branch", "branch_prefix", "drivers", "shared_paths", "product_paths",
                "test_paths", "forbidden_paths", "classification_labels", "escalation_labels",
                "ready_label", "health_command", "test_command", "max_repair_attempts",
                "maintainer_role"}
    if profile.get("schema_version") != 1 or not required <= profile.keys():
        raise ValueError("Driver profile is missing required keys.")
    return profile


# -- support matrix (derived from repository configuration, not hardcoded) ----

def _expand(spec):
    parts = re.split(r"(\{[^}]*\})", spec)
    choices = [[c.strip() for c in p[1:-1].split(",")] if p.startswith("{") else [p]
               for p in parts if p]
    return ["".join(combo) for combo in itertools.product(*choices)]


def support_matrix(repo_root):
    """Read the executed matrix from tox.ini and the declared range from setup.py."""
    repo_root = Path(repo_root)
    tox = (repo_root / "tox.ini").read_text(encoding="utf-8")
    match = re.search(r"^envlist\s*=\s*\n?((?:[ \t]+.*\n?)+)", tox, re.M)
    environments = []
    for line in (match.group(1).splitlines() if match else []):
        for env in _expand(line.strip()):
            factors = env.split("-")
            python = next((f for f in factors if re.fullmatch(r"py\d{3,}", f)), None)
            django = next((f for f in factors if re.fullmatch(r"django\d{2,}", f)), None)
            if not python or not django:
                continue
            environments.append({
                "python": f"{python[2]}.{python[3:]}",
                "django": f"{django[6]}.{django[7:]}",
                "driver": "mssql_python" if "mssqlpython" in factors else "pyodbc",
            })
    setup = (repo_root / "setup.py").read_text(encoding="utf-8")
    declared = re.search(r"['\"]django>=([\d.]+),<([\d.]+)['\"]", setup, re.I)
    return {
        "environments": environments,
        "django_range": declared.groups() if declared else None,
        "django_versions": sorted({e["django"] for e in environments}),
        "drivers": sorted({e["driver"] for e in environments}),
    }


def django_supported(version, matrix):
    if version is None:
        return True
    major_minor = ".".join(version.split(".")[:2])
    return major_minor in matrix["django_versions"]


# -- environment ---------------------------------------------------------------

def environment_status(config, environ=None):
    """Only an explicitly approved, disposable database may run tests."""
    environ = os.environ if environ is None else environ
    settings = (config or {}).get("test_environment") or {}
    if settings.get("disposable") is not True:
        return False, "No approved disposable SQL Server test environment is configured."
    host = environ.get("MSSQL_HOST", "localhost")
    approved = {h.casefold() for h in settings.get("approved_hosts", [])}
    if host.casefold() not in approved:
        return False, "The configured database host is not an approved disposable target."
    return True, "Approved disposable database target."


# -- test output -------------------------------------------------------------

@dataclass
class TestOutcome:
    exit_code: int
    ran: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    expected_failures: int = 0
    unexpected_successes: int = 0
    summary: str = ""
    environment_failure: bool = False
    collection_error: bool = False
    timed_out: bool = False
    tail: str = ""

    @property
    def green(self):
        return (self.exit_code == 0 and self.summary == "OK" and self.ran > 0
                and not self.failures and not self.errors and not self.environment_failure
                and not self.collection_error and not self.unexpected_successes)

    @property
    def red(self):
        return (self.exit_code != 0 and self.summary == "FAILED" and self.ran > 0
                and (self.failures or self.errors) and not self.environment_failure
                and not self.collection_error and not self.timed_out)


def parse_test_output(output, exit_code, timed_out=False):
    outcome = TestOutcome(exit_code=exit_code, timed_out=timed_out, tail=redact(output[-16000:]))
    ran = re.findall(r"^Ran (\d+) tests? in ", output, re.M)
    outcome.ran = int(ran[-1]) if ran else 0
    summaries = re.findall(r"^(OK|FAILED)(?: \((.*)\))?\s*$", output, re.M)
    if summaries:
        outcome.summary, details = summaries[-1]
        for part in filter(None, (p.strip() for p in details.split(","))):
            key, _, value = part.partition("=")
            field = key.strip().replace(" ", "_")
            if field in ("failures", "errors", "skipped", "expected_failures",
                         "unexpected_successes") and value.strip().isdigit():
                setattr(outcome, field, int(value))
    outcome.environment_failure = timed_out or any(m in output for m in ENVIRONMENT_MARKERS) or (
        exit_code != 0 and outcome.ran == 0)
    outcome.collection_error = any(m in output for m in COLLECTION_MARKERS)
    return outcome


# -- diff scope ----------------------------------------------------------------

def _matches(path, prefixes):
    return any(path == p or path.startswith(p) for p in prefixes)


def check_scope(changed, deleted, diff_text, profile):
    tests = [p for p in changed if _matches(p, profile["test_paths"])]
    product = [p for p in changed if _matches(p, profile["product_paths"])]
    allowed = profile["test_paths"] + profile["product_paths"] + profile.get("allowed_extra_paths", [])
    violations = []
    for path in changed:
        if _matches(path, profile["forbidden_paths"]):
            violations.append(f"Forbidden path changed: {path}")
        elif not _matches(path, allowed):
            violations.append(f"Path outside the repair scope: {path}")
    for path in deleted:
        if _matches(path, profile["test_paths"]):
            violations.append(f"Test file deleted: {path}")
    current, added, removed = None, {}, {}
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            continue
        if current is None or line.startswith("--- "):
            continue
        if line.startswith("+"):
            added.setdefault(current, []).append(line[1:])
        elif line.startswith("-"):
            removed.setdefault(current, []).append(line[1:])
    for path in set(added) | set(removed):
        plus, minus = added.get(path, []), removed.get(path, [])
        if any(SKIP_ADDED.search(line) for line in plus):
            violations.append(f"Adds a test skip or expected failure: {path}")
        if _matches(path, profile["test_paths"]):
            if any(re.match(r"\s*def test_", line) for line in minus):
                violations.append(f"Removes a test: {path}")
            if sum(bool(ASSERTION.search(l)) for l in minus) > sum(bool(ASSERTION.search(l)) for l in plus):
                violations.append(f"Removes assertions: {path}")
        lowered = {m.group(1) for m in map(FLAG_LOWERED.match, plus) if m}
        raised = {m.group(1) for m in map(FLAG_TRUE.match, minus) if m}
        for flag in sorted(lowered & raised):
            violations.append(f"Lowers feature flag {flag} in {path}")
    if not tests:
        violations.append("No regression test was added or changed.")
    if not product:
        violations.append("No product (backend) change was made.")
    return {"changed": changed, "tests": tests, "product": product, "violations": violations}


# -- test execution ------------------------------------------------------------

class TestExecutor:
    """Run the repository's own commands for a driver in a worktree."""

    simulated = False

    def __init__(self, profile, *, python=None, env_allow=("MSSQL_*",), timeout=None,
                 max_output=4 * 1024 * 1024, popen=subprocess.Popen):
        self.profile = profile
        self.python = python or sys.executable
        self.env_allow = tuple(env_allow)
        self.timeout = timeout or profile.get("test_timeout_seconds", 1800)
        self.max_output = max_output
        self._popen = popen

    def _environment(self, driver):
        env = worker_environment(self.env_allow)
        env.update(self.profile["drivers"][driver]["env"])
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _run(self, command, worktree, driver):
        with tempfile.TemporaryFile() as capture:
            process = self._popen(command, cwd=str(worktree), stdin=subprocess.DEVNULL,
                                  stdout=capture, stderr=subprocess.STDOUT,
                                  env=self._environment(driver))
            timed_out = False
            try:
                code = process.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                code = process.wait()
                timed_out = True
            capture.seek(0)
            data = capture.read(self.max_output)
        return code, data.decode("utf-8", "replace"), timed_out

    def _command(self, template, labels=()):
        command = []
        for part in template:
            if part == "{labels}":
                command.extend(labels)
            else:
                command.append(part.format(python=self.python))
        return command

    def health(self, worktree, driver):
        code, output, timed_out = self._run(
            self._command(self.profile["health_command"]), worktree, driver)
        return code == 0 and not timed_out, redact(output[-2000:])

    def tests(self, worktree, labels, driver):
        code, output, timed_out = self._run(
            self._command(self.profile["test_command"], labels), worktree, driver)
        return parse_test_output(output, code, timed_out)


class Validator:
    def __init__(self, workspace, executor, profile, environment):
        self.workspace = workspace
        self.executor = executor
        self.profile = profile
        self.environment = environment  # (ok, reason)

    def scope(self, base, candidate):
        return check_scope(
            self.workspace.changed_paths(base, candidate),
            self.workspace.deleted_paths(base, candidate),
            self.workspace.diff(base, candidate), self.profile)

    def validate(self, *, base, candidate, regression, targeted, expected_failure,
                 affected_driver, name):
        """Return a report; status is passed, failed, not-reproduced or blocked."""
        report = {"base_sha": base, "candidate_sha": candidate, "regression": regression,
                  "targeted": targeted, "runs": [], "reasons": [], "reproduced": False}
        ok, reason = self.environment
        if not ok:
            return {**report, "status": "blocked", "reasons": [reason]}
        scope = self.scope(base, candidate)
        report["scope"] = scope
        if scope["violations"]:
            return {**report, "status": "blocked", "reasons": scope["violations"]}
        drivers = required_drivers(affected_driver, scope["changed"], self.profile)
        report["drivers"] = drivers
        reproduced_all, green_all = True, True
        for driver in drivers:
            base_tree = self.workspace.create(f"{name}-base-{driver}", base)
            try:
                self.workspace.checkout_paths(base_tree, candidate, scope["tests"])
                healthy, health = self.executor.health(base_tree, driver)
                if not healthy:
                    report["runs"].append({"driver": driver, "phase": "health", "output": health})
                    return {**report, "status": "blocked",
                            "reasons": [f"{driver}: environment health check failed (not a reproduction)."]}
                before = self.executor.tests(base_tree, regression, driver)
            finally:
                self.workspace.remove(base_tree)
            report["runs"].append({"driver": driver, "phase": "base", **asdict(before)})
            if before.environment_failure:
                return {**report, "status": "blocked",
                        "reasons": [f"{driver}: environment failure on base (not a reproduction)."]}
            if not before.red or expected_failure not in before.tail:
                reproduced_all = False
                report["reasons"].append(
                    f"{driver}: regression test did not fail on base for the expected reason.")
                continue
            cand_tree = self.workspace.create(f"{name}-candidate-{driver}", candidate)
            try:
                after = self.executor.tests(cand_tree, regression, driver)
                extra = self.executor.tests(cand_tree, targeted, driver) if targeted else None
            finally:
                self.workspace.remove(cand_tree)
            report["runs"].append({"driver": driver, "phase": "candidate", **asdict(after)})
            if extra is not None:
                report["runs"].append({"driver": driver, "phase": "targeted", **asdict(extra)})
            if after.environment_failure or (extra is not None and extra.environment_failure):
                return {**report, "status": "blocked",
                        "reasons": [f"{driver}: environment failure on candidate."]}
            problems = []
            if not after.green:
                problems.append("regression test does not pass on candidate")
            if after.ran < before.ran or after.skipped > before.skipped or after.expected_failures:
                problems.append("regression run executed fewer tests or added skips")
            if extra is not None and not extra.green:
                problems.append("targeted tests failed or ran zero tests")
            if problems:
                green_all = False
                report["reasons"].append(f"{driver}: " + "; ".join(problems) + ".")
        report["reproduced"] = reproduced_all
        if not reproduced_all:
            return {**report, "status": "not-reproduced"}
        return {**report, "status": "passed" if green_all else "failed"}
