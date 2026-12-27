#!/usr/bin/env python3
"""Falsifiable unit tests for private-only stable-branch telemetry and deduplication."""

import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import github_telemetry
import org_config

FIXED_NOW = datetime(2026, 12, 27, 18, 0, 0, tzinfo=timezone.utc)


class _MockResponse:
    def __init__(self, status, payload):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _repo_node(name, is_priv, lang, size, c_life, c_30, authors, def_branch="main", def_oid="sha_main", extra_refs=None):
    node = {
        "name": name,
        "isPrivate": is_priv,
        "description": "Security compliance harness" if name == "audits" else "App ecosystem",
        "repositoryTopics": {"nodes": []},
        "languages": {"edges": [{"size": size, "node": {"name": lang}}] if lang else []},
        "defaultBranchRef": {
            "name": def_branch,
            "target": {
                "oid": def_oid,
                "historyAllTime": {"totalCount": c_life},
                "history30Days": {
                    "totalCount": c_30,
                    "nodes": [{"author": {"user": {"login": a}}} for a in authors],
                },
            },
        },
        "refMain": {"name": "main", "target": {"oid": def_oid}} if def_branch == "main" else None,
        "refMaster": None,
        "refDev": None,
        "refDevelop": None,
    }
    if extra_refs:
        node.update(extra_refs)
    return node


def _commit_payload(sha, iso_date, login):
    return {
        "sha": sha,
        "commit": {"author": {"date": iso_date}, "committer": {"date": iso_date}},
        "author": {"login": login} if login else None,
    }


class GithubTelemetryTests(unittest.TestCase):
    def test_graphql_502_halving_private_only_exclusion_and_audits_domain(self):
        """Adversarial test: public .github/GSoC repos contribute 0 commits/bytes; private audits is counted."""
        observed_sizes, sleeps, participation_calls, compare_calls = [], [], [], []

        def fake_urlopen(req, timeout=25):
            url = req.full_url
            if url.endswith("/graphql"):
                vars_in = json.loads(req.data.decode("utf-8"))["variables"]
                observed_sizes.append(vars_in["pageSize"])
                if len(observed_sizes) == 1:
                    raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, io.BytesIO(b""))
                if vars_in["cursor"] is None:
                    audits_node = _repo_node("audits", True, "Shell", 4096, 85, 7, ["pradeeban", "bot[bot]"])
                    dot_gh_node = _repo_node(".github", False, "Python", 99999, 504, 75, ["healthy-autopilot[bot]"])
                    return _MockResponse(200, {"data": {"organization": {"repositories": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                        "nodes": [audits_node, dot_gh_node],
                    }}}})
                gsoc_node = _repo_node(
                    "bio-block", False, "Solidity", 88888, 115, 3, ["public-gsoc-student"],
                    extra_refs={"refDev": {"name": "dev", "target": {"oid": "sha_gsoc_dev"}}},
                )
                return _MockResponse(200, {"data": {"organization": {"repositories": {
                    "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
                    "nodes": [gsoc_node],
                }}}})
            if "/orgs/" in url and url.endswith(org_config.ORG_NAME):
                return _MockResponse(200, {"public_repos": 2, "total_private_repos": 1})
            if "/members" in url:
                return _MockResponse(200, [{"login": "Chali-healthy"}, {"login": "pradeeban"}, {"login": "public-gsoc-student"}])
            if "/outside_collaborators" in url:
                return _MockResponse(200, [{"login": "public-gsoc-student"}])
            if "/stats/participation" in url:
                participation_calls.append(url)
                return _MockResponse(200, {"all": [0] * 50 + [1, 6]})
            if "/compare/" in url:
                compare_calls.append(url)
                return _MockResponse(200, {"ahead_by": 313, "commits": []})
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            stats = github_telemetry.fetch_live_stats("tok", org_config, sleep_fn=sleeps.append, now_utc=FIXED_NOW)

        self.assertEqual((observed_sizes[:2], sleeps[0]), ([15, 7], 2.0))
        self.assertEqual((stats["total_repos"], stats["private_repos"], stats["public_repos"]), (3, 1, 2))
        # Public .github (504/75) and bio-block (115 + 313 dev) must contribute ZERO to private tallies
        self.assertEqual((stats["total_commits_lifetime"], stats["total_commits_30_days"]), (85, 7))
        self.assertEqual(stats["domain_commits_lifetime"]["Cybersecurity & Compliance"], 85)
        self.assertEqual(stats["domain_commits_30_days"]["Cybersecurity & Compliance"], 7)
        self.assertEqual(stats["languages"], {"Shell": 4096})
        self.assertEqual(len(participation_calls), 1)
        self.assertIn("/audits/stats/participation", participation_calls[0])
        self.assertEqual(compare_calls, [])
        self.assertEqual(stats["active_dev_logins"], ["pradeeban"])

    def test_stable_branch_deduplication_and_post_merge_conservation(self):
        """Proves exact SHA deduplication across dev/develop and conservation once dev merges to main."""
        mvp_before = _repo_node(
            "MVP-CUSTOMER-DEMO", True, "JavaScript", 10240, 1000, 40, ["anbhimi"],
            extra_refs={
                "refDev": {"name": "dev", "target": {"oid": "sha_dev"}},
                "refDevelop": {"name": "develop", "target": {"oid": "sha_develop"}},
            },
        )
        shared_c = _commit_payload("sha_u1", "2026-12-25T10:00:00Z", "Chali-healthy")
        dev_recent = _commit_payload("sha_u2", "2026-12-26T15:00:00Z", "Chali-healthy")
        dev_old = _commit_payload("sha_u3", "2026-06-10T12:00:00Z", "Chali-healthy")
        develop_extra = _commit_payload("sha_u4", "2026-12-24T09:00:00Z", "imvenkat178")

        def make_handler(repo_node):
            def handler(req, timeout=25):
                url = req.full_url
                if url.endswith("/graphql"):
                    return _MockResponse(200, {"data": {"organization": {"repositories": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [repo_node],
                    }}}})
                if url.endswith(f"/orgs/{org_config.ORG_NAME}"):
                    return _MockResponse(200, {"public_repos": 0, "total_private_repos": 1})
                if "/members" in url:
                    return _MockResponse(200, [{"login": "Chali-healthy"}, {"login": "anbhimi"}, {"login": "imvenkat178"}])
                if "/outside_collaborators" in url:
                    return _MockResponse(200, [])
                if "/stats/participation" in url:
                    return _MockResponse(200, {"all": [0] * 51 + [10]})
                if "/compare/main...dev?" in url:
                    return _MockResponse(200, {"ahead_by": 3, "commits": [dev_old, shared_c, dev_recent]})
                if "/compare/main...develop?" in url:
                    # Overlaps `shared_c` with `dev`: must NOT be double counted!
                    return _MockResponse(200, {"ahead_by": 2, "commits": [shared_c, develop_extra]})
                raise AssertionError(f"Unexpected URL: {url}")
            return handler

        with patch("urllib.request.urlopen", side_effect=make_handler(mvp_before)):
            before_stats = github_telemetry.fetch_live_stats("tok", org_config, sleep_fn=lambda _: None, now_utc=FIXED_NOW)

        # 1000 main + 4 unique across (dev U develop) = 1004; 40 main 30d + 3 unique 30d = 43
        self.assertEqual(before_stats["total_commits_lifetime"], 1004)
        self.assertEqual(before_stats["total_commits_30_days"], 43)
        self.assertEqual(before_stats["weekly_activity"][51], 10 + 3)
        self.assertEqual(before_stats["active_dev_logins"], ["Chali-healthy", "anbhimi", "imvenkat178"])

        # Simulate merging dev & develop into main (all 4 unique commits + 0 merge commit -> 1004 on main, tips equal)
        mvp_after = _repo_node(
            "MVP-CUSTOMER-DEMO", True, "JavaScript", 10240, 1004, 43,
            ["anbhimi", "Chali-healthy", "imvenkat178"], def_oid="sha_merged",
            extra_refs={
                "refDev": {"name": "dev", "target": {"oid": "sha_merged"}},
                "refDevelop": {"name": "develop", "target": {"oid": "sha_merged"}},
            },
        )
        with patch("urllib.request.urlopen", side_effect=make_handler(mvp_after)):
            after_stats = github_telemetry.fetch_live_stats("tok", org_config, sleep_fn=lambda _: None, now_utc=FIXED_NOW)

        self.assertEqual(after_stats["total_commits_lifetime"], 1004)
        self.assertEqual(after_stats["total_commits_30_days"], 43)

    def test_unrelated_history_404_skip_and_truncated_compare_fallback(self):
        """Adversarial test: HTTP 404 unrelated history adds 0; ahead_by > 100 subtracts main 52w SHAs cleanly."""
        idos_node = _repo_node(
            "IDOs", True, "Go", 2048, 139, 3, ["anbhimi"],
            extra_refs={"refDev": {"name": "dev", "target": {"oid": "sha_orphan_dev"}}},
        )
        big_dev_node = _repo_node(
            "BioBlock-Commercial", True, "Rust", 4096, 300, 8, ["anbhimi"],
            extra_refs={"refDev": {"name": "dev", "target": {"oid": "sha_big_dev"}}},
        )
        old_slice = [
            _commit_payload(f"sha_old_{i}", "2024-03-01T00:00:00Z", "anbhimi")
            for i in range(100)
        ]

        def handler(req, timeout=25):
            url = req.full_url
            if url.endswith("/graphql"):
                return _MockResponse(200, {"data": {"organization": {"repositories": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [idos_node, big_dev_node],
                }}}})
            if url.endswith(f"/orgs/{org_config.ORG_NAME}"):
                return _MockResponse(200, {"public_repos": 0, "total_private_repos": 2})
            if "/members" in url or "/outside_collaborators" in url:
                return _MockResponse(200, [{"login": "Chali-healthy"}, {"login": "anbhimi"}])
            if "/stats/participation" in url:
                return _MockResponse(200, {"all": [0] * 52})
            if "/IDOs/compare/main...dev" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            if "/BioBlock-Commercial/compare/main...dev" in url:
                return _MockResponse(200, {"ahead_by": 120, "commits": old_slice})
            if "/BioBlock-Commercial/commits?sha=main&" in url:
                return _MockResponse(200, [
                    _commit_payload("sha_synced_1", "2026-12-22T10:00:00Z", "anbhimi"),
                    _commit_payload("sha_synced_2", "2026-12-21T10:00:00Z", "anbhimi"),
                ])
            if "/BioBlock-Commercial/commits?sha=dev&" in url:
                return _MockResponse(200, [
                    _commit_payload("sha_dev_new_1", "2026-12-26T11:00:00Z", "Chali-healthy"),
                    _commit_payload("sha_dev_new_2", "2026-12-25T11:00:00Z", "Chali-healthy"),
                    _commit_payload("sha_synced_1", "2026-12-22T10:00:00Z", "anbhimi"),
                    _commit_payload("sha_synced_2", "2026-12-21T10:00:00Z", "anbhimi"),
                ])
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=handler):
            stats = github_telemetry.fetch_live_stats("tok", org_config, sleep_fn=lambda _: None, now_utc=FIXED_NOW)

        # IDOs adds 0 from orphan dev (139); BioBlock-Commercial adds 120 lifetime (300 + 120 = 420) => 559
        self.assertEqual(stats["total_commits_lifetime"], 139 + 300 + 120)
        # 30d: 3 (IDOs main) + 8 (BioBlock main) + 2 unique recent dev (synced_1 & synced_2 subtracted!) = 13
        self.assertEqual(stats["total_commits_30_days"], 13)
        self.assertEqual(stats["weekly_activity"][51], 2)
        self.assertEqual(stats["active_dev_logins"], ["Chali-healthy", "anbhimi"])

    def test_private_scope_guard_and_participation_202_warmup(self):
        """Verifies public-only fallback guard aborts and HTTP 202 participation retries sum cleanly."""
        def degraded_urlopen(req, timeout=25):
            url = req.full_url
            if url.endswith("/graphql"):
                node = _repo_node(".github", False, "", 0, 12, 2, [])
                return _MockResponse(200, {"data": {"organization": {"repositories": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [node],
                }}}})
            if "/orgs/" in url and url.endswith(org_config.ORG_NAME):
                return _MockResponse(200, {"public_repos": 1, "total_private_repos": 4})
            return _MockResponse(200, [])

        with patch("urllib.request.urlopen", side_effect=degraded_urlopen):
            self.assertIsNone(github_telemetry.fetch_live_stats("tok", org_config, sleep_fn=lambda _: None))

        attempts = {"n": 0}
        def fake_rest(token, endpoint, sleep_fn=None):
            attempts["n"] += 1
            return (202, {}) if attempts["n"] == 1 else (200, {"all": [0] * 50 + [3, 7]})

        with patch.object(github_telemetry, "fetch_rest_json", side_effect=fake_rest):
            weekly = github_telemetry.fetch_weekly_activity("tok", "org", ["repo-a"], sleep_fn=lambda _: None)
        self.assertEqual((attempts["n"], weekly[50], weekly[51]), (2, 3, 7))


if __name__ == "__main__":
    unittest.main()
