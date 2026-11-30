#!/usr/bin/env python3
"""Render the daily digest email from collected JSON artifacts.

Reads sync-results.json, mig-buckets.json, and (optionally)
forward-port-distribution.json from CWD. Writes digest.html,
digest.subject, and digest.exit which the workflow's email step
consumes.

Splitting render from collection means the distributor's outcomes
land in the email body — previously they only appeared in the
artifact tarball, so a 14/14 failure (like our first run) sent a
"looks fine" digest. With this split, both the per-branch sync and
the forward-port distribution show up in the inbox.
"""

from __future__ import annotations

import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from fork_sync_digest import MANAGED_COMMIT_PATTERNS


def _load(path: str, default):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else default


def render(
    sync_results: list[dict],
    mig_buckets: dict[str, list[dict]],
    distribution: list[dict],
    rebase_results: list[dict] | None = None,
) -> tuple[str, str, str]:
    rebase_results = rebase_results or []
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Separate regular syncs from ledoent checks
    sync_only = [r for r in sync_results if r.get("branch") != "ledoent"]
    ledoent_checks = [r for r in sync_results if r.get("branch") == "ledoent"]

    sync_fail = [
        r for r in sync_only if r["status"] >= 400 and not r["skipped"]
    ]
    sync_updated = [
        r for r in sync_only if r.get("merge_type") in ("fast-forward", "merge")
    ]
    sync_nochange = [
        r for r in sync_only
        if r.get("merge_type") == "none" and r["status"] < 400
    ]
    sync_skipped = [r for r in sync_only if r["skipped"]]
    # Divergence = a series branch has commits upstream doesn't, by any
    # hand other than the distributor's. Someone pushed work to a mirror
    # branch. The sync refuses to merge it (a merge would only entrench
    # the drift), so it stays broken until a human resets it.
    sync_diverged = [
        r for r in sync_only
        if r.get("diverged") and not r["skipped"]
    ]
    # No common ancestor with upstream: the branch can never be synced.
    # Reported on its own so it isn't mistaken for a merge conflict.
    sync_orphan = [r for r in sync_only if r.get("orphan")]
    # Ahead only by the distributor's forward-port.yml chore commit.
    # Still not a mirror, so still not merged — but attributable to the
    # pipeline rather than a stray push, so it gets a footer line instead
    # of the subject-line alarm.
    sync_managed_overlay = [
        r for r in sync_results
        if r.get("managed_overlay") and not r["skipped"]
    ]

    ledoent_fail = [r for r in ledoent_checks if r["status"] >= 400]
    ledoent_clean = [r for r in ledoent_checks if r["status"] == 200]

    rebase_done = [r for r in rebase_results if r["rebase_status"] == "rebased"]
    rebase_current = [r for r in rebase_results if r["rebase_status"] == "already-current"]
    rebase_conflict = [r for r in rebase_results if r["rebase_status"] == "conflict"]
    rebase_error = [r for r in rebase_results if r["rebase_status"] == "error"]
    # Not rebased because there is nothing left to rebase for: the work is
    # upstream or its PRs are closed. Listed once as "retire these", never
    # counted as conflicts — the old digest re-reported them every night.
    rebase_retire = [
        r for r in rebase_results
        if r["rebase_status"] in ("merged-upstream", "superseded", "pr-closed")
    ]
    rebase_excluded = [r for r in rebase_results if r["rebase_status"] == "excluded"]

    dist_fail = [r for r in distribution if r["action"] == "failed"]
    dist_created = [r for r in distribution if r["action"] == "created"]
    dist_updated = [r for r in distribution if r["action"] == "updated"]
    dist_unchanged = [r for r in distribution if r["action"] == "unchanged"]

    ledoent_summary = ""
    if ledoent_checks:
        ledoent_summary = (
            f" · <b>custom branches:</b> {len(ledoent_clean)} clean · "
            f'<span style="color:{"#c00" if ledoent_fail else "#0a0"}">'
            f"{len(ledoent_fail)} failed</span>"
        )

    lines: list[str] = [
        '<html><body style="font-family: -apple-system, sans-serif; '
        'max-width: 800px;">',
        f"<h2>Ledoent fork digest — {today}</h2>",
        f"<p><b>Sync:</b> {len(sync_updated)} updated · "
        f"{len(sync_nochange)} already current · "
        f"{len(sync_skipped)} skipped (branch n/a) · "
        f'<span style="color:{"#c00" if sync_fail else "#0a0"}">'
        f"{len(sync_fail)} failed</span>"
        + (
            f' · <span style="color:#c80">{len(sync_diverged)} diverged</span>'
            if sync_diverged else ""
        )
        + (
            f' · <span style="color:#c80">{len(sync_orphan)} no shared history</span>'
            if sync_orphan else ""
        )
        + ledoent_summary
        + "</p>",
    ]
    if distribution:
        lines.append(
            f"<p><b>Forward-port distribution:</b> "
            f"{len(dist_created)} created · {len(dist_updated)} updated · "
            f"{len(dist_unchanged)} unchanged · "
            f'<span style="color:{"#c00" if dist_fail else "#0a0"}">'
            f"{len(dist_fail)} failed</span></p>"
        )

    if sync_fail:
        lines.append('<h3 style="color:#c00">⚠️ Sync failures</h3><ul>')
        for r in sync_fail:
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code> "
                f"({html.escape(r['branch'])}): "
                f"HTTP {r['status']} — {html.escape(r['message'])}</li>"
            )
        lines.append("</ul>")

    if sync_diverged:
        lines.append(
            '<h3 style="color:#c80">⚠️ Diverged from upstream</h3>'
            "<p>These fork branches have non-managed commits the upstream "
            "doesn't — i.e. work landed directly on a series-named branch. "
            "Investigate before the next sync layers more merge commits "
            "on top.</p><ul>"
        )
        for r in sync_diverged:
            ahead = r.get("ahead_by") or 0
            behind = r.get("behind_by") or 0
            unmanaged = [
                s for s in r.get("ahead_commits", [])
                if s and not any(p.match(s) for p in MANAGED_COMMIT_PATTERNS)
            ]
            commits_html = ""
            if unmanaged:
                items = "".join(
                    f"<li><code>{html.escape(s)}</code></li>"
                    for s in unmanaged[:5]
                )
                more = (
                    f"<li><i>… +{len(unmanaged) - 5} more</i></li>"
                    if len(unmanaged) > 5 else ""
                )
                commits_html = f"<ul>{items}{more}</ul>"
            reset_html = ""
            if r.get("safe_to_reset") and r.get("reset_sha"):
                cmd = (
                    f"gh api -X PATCH repos/{r['repo']}/git/refs/heads/{r['branch']} "
                    f"-f sha={r['reset_sha']} -F force=true"
                )
                reset_html = (
                    "<br><b>Safe to reset</b> — the ahead commits are only sync "
                    "merges / the distributor's forward-port.yml, so nothing "
                    "would be lost. Tag the old tip first; a protected branch "
                    "needs <code>allow_force_pushes</code> for the duration:"
                    f"<br><code>{html.escape(cmd)}</code>"
                )
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code> "
                f"({html.escape(r['branch'])}): "
                f"<b>{ahead} ahead</b>, {behind} behind{commits_html}{reset_html}</li>"
            )
        lines.append("</ul>")

    if sync_orphan:
        lines.append(
            '<h3 style="color:#c80">⚠️ No shared history with upstream</h3>'
            "<p>GitHub finds no common ancestor, so merge-upstream can only "
            "fail. Remove the branch from <code>branches:</code> in "
            "forks.yml, or rebuild it on the upstream branch.</p><ul>"
        )
        for r in sync_orphan:
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code> "
                f"({html.escape(r['branch'])})</li>"
            )
        lines.append("</ul>")

    if ledoent_fail:
        lines.append('<h3 style="color:#c00">⚠️ Custom branch (<code>ledoent</code>) check failures</h3>')
        lines.append('<p>The following custom branches failed to rebase or aggregate cleanly against their upstream targets:</p><ul>')
        for r in ledoent_fail:
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code>: "
                f"<b>{html.escape(r['check_status'])}</b> — "
                f"<pre style='background:#f5f5f5;padding:5px;font-size:12px;'>{html.escape(r['message'])}</pre></li>"
            )
        lines.append("</ul>")

    if dist_fail:
        lines.append('<h3 style="color:#c00">⚠️ Distributor failures</h3><ul>')
        for r in dist_fail:
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code>: "
                f"{html.escape(r['detail'])}</li>"
            )
        lines.append("</ul>")

    if sync_updated:
        lines.append("<h3>Synced</h3><ul>")
        for r in sync_updated:
            lines.append(
                f"<li><code>{html.escape(r['repo'])}</code> "
                f"({html.escape(r['branch'])}): "
                f"{html.escape(r.get('merge_type') or '')}</li>"
            )
        lines.append("</ul>")

    total_migs = sum(len(v) for v in mig_buckets.values())
    if total_migs:
        lines.append(
            f"<h3>Upstream [MIG] PRs merged in last 24h ({total_migs})</h3>"
        )
        for repo, items in sorted(mig_buckets.items()):
            if not items:
                continue
            lines.append(f"<h4>{html.escape(repo)}</h4><ul>")
            for it in items:
                lines.append(
                    f'<li><a href="{html.escape(it["url"])}">'
                    f"#{it['number']}</a> "
                    f"<b>{html.escape(it['title'])}</b> — "
                    f"@{html.escape(it.get('user') or '')} "
                    f"<small>{html.escape(it.get('merged_at') or '')}</small>"
                    "</li>"
                )
            lines.append("</ul>")
    else:
        lines.append("<p><i>No upstream [MIG] PRs merged in the last 24h.</i></p>")

    if rebase_results:
        lines.append(
            "<h3>Feature-branch rebases</h3>"
            f"<p>{len(rebase_done)} rebased · {len(rebase_current)} already current · "
            f'<span style="color:{"#c80" if rebase_conflict else "#0a0"}">'
            f"{len(rebase_conflict)} conflict</span>"
            + (
                f' · <span style="color:#c00">{len(rebase_error)} error</span>'
                if rebase_error else ""
            )
            + (f" · {len(rebase_retire)} to retire" if rebase_retire else "")
            + (f" · {len(rebase_excluded)} excluded" if rebase_excluded else "")
            + "</p>"
        )
        if rebase_conflict or rebase_error:
            lines.append(
                '<p style="color:#c80">Need manual rebase '
                "(resolve before opening the PR):</p><ul>"
            )
            for r in rebase_conflict + rebase_error:
                lines.append(
                    f"<li><code>{html.escape(r['repo'])}</code> "
                    f"({html.escape(r['branch'])}): "
                    f"<b>{html.escape(r['rebase_status'])}</b> — "
                    f"{html.escape(r['message'])}</li>"
                )
            lines.append("</ul>")
        if rebase_done:
            lines.append("<ul>")
            for r in rebase_done:
                lines.append(
                    f"<li><code>{html.escape(r['repo'])}</code> "
                    f"({html.escape(r['branch'])}): {html.escape(r['message'])}</li>"
                )
            lines.append("</ul>")
        if rebase_retire:
            lines.append(
                "<p>Not rebased — nothing left to rebase for. Archive and "
                "delete these branches:</p><ul>"
            )
            for r in rebase_retire:
                lines.append(
                    f"<li><code>{html.escape(r['repo'])}</code> "
                    f"({html.escape(r['branch'])}): "
                    f"<i>{html.escape(r['rebase_status'])}</i> — "
                    f"{html.escape(r['message'])}</li>"
                )
            lines.append("</ul>")

    if sync_skipped:
        lines.append(
            '<hr><p style="color:#888;font-size:11px"><b>Skipped:</b> '
            + " · ".join(
                f"<code>{html.escape(r['repo'])}@{html.escape(r['branch'])}</code>"
                f" ({html.escape(r.get('skip_reason') or 'branch n/a')})"
                for r in sync_skipped
            )
            + "</p>"
        )
    if rebase_excluded:
        lines.append(
            '<p style="color:#888;font-size:11px"><b>Excluded from rebasing '
            "(forks.yml <code>rebase_exclude</code>):</b> "
            + " · ".join(
                f"<code>{html.escape(r['repo'])}@{html.escape(r['branch'])}</code>"
                for r in rebase_excluded
            )
            + "</p>"
        )
    if sync_managed_overlay:
        lines.append(
            '<hr><p style="color:#888;font-size:11px">'
            f"<b>Managed overlay:</b> {len(sync_managed_overlay)} branches "
            "are ahead of upstream by the forward-port.yml distributor "
            "commit alone. Not a stray push — but not an exact mirror "
            "either, so they were <i>not</i> merged. Reset them to the "
            "upstream tip (or turn off <code>install_forward_port</code>) "
            "to get them syncing again.</p>"
        )
    lines.append(
        '<hr><p style="color:#888;font-size:11px">'
        "Generated by ledoent/.github/.github/workflows/fork-sync-and-digest.yml "
        "— edit <code>.github/forks.yml</code> to add/remove tracked forks.</p>"
    )
    lines.append("</body></html>")

    subject_parts = [f"Ledoent digest {today}"]
    if sync_fail:
        subject_parts.append(f"⚠️ {len(sync_fail)} sync fail")
    if dist_fail:
        subject_parts.append(f"⚠️ {len(dist_fail)} dist fail")
    if sync_diverged:
        subject_parts.append(f"⚠️ {len(sync_diverged)} diverged")
    if sync_orphan:
        subject_parts.append(f"⚠️ {len(sync_orphan)} no shared history")
    if ledoent_fail:
        subject_parts.append(f"⚠️ {len(ledoent_fail)} ledoent fail")
    if rebase_conflict:
        subject_parts.append(f"⚠️ {len(rebase_conflict)} rebase conflict")
    if rebase_error:
        subject_parts.append(f"⚠️ {len(rebase_error)} rebase error")
    if total_migs:
        subject_parts.append(f"{total_migs} MIG")
    subject = " — ".join(subject_parts)

    # Rebase conflicts/errors are actionable (block the day's PR) but not a
    # workflow failure — surfaced in the subject, kept out of the exit marker
    # so the run stays green.
    fail_count = len(sync_fail) + len(dist_fail) + len(ledoent_fail)
    return subject, "\n".join(lines), str(fail_count)


def main() -> int:
    sync_results = _load("sync-results.json", [])
    mig_buckets = _load("mig-buckets.json", {})
    distribution = _load("forward-port-distribution.json", [])
    rebase_results = _load("rebase-results.json", [])

    subject, body_html, exit_marker = render(
        sync_results, mig_buckets, distribution, rebase_results
    )
    Path("digest.html").write_text(body_html)
    Path("digest.subject").write_text(subject)
    Path("digest.exit").write_text(exit_marker)

    print(f"Wrote digest.html ({len(body_html)} bytes), subject: {subject}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
