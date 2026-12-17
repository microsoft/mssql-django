# Copyright (c) Microsoft Corporation.
# Licensed under the BSD license.

"""Git operations for disposable, isolated worktrees (argument arrays only)."""

import re
import subprocess
from pathlib import Path

BRANCH_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")
NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,100}")


class WorkspaceError(RuntimeError):
    pass


def _execute(command, *, cwd=None, timeout=300):
    return subprocess.run(command, cwd=cwd, capture_output=True, timeout=timeout, check=False,
                          stdin=subprocess.DEVNULL)


class GitWorkspace:
    simulated = False

    def __init__(self, repo_root, worktree_root, *, remote="origin", execute=_execute):
        self.repo_root = Path(repo_root).resolve()
        self.worktree_root = Path(worktree_root).resolve()
        self.remote = remote
        self._execute = execute

    def _git(self, *args, cwd=None):
        try:
            result = self._execute(["git", *args], cwd=str(cwd or self.repo_root))
        except subprocess.TimeoutExpired:
            raise WorkspaceError(f"git {args[0]} timed out.") from None
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", "replace").strip().splitlines()
            raise WorkspaceError(f"git {args[0]} failed: {message[-1] if message else 'error'}")
        return result.stdout.decode("utf-8", "replace").strip()

    def resolve(self, ref):
        if ref.startswith("-"):
            raise WorkspaceError("Invalid ref.")
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}")

    def fetch(self, branch):
        if not BRANCH_PATTERN.fullmatch(branch):
            raise WorkspaceError("Invalid branch name.")
        self._git("fetch", "--no-tags", self.remote, f"refs/heads/{branch}")

    def create(self, name, sha):
        if not NAME_PATTERN.fullmatch(name):
            raise WorkspaceError("Invalid worktree name.")
        path = self.worktree_root / name
        if path.exists():
            raise WorkspaceError(f"Worktree {path} already exists.")
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(path), sha)
        return path

    def existing(self, name):
        if not NAME_PATTERN.fullmatch(name):
            raise WorkspaceError("Invalid worktree name.")
        path = self.worktree_root / name
        return path if path.exists() else None

    def remove(self, path):
        path = Path(path).resolve()
        if self.worktree_root not in path.parents:
            raise WorkspaceError("Refusing to remove a path outside the worktree root.")
        self._git("worktree", "remove", "--force", str(path))

    def checkout_paths(self, path, sha, paths):
        if paths:
            self._git("checkout", sha, "--", *paths, cwd=path)

    def commit_all(self, path, message):
        self._git("add", "-A", cwd=path)
        if not self._git("status", "--porcelain", cwd=path):
            raise WorkspaceError("The agent produced no changes.")
        self._git("-c", "user.name=DevFoundry", "-c", "user.email=devfoundry@users.noreply.github.com",
                  "commit", "-q", "-m", message, cwd=path)
        return self._git("rev-parse", "HEAD", cwd=path)

    def keep(self, sha, name):
        if not NAME_PATTERN.fullmatch(name):
            raise WorkspaceError("Invalid ref name.")
        self._git("update-ref", f"refs/devfoundry/{name}", sha)

    def changed_paths(self, base, head):
        out = self._git("diff", "--name-only", "--no-renames", base, head)
        return [line for line in out.splitlines() if line]

    def deleted_paths(self, base, head):
        out = self._git("diff", "--name-only", "--no-renames", "--diff-filter=D", base, head)
        return [line for line in out.splitlines() if line]

    def diff(self, base, head):
        return self._git("diff", "--no-renames", "--no-color", base, head)

    def is_ancestor(self, ancestor, descendant):
        result = self._execute(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                               cwd=str(self.repo_root))
        return result.returncode == 0

    def push(self, sha, branch, authorization, repository):
        """Push without force; refuse to rewrite an existing remote branch."""
        authorization.require("push", repository)
        if not BRANCH_PATTERN.fullmatch(branch) or branch in ("dev", "main", "master"):
            raise WorkspaceError("Refusing to push to this branch.")
        remote = self._git("ls-remote", "--heads", self.remote, f"refs/heads/{branch}")
        current = remote.split()[0] if remote else None
        if current == sha:
            return
        if current and not self.is_ancestor(current, sha):
            raise WorkspaceError("Remote branch has diverged; refusing to force push.")
        self._git("push", self.remote, f"{sha}:refs/heads/{branch}")
