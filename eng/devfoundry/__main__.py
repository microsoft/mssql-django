# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""DevFoundry command line. Dry run (no GitHub writes) is the default."""

import argparse
import json
import sys
from pathlib import Path

from .agent_runner import AgencyRunner, AgentRunError, ManualRunner
from .contracts import ContractError, repository_name
from .controller import Controller, ControllerError
from .github_client import GitHubClient, GitHubError
from .policy import Authorization, AuthorizationError, WRITE_OPERATIONS, require_maintainer
from .state import StateError, Store
from .validation import (
    TestExecutor, Validator, environment_status, load_profile, support_matrix,
)
from .workspace import GitWorkspace, WorkspaceError

REPO_ROOT = Path(__file__).resolve().parents[2]
ERRORS = (AgentRunError, AuthorizationError, ContractError, ControllerError, GitHubError,
          StateError, WorkspaceError, OSError)
# Commands that run the triage/repair flow against a repository. `discover` and
# `status` only read public issues or local state; `simulate` is fully offline.
MAINTAINER_COMMANDS = frozenset({"triage", "repair", "reconcile"})


def verify_maintainer(args):
    """Ask GitHub (not local config) whether the authenticated caller maintains the repository."""
    access = GitHubClient(args.repository).viewer_access()
    return require_maintainer(access, load_profile()["maintainer_role"], args.repository)


def _positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _comment_ref(value):
    kind, _, number = value.partition(":")
    if kind not in ("issue_comment", "review_comment", "review") or not number.isdigit():
        raise argparse.ArgumentTypeError("use KIND:ID with KIND issue_comment, review_comment or review")
    return kind, int(number)


def load_config(path):
    path = Path(path)
    if not path.exists():
        return {}
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ControllerError("The local config must be a JSON object.")
    return config


def authorization_for(args, config):
    operations = set(args.authorize or ())
    if operations and not args.execute_remote:
        raise AuthorizationError("--authorize requires --execute-remote.")
    if args.execute_remote:
        if getattr(args, "dry_run", False):
            raise AuthorizationError("--dry-run cannot be combined with --execute-remote.")
        if not operations:
            raise AuthorizationError("--execute-remote requires at least one --authorize OPERATION.")
        if args.repository not in config.get("write_repositories", []):
            raise AuthorizationError(
                "Remote writes need the repository listed in the local config's write_repositories.")
        return Authorization(args.repository, operations, dry_run=False)
    return Authorization(args.repository)


def build_controller(args, config, authorization):
    """Wire the real components. Tests inject a different factory."""
    profile = load_profile()
    state_dir = Path(args.state).parent
    client = GitHubClient(args.repository, authorization=authorization)
    if args.runner == "agency":
        command = config.get("agency_command")
        if not command:
            raise ControllerError("--runner agency requires agency_command in the local config.")
        runner = AgencyRunner(command, state_dir / "artifacts", timeout=profile["test_timeout_seconds"],
                              env_allow=config.get("worker_env_allowlist", ()))
    else:
        runner = ManualRunner(state_dir / "handoffs")
    workspace = GitWorkspace(REPO_ROOT, config.get("worktree_root", state_dir / "worktrees"))
    executor = TestExecutor(profile, env_allow=("MSSQL_*", *config.get("worker_env_allowlist", ())))
    validator = Validator(workspace, executor, profile, environment_status(config))
    return Controller(
        repository=args.repository, client=client, runner=runner, store=Store(args.state),
        workspace=workspace, validator=validator, profile=profile, config=config,
        authorization=authorization, owner=args.owner, matrix=support_matrix(REPO_ROOT))


def parser():
    root = argparse.ArgumentParser(
        prog="python -m eng.devfoundry",
        description="DevFoundry bug triage and repair controller. Never approves or merges.")
    root.add_argument("--repository", default="microsoft/mssql-django", type=repository_name,
                      metavar="OWNER/REPO")
    root.add_argument("--state", default=".devfoundry/state.sqlite3", help="Local SQLite state file")
    root.add_argument("--config", default=".devfoundry/config.json", help="Local, uncommitted config")
    root.add_argument("--runner", choices=("manual", "agency"), default="manual")
    root.add_argument("--owner", default="local", help="Lease owner identity for this process")
    root.add_argument("--execute-remote", action="store_true",
                      help="Allow the operations named by --authorize (otherwise dry run)")
    root.add_argument("--authorize", action="append", choices=sorted(WRITE_OPERATIONS),
                      metavar="OP", help="Authorize one remote write: " + ", ".join(sorted(WRITE_OPERATIONS)))
    commands = root.add_subparsers(dest="command", required=True)

    discover = commands.add_parser("discover", help="Record open issues (not pull requests)")
    discover.add_argument("--limit", type=_positive_int, default=10)

    triage = commands.add_parser("triage", help="Classify issues through the triage agent")
    target = triage.add_mutually_exclusive_group()
    target.add_argument("--limit", type=_positive_int, default=10)
    target.add_argument("--issue", type=_positive_int)
    triage.add_argument("--result", type=Path, help="Use a saved triage result for --issue")
    triage.add_argument("--dry-run", action="store_true", help="No GitHub writes (default)")

    repair = commands.add_parser("repair", help="Plan or run an isolated repair")
    repair.add_argument("--issue", type=_positive_int, required=True)
    repair.add_argument("--dry-run", action="store_true", help="No GitHub writes (default)")
    repair.add_argument("--execute-local", action="store_true",
                        help="Create worktrees, run the agent and tests locally")

    reconcile = commands.add_parser("reconcile", help="Process CI and review state for a factory PR")
    reconcile.add_argument("--pr", type=_positive_int, required=True)
    reconcile.add_argument("--dry-run", action="store_true", help="No GitHub writes (default)")
    reconcile.add_argument("--execute-local", action="store_true",
                           help="Allow local amendment or revalidation runs")
    reconcile.add_argument("--acknowledge", type=_comment_ref, action="append", metavar="KIND:ID",
                           help="Record a maintainer decision that a blocking comment is settled")

    commands.add_parser("status", help="Show tracked work items")
    simulate = commands.add_parser("simulate", help="Run the offline fake-runner lifecycle")
    simulate.add_argument("--simulation-state", default=":memory:")
    return root


def main(argv=None, *, factory=build_controller, maintainer_check=verify_maintainer):
    args = parser().parse_args(argv)
    try:
        if args.command == "simulate":
            if args.execute_remote or args.authorize:
                raise AuthorizationError("The simulation never uses remote writes.")
            from .simulation import run_simulation
            output = run_simulation(args.simulation_state)
        else:
            config = load_config(args.config)
            authorization = authorization_for(args, config)
            if args.command in MAINTAINER_COMMANDS or not authorization.dry_run:
                login = maintainer_check(args)
                args.owner = f"{login}:{args.owner}"
            controller = factory(args, config, authorization)
            if args.command == "discover":
                output = controller.discover(args.limit)
            elif args.command == "triage":
                output = controller.triage(limit=args.limit, issue_number=args.issue,
                                           result_path=args.result)
            elif args.command == "repair":
                output = controller.repair(args.issue, execute_local=args.execute_local)
            elif args.command == "reconcile":
                for kind, number in args.acknowledge or ():
                    controller.acknowledge(args.pr, kind, number)
                output = controller.reconcile(args.pr, execute_local=args.execute_local)
            else:
                output = controller.status()
    except ERRORS as exc:
        print(f"DevFoundry: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(output, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
