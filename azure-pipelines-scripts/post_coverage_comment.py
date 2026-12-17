"""Post a sticky code coverage comment on a GitHub pull request from Azure Pipelines.

Run by the Coverage_Comment job in azure-pipelines.yml. The job runs the copy of
this script from the target branch (HEAD^1), never the pull request's copy, with
`python -I` from a temp directory. It renders the comment first without secrets
(Cobertura report plus diff-cover over git history), then posts it in a separate
step with --post-body. It uses only the standard library, plus the pinned
diff-cover CLI and openssl.

GitHub access goes through a GitHub App: the script signs an app JWT with the
private key, then requests an installation token limited to one repository and
to pull_requests: write. The token is never printed and is revoked at the end.
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

MARKER = "<!-- ado-coverage-report -->"
MARKER_BUILD_RE = re.compile(r"<!-- ado-coverage-build: (\d+)")
API = "https://api.github.com"
HTTP_TIMEOUT = 20
# GitHub rejects comment bodies over 65536 characters.
MAX_BODY = 60000
# coverage.py records absolute paths from the agent's sources directory.
AGENT_PREFIX_RE = re.compile(r"^(?:.*?/_work/\d+/s/|/home/vsts/work/\d+/s/|[A-Za-z]:[\\/].*?[\\/]s[\\/])")


def safe(text):
    """Neutralize Azure agent logging commands in text derived from PR-controlled data.

    The agent treats any stdout line containing ##vso[ as a command (for example
    task.prependpath), and coverage.xml and diff-cover output come from the PR's test run.
    """
    return str(text).replace("##", "# #")


def warn(message):
    # A newline would let the rest of the message start a new, unescaped line.
    message = " ".join(safe(message).splitlines())
    print(f"##vso[task.logissue type=warning]{message}")


def normalize_coverage(src, dst):
    """Rewrite agent-absolute filenames to repo-relative ones and return the root."""
    tree = ET.parse(src)
    root = tree.getroot()
    for cls in root.iter("class"):
        filename = cls.get("filename", "")
        cls.set("filename", AGENT_PREFIX_RE.sub("", filename).replace("\\", "/"))
    sources = root.find("sources")
    if sources is not None:
        for source in sources.findall("source"):
            source.text = "."
    tree.write(dst, xml_declaration=True, encoding="utf-8")
    return root


def overall_stats(root):
    covered = root.get("lines-covered", "0")
    total = root.get("lines-valid", "0")
    pct = f"{float(root.get('line-rate', '0')) * 100:.2f}%"
    return pct, covered, total


def lowest_coverage_files(root, count=10):
    files = []
    for cls in root.iter("class"):
        lines = cls.find("lines")
        line_count = len(lines.findall("line")) if lines is not None else 0
        files.append((cls.get("filename", "unknown"), float(cls.get("line-rate", "0")) * 100, line_count))
    files.sort(key=lambda f: f[1])
    return "\n".join(f"- {name}: {pct:.1f}%  ({lines} lines)" for name, pct, lines in files[:count])


def patch_coverage(coverage_xml, compare_branch, workdir):
    """Run diff-cover and return (percent, markdown summary)."""
    exe = shutil.which("diff-cover")
    if not exe:
        warn("diff-cover is not installed; patch coverage is unavailable.")
        return "N/A", "Patch coverage report could not be generated."
    json_path = os.path.join(workdir, "patch-coverage.json")
    md_path = os.path.join(workdir, "patch-coverage.md")
    result = subprocess.run(
        [exe, coverage_xml, f"--compare-branch={compare_branch}",
         "--json-report", json_path, "--markdown-report", md_path],
        capture_output=True, text=True, timeout=300,
    )
    print(safe(result.stdout))
    if result.returncode != 0 or not os.path.isfile(json_path):
        warn(f"diff-cover failed (exit {result.returncode}): {result.stderr.strip()[:500]}")
        return "N/A", "Patch coverage report could not be generated."
    with open(json_path, encoding="utf-8") as f:
        pct = json.load(f).get("total_percent_covered")
    with open(md_path, encoding="utf-8") as f:
        summary = f.read().strip()
    return ("N/A" if pct is None else f"{pct}%"), summary


def render_comment(marker, project, patch_pct, overall_pct, covered, total, patch_summary, low_files, build_url):
    def build(summary):
        return f"""{marker}
# 📊 Code Coverage Report

<table>
<tr>
<td align="center" width="200">

### 🔥 Diff Coverage
### **{patch_pct}**
<br>
</td>
<td align="center" width="200">

### 🎯 Overall Coverage
### **{overall_pct}**
<br>
</td>
<td>

**📈 Total Lines Covered:** `{covered}` out of `{total}`
**📁 Project:** `{project}`

</td>
</tr>
</table>

---

{summary}

---
### 📋 Files Needing Attention

<details>
<summary>📉 <strong>Files with overall lowest coverage</strong> (click to expand)</summary>
<br>

```diff
{low_files}
```

</details>

---
### 🔗 Quick Links

<table>
<tr>
<td align="left" width="200">
<b>⚙️ Build Summary</b>
</td>
<td align="left">
<b>📋 Coverage Details</b>
</td>
</tr>
<tr>
<td align="left" width="200">

[View Azure DevOps Build]({build_url})

</td>
<td align="left">

[Browse Full Coverage Report]({build_url}&view=codecoverage-tab)

</td>
</tr>
</table>
"""

    body = build(patch_summary)
    if len(body) > MAX_BODY:
        room = max(0, len(patch_summary) - (len(body) - MAX_BODY) - 200)
        body = build(patch_summary[:room] + "\n\n_Patch coverage summary truncated; see the Azure DevOps build._")
    return body


def is_unset(value):
    # An undefined pipeline variable reaches the script as the literal "$(NAME)".
    return not value or not value.strip() or value.strip().startswith("$(")


def normalize_pem(raw):
    """Accept the key as PEM (newlines kept, flattened to spaces, or escaped as \\n) or base64 of the PEM."""
    raw = raw.strip()
    if "-----BEGIN" not in raw:
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", raw), validate=True).decode("ascii")
        except ValueError:
            raise ValueError("GITHUB_APP_PRIVATE_KEY is not a PEM private key or base64 of one.") from None
    match = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", raw, re.S)
    if not match:
        raise ValueError("GITHUB_APP_PRIVATE_KEY is not a PEM private key.")
    body = re.sub(r"\\n|\s+", "", match.group(2))
    lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {match.group(1)}-----\n{lines}\n-----END {match.group(1)}-----\n"


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_app_jwt(app_id, pem):
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": now - 60, "exp": now + 540, "iss": int(app_id) if app_id.isdigit() else app_id}
    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, payload)
    )
    with tempfile.TemporaryDirectory() as tmp:
        key_path = os.path.join(tmp, "app-key.pem")
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(pem)
        result = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=signing_input.encode(), capture_output=True, timeout=30,
        )
    if result.returncode != 0:
        raise RuntimeError("openssl could not sign the GitHub App JWT; check GITHUB_APP_PRIVATE_KEY.")
    return f"{signing_input}.{b64url(result.stdout)}"


def github(method, path, credential, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(API + path, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Authorization", f"Bearer {credential}")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("User-Agent", "mssql-django-ado-coverage")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("message", "")
        except Exception:
            detail = ""
        raise RuntimeError(f"GitHub {method} {path.split('?')[0]} failed: HTTP {e.code} {detail}") from None
    return json.loads(raw) if raw else None


def find_sticky_comments(owner, repo, pr, token, bot_login):
    """Return this app's coverage comments on the PR, oldest first."""
    matches = []
    page = 1
    while True:
        comments = github("GET", f"/repos/{owner}/{repo}/issues/{pr}/comments?per_page=100&page={page}", token)
        matches.extend(
            c for c in comments
            if MARKER in (c.get("body") or "") and (c.get("user") or {}).get("login") == bot_login
        )
        if len(comments) < 100:
            return sorted(matches, key=lambda c: c["id"])
        page += 1


def comment_build_id(comment):
    match = MARKER_BUILD_RE.search(comment.get("body") or "")
    return int(match.group(1)) if match else 0


def post_sticky_comment(repo_slug, pr, body, build_id, app_id, pem):
    owner, repo = repo_slug.split("/", 1)
    app_jwt = make_app_jwt(app_id, pem)
    bot_login = f"{github('GET', '/app', app_jwt)['slug']}[bot]"
    installation = github("GET", f"/repos/{owner}/{repo}/installation", app_jwt)
    token = github(
        "POST", f"/app/installations/{installation['id']}/access_tokens", app_jwt,
        {"repositories": [repo], "permissions": {"pull_requests": "write"}},
    )["token"]
    try:
        comments = find_sticky_comments(owner, repo, pr, token, bot_login)
        if comments:
            newest_build = max(comment_build_id(c) for c in comments)
            if newest_build > build_id:
                print(f"A coverage comment already shows newer build {newest_build}; "
                      f"not overwriting it with build {build_id}.")
                return
            keep, extras = comments[0], comments[1:]
            github("PATCH", f"/repos/{owner}/{repo}/issues/comments/{keep['id']}", token, {"body": body})
            print(f"Updated coverage comment {keep['id']} on {repo_slug}#{pr}.")
            for extra in extras:
                github("DELETE", f"/repos/{owner}/{repo}/issues/comments/{extra['id']}", token)
                print(f"Deleted duplicate coverage comment {extra['id']}.")
        else:
            created = github("POST", f"/repos/{owner}/{repo}/issues/{pr}/comments", token, {"body": body})
            print(f"Posted coverage comment {created['id']} on {repo_slug}#{pr}.")
    finally:
        try:
            github("DELETE", "/installation/token", token)
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--coverage", help="Cobertura coverage.xml from the test leg (render mode)")
    parser.add_argument("--repo", required=True, help="owner/name of the GitHub repository")
    parser.add_argument("--pr", required=True, help="pull request number")
    parser.add_argument("--build-url", help="Azure DevOps build results URL (render mode)")
    parser.add_argument("--build-id", required=True, type=int, help="Azure DevOps build ID")
    parser.add_argument("--head-sha", help="PR head commit SHA (render mode)")
    parser.add_argument("--project", default="mssql-django")
    parser.add_argument("--compare-branch", default="HEAD^1",
                        help="On a PR build HEAD is the merge commit, so HEAD^1 is the target branch tip.")
    parser.add_argument("--output", help="also write the rendered comment to this file")
    parser.add_argument("--dry-run", action="store_true", help="render the comment without calling GitHub")
    parser.add_argument("--post-body",
                        help="post this already rendered comment instead of rendering one; "
                             "the pipeline renders without secrets, then posts in a separate step")
    args = parser.parse_args()

    if args.post_body:
        if not os.path.isfile(args.post_body):
            warn(f"{args.post_body} not found (rendering failed?); skipping the coverage comment.")
            return 0
        with open(args.post_body, encoding="utf-8") as f:
            body = f.read()
    else:
        if not (args.coverage and args.build_url and args.head_sha):
            parser.error("--coverage, --build-url and --head-sha are required unless --post-body is given")
        if not os.path.isfile(args.coverage):
            warn(f"{args.coverage} not found (did the coverage leg fail?); skipping the coverage comment.")
            return 0

        with tempfile.TemporaryDirectory() as workdir:
            coverage_xml = os.path.join(workdir, "coverage.xml")
            root = normalize_coverage(args.coverage, coverage_xml)
            overall_pct, covered, total = overall_stats(root)
            patch_pct, patch_summary = patch_coverage(coverage_xml, args.compare_branch, workdir)

        marker = f"{MARKER}\n<!-- ado-coverage-build: {args.build_id} sha: {args.head_sha} -->"
        body = render_comment(marker, args.project, patch_pct, overall_pct, covered, total,
                              patch_summary, lowest_coverage_files(root), args.build_url)
        print(safe(f"Diff coverage: {patch_pct}; overall coverage: {overall_pct} ({covered}/{total} lines)"))
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(body)

        if args.dry_run:
            return 0

    app_id = os.environ.get("GITHUB_APP_ID", "")
    raw_key = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")
    if is_unset(app_id) or is_unset(raw_key):
        warn("GITHUB_APP_ID or GITHUB_APP_PRIVATE_KEY is not set for this build; skipping the coverage comment.")
        return 0

    # The comment is informational: a GitHub error, timeout or bad key must not fail PR validation.
    try:
        post_sticky_comment(args.repo, args.pr, body, args.build_id, app_id.strip(), normalize_pem(raw_key))
    except Exception as e:
        warn(f"Could not post the coverage comment: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
