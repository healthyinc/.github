#!/usr/bin/env python3
"""Deduplicated secondary stable-branch commit telemetry resolver.

Computes exact unique commit counts, 30-day velocity, authorized contributor logins,
and 52-week Coordinated Universal Time (UTC) histogram buckets across secondary stable
branches (such as `dev` or `develop`) relative to each repository's default branch.

Set-Union Commit Conservation Identity:
  |H(B_0) U (U_{k=1..m} H(B_k))| = |H(B_0)| + |U_{k=1..m} (H(B_k) \\ H(B_0))|
  Plain-English Meaning: Total unique commits across a repository's stable branches equal
    the default branch's commit count plus only those commits reachable from secondary
    stable branches that are not reachable from the default branch.
  Variables & Bounds:
    - B_0: Repository default branch (for example `main`), |H(B_0)| >= 0 integer commits.
    - B_k: Secondary stable branch in STABLE_BRANCH_NAMES \\ {B_0}, k in [1, m].
    - H(B_k) \\ H(B_0): Merge-base difference (`B_0...B_k`), >= 0 integer commits.
  Runtime Effect: Prevents double counting when `main` syncs into `dev`, when multiple
    secondary stable branches share history, or after `dev` merges into `main` (delta -> 0).
  Unrelated-History Guard: If GitHub's compare Application Programming Interface (API)
    returns Hypertext Transfer Protocol (HTTP) 404 (no common ancestor after a history
    rewrite), the branch is skipped (+0) so rewritten legacy commits are never duplicated.
"""

import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

MAX_PAGINATED_COMMIT_PAGES = 15
BRANCH_REF_ALIASES = (
    ("main", "refMain"),
    ("master", "refMaster"),
    ("dev", "refDev"),
    ("develop", "refDevelop"),
)


def parse_git_iso(iso_str):
    """Parses a GitHub ISO-8601 UTC timestamp string (YYYY-MM-DDTHH:MM:SSZ) into datetime."""
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        cleaned = iso_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


SECONDS_PER_WEEK = 7 * 86400


def week_bucket_index(commit_dt_utc, now_utc):
    """Maps a UTC commit timestamp into GitHub `/stats/participation`'s 52-week index [0, 51].

    Week Index Equation:
      weeks_ago = int(max(0.0, (now_utc - commit_dt_utc).total_seconds()) // 604800)
      idx = 51 - weeks_ago
    Plain-English Meaning: Divides elapsed seconds before `now_utc` into 52 rolling 7-day
      (604,800-second) intervals, placing the trailing 7 days in slot 51 and 51-52 weeks ago in slot 0.
    Variables & Bounds:
      - commit_dt_utc, now_utc: UTC-aware timestamps; future clock skew clamped to 0.0 seconds.
      - idx: Integer bucket index in [0, 51], or None when commit_dt_utc is older than 52 weeks.
    Runtime Effect: Aligns unique `dev` weekly commits directly with `/stats/participation` bars.
    """
    if commit_dt_utc is None or now_utc is None:
        return None
    elapsed_seconds = max(0.0, (now_utc - commit_dt_utc).total_seconds())
    weeks_ago = int(elapsed_seconds // SECONDS_PER_WEEK)
    if 0 <= weeks_ago < 52:
        return 51 - weeks_ago
    return None


def _extract_commit_date_and_login(commit_obj):
    """Extracts (datetime_utc, author_login) from a REST API commit payload."""
    inner = commit_obj.get("commit") or {}
    date_str = (
        (inner.get("author") or {}).get("date")
        or (inner.get("committer") or {}).get("date")
    )
    author_block = commit_obj.get("author") or {}
    login = author_block.get("login") if isinstance(author_block, dict) else None
    return parse_git_iso(date_str), login


def _fetch_branch_commits_since(token, org_name, repo_name, branch_name, since_iso, fetch_rest_fn):
    """Paginates REST `/commits` for `branch_name` since `since_iso`."""
    q_sha = urllib.parse.quote(branch_name, safe="")
    q_since = urllib.parse.quote(since_iso, safe="")
    collected = []
    for page in range(1, MAX_PAGINATED_COMMIT_PAGES + 1):
        endpoint = f"repos/{org_name}/{repo_name}/commits?sha={q_sha}&since={q_since}&per_page=100&page={page}"
        status, data = fetch_rest_fn(token, endpoint)
        if status != 200 or not isinstance(data, list) or not data:
            break
        collected.extend(data)
        if len(data) < 100:
            break
    return collected


def extract_secondary_stable_branches(repo_node, stable_branch_names):
    """Returns ordered secondary stable branch names whose tip Secure Hash Algorithm (SHA) differs from default."""
    default_ref = repo_node.get("defaultBranchRef") or {}
    default_name = default_ref.get("name")
    default_oid = (default_ref.get("target") or {}).get("oid")
    if not default_name:
        return []

    allowed = {b.lower() for b in stable_branch_names}
    candidates = []
    for canonical_name, alias_key in BRANCH_REF_ALIASES:
        if canonical_name.lower() not in allowed:
            continue
        ref_node = repo_node.get(alias_key)
        if not isinstance(ref_node, dict):
            continue
        b_name = ref_node.get("name") or canonical_name
        b_oid = (ref_node.get("target") or {}).get("oid")
        if b_name != default_name and b_oid and b_oid != default_oid:
            candidates.append(b_name)
    return candidates


def collect_unique_secondary_telemetry(
    token, org_name, repo_node, stable_branch_names, since_30d_dt, now_utc, fetch_rest_fn
):
    """Computes deduplicated unique commit metrics across secondary stable branches of one repository.

    Returns dict with keys:
      - lifetime_commits (int): Unique unmerged commits across secondary stable branches.
      - commits_30_days (int): Unique unmerged commits authored within trailing 30 days.
      - author_logins_30_days (set[str]): Raw GitHub author logins on unique 30-day commits.
      - weekly_commits (list[int]): 52-element weekly histogram delta for unique commits.
    """
    weekly_delta = [0] * 52
    authors_30d = set()
    extra_lifetime = 0
    extra_30d = 0

    default_name = (repo_node.get("defaultBranchRef") or {}).get("name")
    repo_name = repo_node.get("name")
    secondary_branches = extract_secondary_stable_branches(repo_node, stable_branch_names)
    if not default_name or not repo_name or not secondary_branches:
        return {
            "lifetime_commits": 0,
            "commits_30_days": 0,
            "author_logins_30_days": authors_30d,
            "weekly_commits": weekly_delta,
        }

    since_52w_dt = now_utc - timedelta(weeks=52)
    since_52w_iso = since_52w_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    default_52w_shas = None
    seen_lifetime_shas = set()
    seen_window_shas = set()

    q_base = urllib.parse.quote(default_name, safe="")
    for branch_name in secondary_branches:
        q_head = urllib.parse.quote(branch_name, safe="")
        endpoint = f"repos/{org_name}/{repo_name}/compare/{q_base}...{q_head}?per_page=100"
        status, cmp_data = fetch_rest_fn(token, endpoint)

        if status == 404:
            print(
                f"INFO: Skipping {repo_name}:{branch_name} (HTTP 404 unrelated history vs {default_name}).",
                file=sys.stderr,
            )
            continue
        if status != 200 or not isinstance(cmp_data, dict):
            continue

        ahead_by = int(cmp_data.get("ahead_by") or 0)
        if ahead_by <= 0:
            continue

        commits_slice = cmp_data.get("commits") or []
        if ahead_by <= len(commits_slice):
            for c_obj in commits_slice:
                sha = c_obj.get("sha")
                if not sha or sha in seen_lifetime_shas:
                    continue
                seen_lifetime_shas.add(sha)
                extra_lifetime += 1
                seen_window_shas.add(sha)
                c_dt, login = _extract_commit_date_and_login(c_obj)
                w_idx = week_bucket_index(c_dt, now_utc)
                if w_idx is not None:
                    weekly_delta[w_idx] += 1
                if c_dt is not None and c_dt >= since_30d_dt:
                    extra_30d += 1
                    if login:
                        authors_30d.add(login)
        else:
            # Exact set identity fallback when ahead_by exceeds single compare slice:
            # {c in H(B_k) \ H(B_0) : date(c) >= T_52w} = S(B_k, T_52w) \ S(B_0, T_52w)
            unseen_in_slice = 0
            for c_obj in commits_slice:
                sha = c_obj.get("sha")
                if sha and sha not in seen_lifetime_shas:
                    seen_lifetime_shas.add(sha)
                    unseen_in_slice += 1
            extra_lifetime += (ahead_by - len(commits_slice)) + unseen_in_slice

            if default_52w_shas is None:
                def_commits = _fetch_branch_commits_since(
                    token, org_name, repo_name, default_name, since_52w_iso, fetch_rest_fn
                )
                default_52w_shas = {c.get("sha") for c in def_commits if c.get("sha")}

            sec_commits = _fetch_branch_commits_since(
                token, org_name, repo_name, branch_name, since_52w_iso, fetch_rest_fn
            )
            for c_obj in sec_commits:
                sha = c_obj.get("sha")
                if not sha or sha in default_52w_shas or sha in seen_window_shas:
                    continue
                seen_window_shas.add(sha)
                seen_lifetime_shas.add(sha)
                c_dt, login = _extract_commit_date_and_login(c_obj)
                w_idx = week_bucket_index(c_dt, now_utc)
                if w_idx is not None:
                    weekly_delta[w_idx] += 1
                if c_dt is not None and c_dt >= since_30d_dt:
                    extra_30d += 1
                    if login:
                        authors_30d.add(login)

    return {
        "lifetime_commits": extra_lifetime,
        "commits_30_days": extra_30d,
        "author_logins_30_days": authors_30d,
        "weekly_commits": weekly_delta,
    }
