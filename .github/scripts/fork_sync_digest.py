#!/usr/bin/env python3
"""Collect fork-sync + upstream-MIG data for the daily digest.

Single responsibility: **collect**. No rendering, no email assembly —
those live in render_digest.py and the workflow's email step.

Reads `.github/forks.yml`, then for each fork:
  1. POSTs /repos/{repo}/merge-upstream for every branch in `branches:`.
  2. (If `upstream_org` is set) queries upstream for `[MIG]` PRs that
     merged in the last 24h on `upstream_track`.

Writes three JSON files in CWD which render_digest.py consumes:
  - forks-parsed.json        the parsed forks.yml (also consumed by
                             distribute_forward_port.py)
  - sync-results.json        list of per-branch sync outcomes
  - mig-buckets.json         {"OCA/repo@track": [pr, ...]}

Auth: `GH_TOKEN` — fine-grained PAT, resource owner `ledoent` org,
Contents:write + Workflows:write + public_repo.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _github import make_headers, request, require_token

# Lazy-init so the module is importable without GH_TOKEN (render_digest
# imports MANAGED_COMMIT_PATTERNS from here, and runs in a step without
# the token env). Populated by main() before any gh() call.
HEADERS: dict = {}

# Ahead-commit subjects the sync pipeline itself produces. Used only to
# word the digest entry ("this is the distributor's doing, not a stray
# human push") — it never suppresses the mirror guard below.
#
# A "Merge branch 'OCA:<b>' into <b>" pattern deliberately does NOT
# appear here. It used to, and that is precisely how ~140 merge commits
# accumulated unseen across 14 series branches: one orphaned
# forward-port.yml commit made fast-forward impossible, merge-upstream
# minted a merge commit on every run, and the whitelist classified each
# one as expected. The mechanism laundered its own damage. Series
# branches are exact upstream mirrors; a merge commit on one is always
# a bug, so it must always be reportable.
MANAGED_COMMIT_PATTERNS = (
    re.compile(
        r"^chore\(ci\): (created|updated) forward-port\.yml "
        r"from ledoent/\.github distributor"
    ),
)


def _is_managed_commit(subject: str) -> bool:
    return any(p.match(subject) for p in MANAGED_COMMIT_PATTERNS)


def gh(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    return request(method, path, headers=HEADERS, body=body)


def load_forks(path: str | Path = ".github/forks.yml") -> list[dict]:
    """Parse forks.yml — block-style entries only.

    The format is restricted enough that we don't pull in PyYAML; one
    `- repo:` line per entry, followed by indented `key: value` lines
    until the next entry or a blank line. Lists are written as
    `[item, item]`. Comments stripped.
    """
    text = Path(path).read_text()
    out: list[dict] = []
    cur: dict | None = None

    for raw in text.splitlines():
        # Blank-line check uses the ORIGINAL line, before comment
        # stripping. Otherwise comment-only lines inside an entry
        # (e.g. an indented `# Default branch is …` between two keys)
        # look identical to a true blank separator and silently
        # truncate the entry. Comment lines are a no-op; only truly
        # empty/whitespace-only lines terminate an entry.
        if not raw.strip():
            if cur:
                out.append(cur)
                cur = None
            continue
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue  # comment-only line — keep accumulating into cur

        m_new = re.match(r"^  - repo:\s*(.+?)\s*$", line)
        if m_new:
            if cur:
                out.append(cur)
            cur = {"repo": m_new.group(1).strip('"')}
            continue

        m_kv = re.match(r"^    ([a-z_]+):\s*(.+?)\s*$", line)
        if m_kv and cur is not None:
            k, v = m_kv.group(1), m_kv.group(2)
            if v.startswith("[") and v.endswith("]"):
                cur[k] = [s.strip().strip('"') for s in v[1:-1].split(",") if s.strip()]
            elif v == "null":
                cur[k] = None
            elif v in ("true", "false"):
                cur[k] = v == "true"
            else:
                cur[k] = v.strip('"')

    if cur:
        out.append(cur)
    return out


_PARENT_CACHE: dict[str, tuple[str | None, str | None]] = {}


def _parent(repo: str) -> tuple[str | None, str | None]:
    """(parent full_name, parent default branch) of a fork, or (None, None).

    Cached per run: forks.yml lists each fork once, but the sync, the
    ledoent check and the rebaser can all ask.
    """
    if repo not in _PARENT_CACHE:
        status, body = gh("GET", f"/repos/{repo}")
        parent = body.get("parent") if status == 200 and isinstance(body, dict) else None
        _PARENT_CACHE[repo] = (
            (parent.get("full_name"), parent.get("default_branch"))
            if isinstance(parent, dict) else (None, None)
        )
    return _PARENT_CACHE[repo]


# The only file a sync-only divergence may carry: the forward-port workflow
# the distributor writes. Anything else in the net delta is real content.
_RESETTABLE_FILES = frozenset({".github/workflows/forward-port.yml"})


def _skip_reason(repo: str, branch: str) -> str:
    """Say which side is missing the branch, instead of guessing from the
    status code. merge-upstream answers 404 "Branch not found" both when
    the fork lacks the branch and when the upstream does."""
    status, _ = gh("GET", f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}")
    if status == 404:
        return "missing on fork"
    return "missing on upstream"


def sync_branch(
    repo: str,
    branch: str,
    upstream_org: str | None = None,
    mirror: bool | None = None,
    upstream_repo: str | None = None,
) -> dict:
    """Sync one fork branch with its upstream.

    `mirror` (default: True when `upstream_org` is set) says the branch is
    an exact upstream copy and must be guarded before merge-upstream.
    `upstream_repo` is the upstream "owner/name"; it defaults to
    `<upstream_org>/<fork name>` and, for a mirror fork without an
    upstream_org (e.g. ledoent/odoo → odoo/odoo), is resolved from the
    fork's GitHub parent.
    """
    result = {
        "repo": repo,
        "branch": branch,
        "status": None,
        "message": "",
        "merge_type": None,
        "skipped": False,
        "skip_reason": None,
        "ahead_by": None,
        "behind_by": None,
        "ahead_commits": [],
        "diverged": False,
        "managed_overlay": False,
        "orphan": False,
        "safe_to_reset": False,
        "reset_sha": None,
    }
    if mirror is None:
        mirror = bool(upstream_org)
    if mirror and not upstream_repo:
        upstream_repo = (
            f"{upstream_org}/{repo.split('/', 1)[1]}" if upstream_org else _parent(repo)[0]
        )

    # Mirror guard — runs BEFORE merge-upstream, and that order is the
    # whole point. merge-upstream cannot fast-forward a branch that is
    # ahead of upstream, so it silently mints a merge commit instead and
    # still returns 200. That merge commit leaves the branch ahead
    # forever, so the next run mints another. Checking afterwards only
    # documents the damage; checking first prevents it.
    #
    # A fork series branch is by definition an exact copy of upstream.
    # If it is ahead by even one commit it is no longer a mirror, and
    # the fix is a human deciding what to do with those commits — not a
    # merge. So: report, and leave the branch alone.
    #
    # Mirrors are every OCA fork (upstream_org set) plus any non-OCA fork
    # that opts in with `mirror: true` (ledoent/odoo, ledoent/sentry).
    # odoo-cloud-platform legitimately carries customizations on its
    # tracked branch, stays `mirror: false`, and keeps merging upstream.
    if mirror and upstream_repo:
        cmp = _compare_with_upstream(repo, upstream_repo, branch)
        result["ahead_by"] = cmp["ahead"]
        result["behind_by"] = cmp["behind"]
        result["ahead_commits"] = cmp["subjects"]
        if cmp["note"] == "orphan":
            # The compare API answers 404 "No common ancestor". merge-upstream
            # would only 409 on it, every night, with no hint why. Report the
            # real condition and leave the branch alone.
            result["orphan"] = True
            result["status"] = 200
            result["message"] = (
                f"no common history with {upstream_repo}:{branch} — this "
                f"branch cannot be synced. Drop it from `branches:` or "
                f"rebuild it on the upstream branch."
            )
            return result
        ahead = cmp["ahead"]
        if ahead and ahead > 0:
            unmanaged = [s for s in cmp["subjects"] if not _is_managed_commit(s)]
            result["diverged"] = bool(unmanaged)
            result["managed_overlay"] = not unmanaged
            # Every ahead commit is a sync merge or the distributor's chore,
            # and the net content delta is at most forward-port.yml: nothing
            # would be lost by resetting to the upstream tip. Report it as
            # such — with the command — but never reset automatically.
            result["safe_to_reset"] = bool(
                cmp["only_merges_or_managed"]
                and cmp["files"] is not None
                and set(cmp["files"]) <= _RESETTABLE_FILES
                and cmp["base_sha"]
            )
            result["reset_sha"] = cmp["base_sha"] if result["safe_to_reset"] else None
            result["status"] = 200
            result["message"] = (
                f"not a mirror: {ahead} commit(s) ahead of "
                f"{upstream_repo.split('/', 1)[0]}:{branch} — refusing to "
                f"merge (that would add a merge commit and entrench the "
                f"drift). Reset the branch to the upstream tip, or move the "
                f"commits to a feature branch."
            )
            return result

    status, body = gh("POST", f"/repos/{repo}/merge-upstream", {"branch": branch})
    msg = body.get("message", "")
    # "Branch n/a" responses: the branch exists on only one side. Two API
    # shapes for the same condition — 422 "does not exist" and 404 "Branch
    # not found" — and the 404 is returned whichever side lacks it, so
    # _skip_reason() asks which. Either way it is "skipped", not "failed".
    skipped = (status == 422 and "does not exist" in msg.lower()) or (
        status == 404 and "branch not found" in msg.lower()
    )
    result["status"] = status
    result["message"] = msg
    result["merge_type"] = body.get("merge_type")
    result["skipped"] = skipped
    if skipped:
        result["skip_reason"] = _skip_reason(repo, branch)
    return result


def _compare_with_upstream(fork_repo: str, upstream_repo: str, branch: str) -> dict:
    """Compare a fork branch with the same branch on `upstream_repo`.

    Returns a dict:
      ahead, behind   counts (None if the compare failed)
      subjects        first line of each commit the fork has and upstream
                      doesn't — classifies managed overlay vs. real work
      only_merges_or_managed
                      every ahead commit is a merge or a managed chore
      files           net changed paths (None if the compare failed)
      base_sha        upstream tip the compare used
      note            None | "orphan" (no common ancestor) | "error"

    A flaky compare must not mask a successful sync, so "error" lets the
    caller fall through to merge-upstream.
    """
    fork_owner = fork_repo.split("/", 1)[0]
    up_owner = upstream_repo.split("/", 1)[0]
    path = (
        f"/repos/{upstream_repo}/compare/"
        f"{up_owner}:{branch}...{fork_owner}:{branch}"
    )
    status, body = gh("GET", path)
    out = {
        "ahead": None, "behind": None, "subjects": [],
        "only_merges_or_managed": False, "files": None, "base_sha": None,
        "note": None,
    }
    if status != 200:
        msg = (body.get("message") or "") if isinstance(body, dict) else ""
        out["note"] = "orphan" if status == 404 and "no common ancestor" in msg.lower() else "error"
        return out
    commits = body.get("commits", [])
    out["subjects"] = [
        (c.get("commit", {}).get("message") or "").split("\n", 1)[0] for c in commits
    ]
    out["only_merges_or_managed"] = bool(commits) and all(
        len(c.get("parents") or []) > 1 or _is_managed_commit(s)
        for c, s in zip(commits, out["subjects"])
    )
    if "files" in body:
        out["files"] = [f.get("filename") for f in body.get("files") or []]
    out["base_sha"] = (body.get("base_commit") or {}).get("sha")
    out["ahead"] = body.get("ahead_by")
    out["behind"] = body.get("behind_by")
    return out


def check_ledoent_branch(repo: str, upstream_org: str | None, upstream_track: str | None) -> dict | None:
    """Test if the ledoent branch of the fork rebases/aggregates cleanly."""
    status, body = gh("GET", f"/repos/{repo}/branches/ledoent")
    if status != 200:
        return None  # No ledoent branch exists on this fork, skip

    print(f"  Testing ledoent branch for {repo}...", file=sys.stderr)
    # Target the fork's real upstream. The old fallbacks ("OCA", "18.0")
    # pointed a non-OCA fork at a repo that isn't its parent and at a
    # series nobody tracks any more.
    parent_repo, parent_default = (None, None)
    if not (upstream_org and upstream_track):
        parent_repo, parent_default = _parent(repo)
    base_branch = upstream_track or parent_default
    repo_name = repo.split("/", 1)[1]
    upstream_full = f"{upstream_org}/{repo_name}" if upstream_org else parent_repo
    if not upstream_full or not base_branch:
        return {
            "repo": repo, "branch": "ledoent", "check_type": "rebase_check",
            "status": 500, "check_status": "error",
            "message": "cannot resolve the fork's upstream repo/branch "
                       "(set upstream_org/upstream_track in forks.yml)",
            "skipped": False,
        }
    token = require_token()
    fork_url = f"https://x-access-token:{token}@github.com/{repo}.git"
    upstream_url = f"https://github.com/{upstream_full}.git"

    check_status = "error"
    error_msg = ""

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp_path = Path(tmpdir)
        repo_dir = tmp_path / "repo"

        try:
            # 1. Clone the fork's ledoent branch
            subprocess.run(
                ["git", "clone", "--branch", "ledoent", "--single-branch", fork_url, "repo"],
                cwd=tmpdir, check=True, capture_output=True
            )
            # 2. Add upstream remote
            subprocess.run(
                ["git", "remote", "add", "upstream", upstream_url],
                cwd=repo_dir, check=True, capture_output=True
            )
            # 3. Fetch target branch
            subprocess.run(
                ["git", "fetch", "upstream", base_branch],
                cwd=repo_dir, check=True, capture_output=True
            )
            # 4. Configure dummy identity for merging/rebasing
            subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=repo_dir, check=True)

            repos_yaml = repo_dir / "repos.yaml"
            if repos_yaml.exists():
                # Test gitaggregate
                res = subprocess.run(
                    ["gitaggregate", "-c", "repos.yaml"],
                    cwd=repo_dir, capture_output=True
                )
                if res.returncode != 0:
                    check_status = "conflict"
                    error_msg = f"gitaggregate failed:\n{res.stderr.decode()}"
                else:
                    check_status = "clean"
            else:
                # Test rebase
                res = subprocess.run(
                    ["git", "rebase", f"upstream/{base_branch}"],
                    cwd=repo_dir, capture_output=True
                )
                if res.returncode != 0:
                    subprocess.run(["git", "rebase", "--abort"], cwd=repo_dir, capture_output=True)
                    check_status = "conflict"
                    error_msg = f"git rebase upstream/{base_branch} failed with conflicts:\n{res.stderr.decode()}"
                else:
                    check_status = "clean"
        except subprocess.CalledProcessError as e:
            check_status = "error"
            error_msg = f"Git command failed: {e.stderr.decode()}"
        except FileNotFoundError:
            check_status = "error"
            error_msg = "gitaggregate executable not found on runner."
        except Exception as e:
            check_status = "error"
            error_msg = f"Unexpected check error: {str(e)}"

    return {
        "repo": repo,
        "branch": "ledoent",
        "check_type": "rebase_check",
        "status": 200 if check_status == "clean" else (409 if check_status == "conflict" else 500),
        "check_status": check_status,
        "message": error_msg or "Clean",
        "skipped": False,
    }


def _list_matching_branches(repo: str, globs: list[str]) -> list[str]:
    """Fork branch names matching any fnmatch glob in `globs` (paginated)."""
    out: list[str] = []
    page = 1
    while True:
        status, body = gh(
            "GET", f"/repos/{repo}/branches?per_page=100&page={page}"
        )
        if status != 200 or not isinstance(body, list) or not body:
            break
        names = [b["name"] for b in body]
        out.extend(
            n for n in names if any(fnmatch.fnmatch(n, g) for g in globs)
        )
        if len(names) < 100:
            break
        page += 1
    return sorted(set(out))


def _rebase_one(
    repo_dir: Path, repo: str, branch: str, base_branch: str, base_ref: str
) -> dict:
    """Rebase one fetched feature branch onto base_ref; force-push if clean."""

    def row(status: int, rebase_status: str, behind, message: str) -> dict:
        return {
            "repo": repo,
            "branch": branch,
            "check_type": "feature_rebase",
            "status": status,
            "rebase_status": rebase_status,
            "behind": behind,
            "message": message,
            "skipped": False,
        }

    def git(*args, **kw):
        return subprocess.run(
            ["git", *args], cwd=repo_dir, capture_output=True, **kw
        )

    # Explicit refspec: the clone is --single-branch, so a bare
    # `fetch origin <branch>` only updates FETCH_HEAD, not
    # refs/remotes/origin/<branch> — leaving the checkout below with no ref.
    fetched = git("fetch", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}")
    if fetched.returncode != 0:
        return row(500, "error", None, f"fetch failed: {fetched.stderr.decode()[:200]}")

    cnt = git("rev-list", "--count", f"origin/{branch}..{base_ref}")
    behind = int(cnt.stdout.decode().strip() or "0") if cnt.returncode == 0 else None
    own = git("rev-list", "--count", f"{base_ref}..origin/{branch}")
    ahead = int(own.stdout.decode().strip() or "0") if own.returncode == 0 else None
    if ahead == 0:
        # Every commit is already in the base: the work merged upstream and
        # the nightly rebase emptied the branch. Rebasing it again is noise.
        return row(200, "merged-upstream", behind, "no commits of its own — retire the branch")
    if behind == 0:
        return row(200, "already-current", 0, "up to date with base")
    # Patch-equivalent upstream (e.g. squash-merged, or re-done by someone
    # else with the same diff): `git cherry` marks such commits with "-".
    cherry = git("cherry", base_ref, f"origin/{branch}")
    marks = [ln[:1] for ln in cherry.stdout.decode().splitlines() if ln.strip()]
    if cherry.returncode == 0 and marks and all(m == "-" for m in marks):
        return row(200, "superseded", behind, "every commit is already upstream (git cherry) — retire the branch")

    # The exact remote tip we just fetched — used as an explicit lease below.
    remote_sha = git("rev-parse", f"origin/{branch}").stdout.decode().strip()

    # -f: discard the prior iteration's rebased worktree state cleanly.
    git("checkout", "--detach", "-f", f"origin/{branch}", check=True)
    git("clean", "-fdq")
    mergebase = git("merge-base", base_ref, f"origin/{branch}").stdout.decode().strip()
    # Content-preserving rebase: hooks off (nothing new to lint — the branch
    # content is unchanged, only re-parented) and a no-op editor so an empty/
    # message step can't block in the headless runner.
    env = {**os.environ, "GIT_EDITOR": "true"}
    reb = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "rebase", "--onto", base_ref, mergebase],
        cwd=repo_dir, capture_output=True, env=env,
    )
    if reb.returncode != 0:
        files = git("diff", "--name-only", "--diff-filter=U").stdout.decode().split()
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "rebase", "--abort"],
            cwd=repo_dir, capture_output=True, env=env,
        )
        # How stale the branch's base is — the date of the base commit it
        # was cut from. A conflict on a months-old base usually means the
        # work landed upstream in another form; a fresh one is real.
        based = git("log", "-1", "--format=%cs", mergebase).stdout.decode().strip()
        age = f" · base from {based}" if based else ""
        return row(409, "conflict", behind, "conflict in: " + ", ".join(files[:8]) + age)

    # PAT-authed push ⇒ re-triggers the fork's tests/pre-commit (a GITHUB_TOKEN
    # push would not). Explicit lease (<ref>:<oid>) rather than the bare form:
    # a tracking ref set by an explicit-refspec fetch makes bare
    # --force-with-lease report "stale info" and reject. Pinning the lease to
    # the sha we fetched keeps the race protection (rejects if someone pushed
    # in the seconds since) without the false stale.
    pushed = git(
        "push", f"--force-with-lease=refs/heads/{branch}:{remote_sha}",
        "origin", f"HEAD:refs/heads/{branch}",
    )
    if pushed.returncode != 0:
        return row(500, "error", behind, f"push failed: {pushed.stderr.decode()[:200]}")
    return row(200, "rebased", behind, f"rebased onto {base_branch} (+{behind})")


def _pr_state(repo: str, upstream_repo: str | None, branch: str) -> str:
    """'open' if any PR from this head is open on the fork or upstream,
    'closed' if PRs exist but all are closed/merged, 'none' if there are no
    PRs. (REST reports merged PRs as state "closed".)"""
    owner = repo.split("/", 1)[0]
    head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    seen = False
    for target in filter(None, (repo, upstream_repo)):
        status, body = gh("GET", f"/repos/{target}/pulls?state=all&head={head}&per_page=20")
        if status != 200 or not isinstance(body, list):
            return "open"  # can't tell — err on the side of rebasing
        for pr in body:
            seen = True
            if pr.get("state") == "open":
                return "open"
    return "closed" if seen else "none"


def rebase_feature_branches(
    repo: str,
    globs: list[str],
    base_branch: str,
    exclude: list[str] | None = None,
    upstream_repo: str | None = None,
) -> list[dict]:
    """Rebase fork feature branches matching `globs` onto the fork's freshly
    synced `base_branch`, force-pushing clean rebases and reporting conflicts.

    Skipped without cloning: branches matching `exclude` (forks.yml
    `rebase_exclude:` — parked on purpose), and branches whose every PR on
    the fork and upstream is closed or merged (nothing will ever consume
    the rebase). Branches with no PR at all are still rebased — some are
    aggregated by repos.yaml without one.

    Runs AFTER the merge-upstream sync in the same fork iteration, so
    `origin/<base_branch>` already reflects upstream. Whole-fork failures
    (clone, etc.) collapse to a single error row so the digest still renders.
    """
    matched = _list_matching_branches(repo, globs)
    if not matched:
        return []

    def skip_row(branch: str, status: str, message: str) -> dict:
        return {
            "repo": repo, "branch": branch, "check_type": "feature_rebase",
            "status": 200, "rebase_status": status, "behind": None,
            "message": message, "skipped": False,
        }

    results: list[dict] = []
    branches: list[str] = []
    for b in matched:
        if any(fnmatch.fnmatch(b, g) for g in exclude or []):
            results.append(skip_row(b, "excluded", "rebase_exclude in forks.yml"))
        elif _pr_state(repo, upstream_repo, b) == "closed":
            results.append(skip_row(b, "pr-closed", "every PR from this branch is closed or merged — retire the branch"))
        else:
            branches.append(b)
    if not branches:
        return results
    print(
        f"  Rebasing {len(branches)} feature branch(es) on {repo} onto {base_branch}...",
        file=sys.stderr,
    )
    token = require_token()
    fork_url = f"https://x-access-token:{token}@github.com/{repo}.git"
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            repo_dir = Path(tmpdir) / "repo"
            clone = subprocess.run(
                ["git", "clone", "--branch", base_branch, "--single-branch", fork_url, "repo"],
                cwd=tmpdir, capture_output=True,
            )
            if clone.returncode != 0:
                return results + [{
                    "repo": repo, "branch": "(clone)", "check_type": "feature_rebase",
                    "status": 500, "rebase_status": "error", "behind": None,
                    "message": f"clone failed: {clone.stderr.decode()[:300]}",
                    "skipped": False,
                }]
            subprocess.run(
                ["git", "config", "user.name", "github-actions[bot]"],
                cwd=repo_dir, check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.email",
                 "41898282+github-actions[bot]@users.noreply.github.com"],
                cwd=repo_dir, check=True, capture_output=True,
            )
            base_ref = f"origin/{base_branch}"
            for b in branches:
                results.append(_rebase_one(repo_dir, repo, b, base_branch, base_ref))
    except Exception as e:  # noqa: BLE001 — never let one fork crash the digest
        results.append({
            "repo": repo, "branch": "(rebase)", "check_type": "feature_rebase",
            "status": 500, "rebase_status": "error", "behind": None,
            "message": f"unexpected error: {e}", "skipped": False,
        })
    return results


def list_recent_mig_prs(
    org: str, repo_name: str, track: str, since: datetime
) -> list[dict]:
    q = (
        f"repo:{org}/{repo_name} is:pr is:merged base:{track} "
        f"merged:>={since.strftime('%Y-%m-%dT%H:%M:%SZ')} "
        f"in:title [MIG]"
    )
    status, body = gh("GET", f"/search/issues?q={urllib.parse.quote(q)}&per_page=20")
    if status != 200:
        return []
    return [
        {
            "title": item["title"],
            "url": item["html_url"],
            "number": item["number"],
            "merged_at": item.get("closed_at"),
            "user": item.get("user", {}).get("login"),
        }
        for item in body.get("items", [])
    ]


def main() -> int:
    global HEADERS
    HEADERS = make_headers(require_token(), user_agent="ledoent-fork-digest/2.0")
    forks = load_forks()
    print(f"Loaded {len(forks)} forks from .github/forks.yml", file=sys.stderr)
    Path("forks-parsed.json").write_text(json.dumps(forks, indent=2))

    sync_results: list[dict] = []
    rebase_results: list[dict] = []
    for f in forks:
        mirror = f.get("mirror")
        if mirror is None:
            mirror = bool(f.get("upstream_org"))
        repo_name = f["repo"].split("/", 1)[1]
        upstream_repo = (
            f"{f['upstream_org']}/{repo_name}" if f.get("upstream_org") else _parent(f["repo"])[0]
        )
        for branch in f.get("branches", []):
            res = sync_branch(
                f["repo"], branch, upstream_org=f.get("upstream_org"),
                mirror=mirror, upstream_repo=upstream_repo,
            )
            sync_results.append(res)
            tag = "SKIP" if res["skipped"] else (
                res.get("merge_type") or str(res["status"])
            )
            if res.get("diverged"):
                tag = f"{tag} DIVERGED+{res['ahead_by']}"
            if res.get("orphan"):
                tag = f"{tag} ORPHAN"
            print(f"  {res['repo']}@{branch:>10}  -> {tag}", file=sys.stderr)

        # Check ledoent branch if it exists on the fork
        ledoent_res = check_ledoent_branch(f["repo"], f.get("upstream_org"), f.get("upstream_track"))
        if ledoent_res:
            sync_results.append(ledoent_res)
            print(
                f"  {ledoent_res['repo']}@ledoent  -> CHECK {ledoent_res['check_status'].upper()}",
                file=sys.stderr,
            )

        # Rebase opted-in feature branches onto the freshly-synced base.
        globs = f.get("rebase_globs")
        if globs:
            base = f.get("upstream_track") or "19.0"
            for r in rebase_feature_branches(
                f["repo"], globs, base,
                exclude=f.get("rebase_exclude"), upstream_repo=upstream_repo,
            ):
                rebase_results.append(r)
                print(
                    f"  {r['repo']}@{r['branch']}  -> REBASE {r['rebase_status'].upper()}",
                    file=sys.stderr,
                )
    Path("sync-results.json").write_text(json.dumps(sync_results, indent=2))
    Path("rebase-results.json").write_text(json.dumps(rebase_results, indent=2))

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    mig_buckets: dict[str, list[dict]] = {}
    seen_upstream: set[tuple[str, str]] = set()
    for f in forks:
        if not f.get("upstream_org") or not f.get("upstream_track"):
            continue
        repo_name = f["repo"].split("/", 1)[1]
        key = (f["upstream_org"], repo_name)
        if key in seen_upstream:
            continue
        seen_upstream.add(key)
        prs = list_recent_mig_prs(
            f["upstream_org"], repo_name, f["upstream_track"], since
        )
        if prs:
            mig_buckets[f"{f['upstream_org']}/{repo_name}@{f['upstream_track']}"] = prs
    Path("mig-buckets.json").write_text(json.dumps(mig_buckets, indent=2))

    print(
        f"Wrote sync-results.json ({len(sync_results)} entries) + "
        f"mig-buckets.json ({sum(len(v) for v in mig_buckets.values())} PRs)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
