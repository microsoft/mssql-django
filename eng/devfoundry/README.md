# DevFoundry: automated bug triage and repair for mssql-django

DevFoundry takes an open GitHub issue through triage, reproduction, repair,
validation, a draft pull request, and review follow-up. It stops at
`READY_FOR_HUMAN`. **It never approves or merges.** No code path calls a
merge, auto-merge, or approve API, and tests check this.

## Who can run the flow

Only maintainers of the target repository can run the flow. This is enforced in
two layers:

1. **Maintainer check in the CLI.** Before `triage`, `repair`, `reconcile`, or
   any `--execute-remote` command does anything, the CLI asks GitHub which user
   the `gh` credentials belong to. It then checks that user's role on
   `--repository` and continues only if the role is **Maintain** or
   **Admin**. The required role is `maintainer_role` in
   [driver_profile.json](driver_profile.json). The answer comes from GitHub's
   API, not from local config, and the check fails closed: a missing identity
   or role stops the run before any state, worktree, agent, or test is created.
   The verified login is recorded as the lease owner in the audit history.
   `discover` and `status` don't need the role, because they only read public
   issues or local state. `simulate` is fully offline.
2. **GitHub's own permissions.** Every write uses the caller's own `gh`
   credentials. Pushing a `devfoundry/issue-N` branch, applying labels, and
   marking a PR ready all require repository permissions that GitHub enforces
   on its side. Someone who removes the CLI check from a public copy still
   cannot do anything to microsoft/mssql-django that their own account
   couldn't already do. Merging remains impossible in DevFoundry, and branch
   protection still requires human review.

The public [offline workflow](../../.github/workflows/devfoundry.yml) runs only
tests and the simulation, with no credentials. No live job runs in this public
repository.

Before any unattended or scheduled run, host it on infrastructure that only
the maintainer team controls. One example is a private operations repository
with a protected environment that requires approval from a second maintainer.
Give it a least-privilege GitHub App installed only on this repository, and
keep its credentials away from the worker that runs Agency and candidate tests.
Issue, comment, and PR events must not start privileged jobs.

## Release package

DevFoundry is repository tooling, not part of the PyPI release:
- The wheel packages only `mssql` and its subpackages
  (`find_packages(include=['mssql', 'mssql.*'])` in [setup.py](../../setup.py)).
- [MANIFEST.in](../../MANIFEST.in) removes `eng/`, `.github/`, and
  `.devfoundry/` from the source distribution.
- The [release build](../../OneBranchPipelines/build-release-package-pipeline.yml)
  fails if either archive contains them.

GitHub's automatic "Source code" archives are snapshots of the public
repository, not the PyPI distributions, so they still contain these files.

## Trust model

- **Controller.** The deterministic Python controller owns everything with
  side effects. That covers GitHub reads, policy, state, git worktrees, test
  execution, pushes, PRs, labels, and comments.
- **Agents.** Agents only edit files in an isolated worktree, and only for
  repair. They have no GitHub credentials. Issue, comment, and review text
  reaches them only as data under an `untrusted_*` key. Every packet carries a
  SHA-256 fingerprint, and a result bound to a stale or different packet is
  rejected.
- **Dry run by default.** Every remote write must be authorized per operation:
  `--execute-remote --authorize OP`, where OP is one of `comment`, `create-pr`,
  `label`, `push`, or `ready`. The repository must also be listed in the local
  config's `write_repositories`. Combining `--dry-run` with `--execute-remote`
  is an error.
- **Repository policy decides eligibility, not the agent.** An issue is
  eligible only if the agent classified it as a bug and the issue number is in
  `pilot_allowlist`. Security, authentication, and connectivity areas, and
  conflicting labels, go to human triage. The controller never creates labels;
  if a label is missing it reports `missing-label`.
- **Tests run only against an approved disposable database.** They need
  `test_environment.disposable: true` and an `MSSQL_HOST` listed in
  `approved_hosts`. Worker processes get an allowlisted environment.
- **Durable state.** State lives in SQLite at `.devfoundry/state.sqlite3`. It
  holds per-issue leases, validated transitions, an audit history, and
  idempotent operation keys, so a restart resumes without repeating a write.

## Lifecycle

```text
DISCOVERED -> TRIAGED -> ELIGIBLE -> REPRODUCING -> REPRODUCED -> IMPLEMENTING
  -> VALIDATING -> PR_DRAFT -> WAITING_REVIEW <-> REVIEW_FEEDBACK -> READY_FOR_HUMAN
(any active state) -> BLOCKED | FAILED
```

1. **Repair.** In an isolated worktree from `origin/dev`, the repair agent
   adds a regression test under `testapp/tests/` and a backend fix. The
   controller then validates the result independently:
   - The new test, run against the unchanged base code, must fail with a real
     assertion; a collection or environment error does not count.
   - The same test must pass on the candidate, along with the affected
     `testapp` modules, for each required driver.
   - The diff must pass scope policy. Forbidden or out-of-scope paths fail it,
     as do deleted or removed tests, fewer assertions, added skips or expected
     failures, and lowered `supports_*` flags.
   - The repair must stay within the attempt budget (`max_repair_attempts`).

   An advisory validation agent then reviews the evidence for the initial
   repair; review amendments skip this step.
2. **Publish.** The controller pushes `devfoundry/issue-N` and opens a *draft*
   PR against `dev` with a `FIX:` title and an issue reference.
3. **Reconcile.** This step reads the required checks and review threads for
   the current head:
   - Actionable feedback from maintainers on the current head is sent to the
     repair agent. The controller amends the branch, revalidates it, pushes,
     and replies.
   - Feedback from the bot, the PR author, or outdated threads is ignored.
4. **Ready for human.** All required checks must be green on the current head,
   with no unresolved actionable threads. The controller then adds
   `devfoundry: ready-for-human-review` and marks the PR ready for review. A
   human reviews and merges.

## Extension boundary

The generic engine needs no edits to be reused:
- `controller.py`, `state.py`, `policy.py`, `contracts.py`;
- `github_client.py`, `agent_runner.py`, `workspace.py`, `validation.py`.

What is specific to mssql-django lives in:
- [driver_profile.json](driver_profile.json): base branch, labels, protected
  and human-triage areas, test commands, limits, and required checks.
- The support matrix, read from [tox.ini](../../tox.ini) at run time.
- The agents in [.github/agents](../../.github/agents) and the skills in
  [.github/skills](../../.github/skills):
  - `devfoundry-issue-triage`
  - `devfoundry-django-reproduction`
  - `devfoundry-regression-testing`
  - `devfoundry-pr-review`

## Commands

Run every command from the repository root with Python 3.10 or later.

```text
python -m unittest discover -s eng/devfoundry/tests -v   # offline tests
python -m eng.devfoundry simulate                        # fake-runner end-to-end lifecycle
python -m eng.devfoundry discover --limit 10             # read-only
python -m eng.devfoundry triage --issue N [--result FILE] [--dry-run]
python -m eng.devfoundry repair --issue N [--dry-run] [--execute-local]
python -m eng.devfoundry reconcile --pr P [--dry-run] [--execute-local] [--acknowledge KIND:ID]
python -m eng.devfoundry status
```

Global options:
- `--repository OWNER/REPO` (default `microsoft/mssql-django`)
- `--state`, `--config` (default `.devfoundry/config.json`)
- `--runner manual|agency`
- `--owner`
- `--execute-remote --authorize OP ...`

`simulate` drives a synthetic issue to `READY_FOR_HUMAN` against an in-memory
GitHub, git workspace, and test executor. It prints the transcript and the
complete mutation log, and it refuses remote flags. It needs no network,
Agency, Django, or SQL Server. The manual
[workflow](../../.github/workflows/devfoundry.yml) runs the tests and the
simulation without credentials.

## Local configuration

Create `.devfoundry/config.json`. It is gitignored, so never commit it:

```json
{
  "pilot_allowlist": [123],
  "bot_login": "your-approved-bot-or-user",
  "write_repositories": ["your-fork/mssql-django"],
  "test_environment": {"disposable": true, "approved_hosts": ["localhost"]},
  "worker_env_allowlist": ["PATH", "SYSTEMROOT", "TEMP", "TMP"],
  "agency_command": ["agency", "...verified flags...", "{agent}", "{input_file}", "{result_file}", "{workdir}"],
  "max_repair_attempts": 3,
  "required_checks": ["..."]
}
```

Optional keys:
- `worktree_root`
- `base_ref` (default `origin/dev`)
- `max_total_attempts`

## Manual pilot

The default `manual` runner writes each agent input to
`.devfoundry/handoffs/<agent>-<key>-input.json` and returns `handoff-pending`.
Then:
1. Review and redact the input.
2. Submit it to the named agent in an approved Agency/Copilot session.
3. Save the JSON result as the matching `-result.json` file.
4. Rerun the same command.

Never send vulnerability details. Use [SECURITY.md](../../SECURITY.md) instead.

```powershell
python -m eng.devfoundry discover --limit 10
python -m eng.devfoundry triage --issue 123 --dry-run
python -m eng.devfoundry repair --issue 123 --execute-local   # needs allowlist + disposable DB
python -m eng.devfoundry --execute-remote --authorize push --authorize create-pr `
    --repository your-fork/mssql-django repair --issue 123 --execute-local
python -m eng.devfoundry reconcile --pr 456 --dry-run
```

## Agency runner

`--runner agency` runs the `agency_command` argument list from the local
config. The placeholders are filled in, and the command runs without a shell,
with a timeout, an output cap, and an allowlisted environment. The command
must write the JSON result to `{result_file}` or print only that JSON. This
repository does not commit any Agency flags; verify them on the approved host
with `agency --help`.

## Not yet validated live

Everything is verified offline (unit tests and `simulate`). Nothing has been
run against:
- an installed Agency CLI;
- a SQL Server test database;
- a real repository write.

The ready label `devfoundry: ready-for-human-review` and the classification
labels `feature` and `needs-information` do not exist in the repository yet;
maintainers must create them.

Prerequisites before any scheduled or webhook trigger:
- an approved unattended bot identity with least-privilege tokens;
- isolated ephemeral workers with a disposable SQL Server;
- verified Agency tool restrictions;
- branch protection that requires the CI checks listed in `required_checks`;
- a pilot of at least 10 manually reviewed triage proposals and one supervised
  end-to-end repair.
