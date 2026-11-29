"""Cover the feature-branch rebaser's branch-selection + short-circuit.

The actual git rebase/push runs only on a GitHub runner against a live
fork, so it isn't unit-tested here. What IS pinned: the glob matching
(a wrong glob silently rebases nothing or the wrong branches) and the
no-match short-circuit (must NOT clone when nothing matches, or every
fork without feature branches pays a pointless clone every night).
"""

import re

import fork_sync_digest as fsd


def _paged_gh(pages):
    """Fake gh() that serves {page_number: [branch-dict, ...]} by ?page=N."""
    def fake_gh(method, path):
        # [?&]-anchored so it doesn't match the `per_page=100` earlier in the qs
        p = int(re.search(r"[?&]page=(\d+)", path).group(1))
        return (200, pages.get(p, []))
    return fake_gh


def test_list_matching_branches_globs(monkeypatch):
    monkeypatch.setattr(fsd, "gh", _paged_gh({
        1: [
            {"name": "18.0"}, {"name": "19.0"}, {"name": "ledoent"},
            {"name": "19.0-mig-ddmrp_adjustment"}, {"name": "19.0-fix-foo"},
        ],
    }))
    out = fsd._list_matching_branches("ledoent/ddmrp", ["19.0-mig-*", "19.0-fix-*"])
    # sorted, deduped, only the matching feature branches
    assert out == ["19.0-fix-foo", "19.0-mig-ddmrp_adjustment"]


def test_list_matching_branches_pagination(monkeypatch):
    page1 = [{"name": f"19.0-mig-m{i:03d}"} for i in range(100)]  # full page
    page2 = [{"name": "19.0-mig-zzz"}, {"name": "other"}]         # partial → stop
    monkeypatch.setattr(fsd, "gh", _paged_gh({1: page1, 2: page2}))
    out = fsd._list_matching_branches("r", ["19.0-mig-*"])
    assert "19.0-mig-zzz" in out          # second page consumed
    assert "other" not in out             # non-match dropped
    assert len(out) == 101


def test_rebase_feature_branches_no_matches_does_not_clone(monkeypatch):
    monkeypatch.setattr(fsd, "gh", lambda m, p: (200, []))

    def boom(*a, **k):  # noqa: ANN002, ANN003
        raise AssertionError("must not run git when no branches match")

    monkeypatch.setattr(fsd.subprocess, "run", boom)
    assert fsd.rebase_feature_branches("ledoent/ddmrp", ["19.0-mig-*"], "19.0") == []


class _Fake:
    def __init__(self, rc=0, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_rebase_one_fetches_with_full_refspec(monkeypatch):
    # Regression: a --single-branch clone + bare `fetch origin <branch>`
    # populates FETCH_HEAD but NOT origin/<branch>, so the checkout below
    # explodes. The fetch must use refs/heads/<b>:refs/remotes/origin/<b>.
    from pathlib import Path

    calls = []

    def fake_run(cmd, cwd=None, capture_output=False, env=None, check=False, **k):
        calls.append(cmd)
        args = [c for c in cmd if c != "git"]
        if "rev-list" in args:
            return _Fake(0, out=b"2\n")
        if "rev-parse" in args:
            return _Fake(0, out=b"deadbeefcafe\n")
        if "merge-base" in args:
            return _Fake(0, out=b"abc123\n")
        return _Fake(0)

    monkeypatch.setattr(fsd.subprocess, "run", fake_run)
    res = fsd._rebase_one(Path("/tmp/x"), "ledoent/ddmrp", "19.0-mig-foo", "19.0", "origin/19.0")
    assert res["rebase_status"] == "rebased"
    fetch_cmds = [c for c in calls if "fetch" in c]
    assert fetch_cmds and any(
        "refs/heads/19.0-mig-foo:refs/remotes/origin/19.0-mig-foo" in c
        for c in fetch_cmds
    ), f"fetch must use a full refspec, got: {fetch_cmds}"
    # Push must use an explicit lease (<ref>:<oid>) — the bare form trips
    # "stale info" against a refspec-fetched tracking ref.
    push_cmds = [c for c in calls if "push" in c]
    assert push_cmds and any(
        "--force-with-lease=refs/heads/19.0-mig-foo:deadbeefcafe" in c
        for c in push_cmds
    ), f"push must use an explicit lease, got: {push_cmds}"


# --- 2026-11-29: stop re-reporting branches that can never be consumed ---


def test_excluded_and_pr_closed_branches_are_not_cloned(monkeypatch):
    # rebase_exclude parks a branch on purpose; a branch whose every PR is
    # closed/merged has no consumer. Neither may be rebased, and when
    # nothing else is left the fork must not even be cloned.
    def fake_gh(method, path):
        if "/branches?" in path:
            return (200, [{"name": "19.0-fix-parked"}, {"name": "19.0-mig-done"}])
        if "/pulls?" in path:
            return (200, [{"state": "closed"}])
        raise AssertionError(path)

    monkeypatch.setattr(fsd, "gh", fake_gh)

    def boom(*a, **k):  # noqa: ANN002, ANN003
        raise AssertionError("must not clone")

    monkeypatch.setattr(fsd.subprocess, "run", boom)
    out = fsd.rebase_feature_branches(
        "ledoent/OpenUpgrade", ["19.0-*"], "19.0",
        exclude=["19.0-fix-parked"], upstream_repo="OCA/OpenUpgrade",
    )
    assert {r["branch"]: r["rebase_status"] for r in out} == {
        "19.0-fix-parked": "excluded", "19.0-mig-done": "pr-closed",
    }


def test_pr_state_open_anywhere_wins(monkeypatch):
    # Fork PR open, upstream PR closed (the OpenUpgrade fork-only-PR
    # pattern) → still rebased.
    def fake_gh(method, path):
        return (200, [{"state": "open"}]) if path.startswith("/repos/ledoent/") else (200, [{"state": "closed"}])

    monkeypatch.setattr(fsd, "gh", fake_gh)
    assert fsd._pr_state("ledoent/OpenUpgrade", "OCA/OpenUpgrade", "19.0-mig-x") == "open"


def test_pr_state_none_when_no_prs(monkeypatch):
    # Branches aggregated by repos.yaml without a PR must keep rebasing.
    monkeypatch.setattr(fsd, "gh", lambda m, p: (200, []))
    assert fsd._pr_state("ledoent/OpenUpgrade", "OCA/OpenUpgrade", "19.0-mig-y") == "none"


def _fake_git(counts, cherry=b""):
    """counts: {'<a>..<b>': n} for rev-list --count lookups."""
    def fake_run(cmd, cwd=None, capture_output=False, env=None, check=False, **k):
        args = [c for c in cmd if c != "git"]
        if "rev-list" in args:
            return _Fake(0, out=f"{counts[args[-1]]}\n".encode())
        if "cherry" in args:
            return _Fake(0, out=cherry)
        if "rev-parse" in args:
            return _Fake(0, out=b"deadbeef\n")
        return _Fake(0)
    return fake_run


def test_branch_with_no_own_commits_is_merged_upstream(monkeypatch):
    # The 13 ddmrp branches the nightly rebase had emptied to 0/0.
    from pathlib import Path
    monkeypatch.setattr(fsd.subprocess, "run", _fake_git({
        "origin/b..origin/19.0": 5, "origin/19.0..origin/b": 0,
    }))
    r = fsd._rebase_one(Path("/tmp/x"), "ledoent/ddmrp", "b", "19.0", "origin/19.0")
    assert r["rebase_status"] == "merged-upstream"


def test_patch_equivalent_branch_is_superseded_not_pushed(monkeypatch):
    from pathlib import Path
    calls = []
    inner = _fake_git({"origin/b..origin/19.0": 3, "origin/19.0..origin/b": 2},
                      cherry=b"- 1111\n- 2222\n")

    def rec(cmd, *a, **k):
        calls.append(cmd)
        return inner(cmd, *a, **k)

    monkeypatch.setattr(fsd.subprocess, "run", rec)
    r = fsd._rebase_one(Path("/tmp/x"), "ledoent/ddmrp", "b", "19.0", "origin/19.0")
    assert r["rebase_status"] == "superseded"
    assert not any("push" in c for c in calls)
