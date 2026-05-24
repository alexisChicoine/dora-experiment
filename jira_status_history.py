#!/usr/bin/env python3
"""Jira status history and DORA-style PR timing metrics (Jira + gh + DuckDB)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
from dotenv import load_dotenv
from jira import JIRA

REPO_ROOT = Path(__file__).resolve().parent
load_dotenv(REPO_ROOT / ".env", override=True)

DUCKDB_TABLE = "dora_pr_metrics"


@dataclass(frozen=True)
class StatusChange:
    issue_key: str
    at: str
    from_status: str | None
    to_status: str | None
    author: str


@dataclass
class IssueMetrics:
    jira_issue_key: str
    pr_number: int | None
    pr_url: str | None
    pr_author_login: str | None
    jira_in_progress_at: datetime | None
    pr_ready_for_review_at: datetime | None
    pr_merged_at: datetime | None
    minutes_jira_to_pr_ready: float | None
    minutes_pr_ready_to_merged: float | None
    minutes_jira_to_merged: float | None


def env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if value is None or value.strip() == "":
        raise SystemExit(f"Missing required environment variable: {name}")
    return value.strip()


def env_optional(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name, default)
    return value.strip() if value else default


def parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        text = re.sub(r"(\.\d{3})\d+", r"\1", text)
        text = text.replace("+0000", "+00:00")
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def minutes_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds() / 60.0, 2)


def connect_jira(site: str, email: str, token: str) -> JIRA:
    return JIRA(server=site.rstrip("/"), basic_auth=(email, token))


def gh_env() -> dict[str, str]:
    """Environment for gh subprocesses; forwards GH_TOKEN from .env if set."""
    env = os.environ.copy()
    token = env_optional("GH_TOKEN")
    if token:
        env["GH_TOKEN"] = token
    return env


def ensure_gh_authenticated() -> None:
    try:
        subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            check=True,
            env=gh_env(),
        )
    except FileNotFoundError:
        raise SystemExit("gh CLI not found. Install: https://cli.github.com/") from None
    except subprocess.CalledProcessError:
        raise SystemExit(
            "GitHub CLI is not authenticated. Run: gh auth login\n"
            "Or set GH_TOKEN in .env (https://github.com/settings/tokens)."
        ) from None


def ensure_jira_config() -> None:
    missing = [
        name
        for name in ("JIRA_SITE", "JIRA_EMAIL", "JIRA_API_TOKEN")
        if not env_optional(name)
    ]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}")


def github_repo_from_remote() -> str | None:
    try:
        url = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError:
        return None
    # https://github.com/owner/repo.git or git@github.com:owner/repo.git
    match = re.search(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/.]+)", url)
    if match:
        return f"{match.group('owner')}/{match.group('repo')}"
    return None


def gh_json(args: list[str]) -> Any:
    cmd = ["gh", *args]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=True, env=gh_env()
        )
    except FileNotFoundError:
        raise SystemExit("gh CLI not found. Install: https://cli.github.com/") from None
    except subprocess.CalledProcessError as exc:
        msg = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        raise SystemExit(f"gh command failed: {' '.join(cmd)}\n{msg}") from exc
    if not result.stdout.strip():
        return None
    return json.loads(result.stdout)


def first_jira_in_progress(
    jira: JIRA,
    issue_key: str,
    status_name: str,
) -> datetime | None:
    issue = jira.issue(issue_key, expand="changelog")
    changelog = getattr(issue, "changelog", None)
    if changelog is None:
        return None
    matches: list[datetime] = []
    for history in changelog.histories:
        for item in history.items:
            if item.field == "status" and item.toString == status_name:
                dt = parse_datetime(history.created)
                if dt:
                    matches.append(dt)
    return min(matches) if matches else None


def find_pull_request(github_repo: str, issue_key: str) -> dict[str, Any] | None:
    """Find the most recently created PR linked to the Jira issue key."""
    search_fields = "number,title,url,createdAt,isDraft,author"
    list_fields = "number,title,url,createdAt,isDraft,author,headRefName"
    prs: list[dict[str, Any]] = []

    for search_query in (f"{issue_key} in:title", issue_key):
        found = gh_json(
            [
                "search",
                "prs",
                search_query,
                "--repo",
                github_repo,
                "--json",
                search_fields,
                "--limit",
                "20",
            ]
        )
        if found:
            prs.extend(found)

    if not prs:
        listed = gh_json(
            [
                "pr",
                "list",
                "--repo",
                github_repo,
                "--state",
                "all",
                "--json",
                list_fields,
                "--limit",
                "50",
            ]
        )
        if listed:
            key_upper = issue_key.upper()
            prs = [
                p
                for p in listed
                if key_upper in (p.get("title") or "").upper()
                or key_upper in (p.get("headRefName") or "").upper()
            ]

    if not prs:
        return None

    # Deduplicate by PR number
    by_number: dict[int, dict[str, Any]] = {}
    for pr in prs:
        by_number[int(pr["number"])] = pr
    prs = list(by_number.values())
    prs_sorted = sorted(
        prs,
        key=lambda p: parse_datetime(p.get("createdAt")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return fetch_pr_details(github_repo, int(prs_sorted[0]["number"]))


def fetch_pr_details(github_repo: str, pr_number: int) -> dict[str, Any]:
    """Full PR fields (mergedAt, etc.) via gh pr view."""
    return gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            github_repo,
            "--json",
            "number,title,url,createdAt,mergedAt,isDraft,author,headRefName",
        ]
    )


def pr_timeline(github_repo: str, pr_number: int) -> list[dict[str, Any]]:
    owner, repo = github_repo.split("/", 1)
    data = gh_json(
        [
            "api",
            f"repos/{owner}/{repo}/issues/{pr_number}/timeline",
            "--paginate",
        ]
    )
    if data is None:
        return []
    return data if isinstance(data, list) else [data]


def pr_ready_for_review_at(
    pr: dict[str, Any],
    timeline: list[dict[str, Any]],
) -> datetime | None:
    """
    When the PR was open for review (not draft):
    - first ready_for_review timeline event if it was a draft PR, else
    - PR createdAt when opened as non-draft.
    """
    ready_events = [
        e for e in timeline if e.get("event") == "ready_for_review" and e.get("created_at")
    ]
    if ready_events:
        ready_events.sort(key=lambda e: e["created_at"])
        return parse_datetime(ready_events[0]["created_at"])

    if pr.get("isDraft") is True:
        return None

    return parse_datetime(pr.get("createdAt"))


def collect_metrics_for_issue(
    jira: JIRA,
    github_repo: str,
    issue_key: str,
    in_progress_status: str,
) -> IssueMetrics:
    jira_at = first_jira_in_progress(jira, issue_key, in_progress_status)
    pr = find_pull_request(github_repo, issue_key)

    pr_number: int | None = None
    pr_url: str | None = None
    pr_author: str | None = None
    pr_ready_at: datetime | None = None
    pr_merged_at: datetime | None = None

    if pr:
        pr_number = int(pr["number"])
        pr_url = pr.get("url")
        author = pr.get("author") or {}
        pr_author = author.get("login")
        timeline = pr_timeline(github_repo, pr_number)
        pr_ready_at = pr_ready_for_review_at(pr, timeline)
        pr_merged_at = parse_datetime(pr.get("mergedAt"))

    return IssueMetrics(
        jira_issue_key=issue_key,
        pr_number=pr_number,
        pr_url=pr_url,
        pr_author_login=pr_author,
        jira_in_progress_at=jira_at,
        pr_ready_for_review_at=pr_ready_at,
        pr_merged_at=pr_merged_at,
        minutes_jira_to_pr_ready=minutes_between(jira_at, pr_ready_at),
        minutes_pr_ready_to_merged=minutes_between(pr_ready_at, pr_merged_at),
        minutes_jira_to_merged=minutes_between(jira_at, pr_merged_at),
    )


def ensure_duckdb_table(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {DUCKDB_TABLE} (
            jira_issue_key VARCHAR PRIMARY KEY,
            pr_number INTEGER,
            pr_url VARCHAR,
            pr_author_login VARCHAR,
            jira_in_progress_at TIMESTAMPTZ,
            pr_ready_for_review_at TIMESTAMPTZ,
            pr_merged_at TIMESTAMPTZ,
            minutes_jira_to_pr_ready DOUBLE,
            minutes_pr_ready_to_merged DOUBLE,
            minutes_jira_to_merged DOUBLE,
            collected_at TIMESTAMPTZ DEFAULT current_timestamp
        )
        """
    )


def save_metrics(conn: duckdb.DuckDBPyConnection, metrics: IssueMetrics) -> None:
    conn.execute(
        f"""
        INSERT OR REPLACE INTO {DUCKDB_TABLE} (
            jira_issue_key,
            pr_number,
            pr_url,
            pr_author_login,
            jira_in_progress_at,
            pr_ready_for_review_at,
            pr_merged_at,
            minutes_jira_to_pr_ready,
            minutes_pr_ready_to_merged,
            minutes_jira_to_merged,
            collected_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, current_timestamp)
        """,
        [
            metrics.jira_issue_key,
            metrics.pr_number,
            metrics.pr_url,
            metrics.pr_author_login,
            metrics.jira_in_progress_at,
            metrics.pr_ready_for_review_at,
            metrics.pr_merged_at,
            metrics.minutes_jira_to_pr_ready,
            metrics.minutes_pr_ready_to_merged,
            metrics.minutes_jira_to_merged,
        ],
    )


def print_metrics(metrics: IssueMetrics) -> None:
    def fmt_dt(dt: datetime | None) -> str:
        return dt.isoformat() if dt else "—"

    print(f"\n{metrics.jira_issue_key}")
    print(f"  PR:              #{metrics.pr_number or '—'} by {metrics.pr_author_login or '—'}")
    if metrics.pr_url:
        print(f"  PR URL:          {metrics.pr_url}")
    print(f"  1. Jira In Progress:     {fmt_dt(metrics.jira_in_progress_at)}")
    print(f"  2. PR ready for review:  {fmt_dt(metrics.pr_ready_for_review_at)}")
    print(f"  3. PR merged:              {fmt_dt(metrics.pr_merged_at)}")
    print(f"  Minutes 1 → 2:  {metrics.minutes_jira_to_pr_ready if metrics.minutes_jira_to_pr_ready is not None else '—'}")
    print(f"  Minutes 2 → 3:  {metrics.minutes_pr_ready_to_merged if metrics.minutes_pr_ready_to_merged is not None else '—'}")
    print(f"  Minutes 1 → 3:  {metrics.minutes_jira_to_merged if metrics.minutes_jira_to_merged is not None else '—'}")


# --- Status history (original behavior) ---


def status_changes_for_issue(issue) -> list[StatusChange]:
    changes: list[StatusChange] = []
    changelog = getattr(issue, "changelog", None)
    if changelog is None:
        return changes

    for history in changelog.histories:
        author = getattr(history.author, "displayName", None) or str(history.author)
        for item in history.items:
            if item.field != "status":
                continue
            changes.append(
                StatusChange(
                    issue_key=issue.key,
                    at=str(history.created),
                    from_status=item.fromString,
                    to_status=item.toString,
                    author=author,
                )
            )
    return changes


def fetch_issue_keys(
    jira: JIRA,
    project: str,
    max_issues: int,
    issue_keys: list[str] | None,
) -> list[str]:
    if issue_keys:
        return issue_keys

    jql = f'project = "{project}" ORDER BY updated DESC'
    issues = jira.search_issues(jql, maxResults=max_issues, fields="key")
    return [issue.key for issue in issues]


def fetch_changes(jira: JIRA, keys: list[str]) -> list[StatusChange]:
    all_changes: list[StatusChange] = []
    for key in keys:
        issue = jira.issue(key, expand="changelog")
        all_changes.extend(status_changes_for_issue(issue))
    return sorted(all_changes, key=lambda c: (c.issue_key, c.at))


def print_changes(changes: list[StatusChange]) -> None:
    if not changes:
        print("No status transitions found.")
        return

    col_widths = {
        "issue": max(len(c.issue_key) for c in changes),
        "at": max(len(c.at) for c in changes),
        "from": max(len(c.from_status or "") for c in changes),
        "to": max(len(c.to_status or "") for c in changes),
        "author": max(len(c.author) for c in changes),
    }
    header = (
        f"{'ISSUE':<{col_widths['issue']}}  "
        f"{'WHEN':<{col_widths['at']}}  "
        f"{'FROM':<{col_widths['from']}}  "
        f"{'TO':<{col_widths['to']}}  "
        f"AUTHOR"
    )
    print(header)
    print("-" * len(header))
    for c in changes:
        print(
            f"{c.issue_key:<{col_widths['issue']}}  "
            f"{c.at:<{col_widths['at']}}  "
            f"{(c.from_status or ''):<{col_widths['from']}}  "
            f"{(c.to_status or ''):<{col_widths['to']}}  "
            f"{c.author}"
        )


def cmd_history(args: argparse.Namespace) -> int:
    site = args.site or env("JIRA_SITE")
    project = args.project or env("JIRA_PROJECT")
    email = env("JIRA_EMAIL")
    token = env("JIRA_API_TOKEN")

    jira = connect_jira(site, email, token)
    keys = fetch_issue_keys(jira, project, args.max_issues, args.issues)
    if not keys:
        print(f"No issues found for project {project}.", file=sys.stderr)
        return 1

    print_changes(fetch_changes(jira, keys))
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    ensure_gh_authenticated()
    ensure_jira_config()

    site = args.site or env("JIRA_SITE")
    project = args.project or env("JIRA_PROJECT")
    email = env("JIRA_EMAIL")
    token = env("JIRA_API_TOKEN")
    in_progress_status = env_optional("JIRA_IN_PROGRESS_STATUS", "In Progress") or "In Progress"

    github_repo = args.github_repo or env_optional("GITHUB_REPO") or github_repo_from_remote()
    if not github_repo:
        raise SystemExit(
            "Set GITHUB_REPO (owner/repo) in .env or pass --github-repo, "
            "or run from a git repo with a GitHub origin."
        )

    db_path = Path(args.db or env_optional("DUCKDB_PATH", "metrics.duckdb"))
    if not db_path.is_absolute():
        db_path = REPO_ROOT / db_path

    jira = connect_jira(site, email, token)
    keys = fetch_issue_keys(jira, project, args.max_issues, args.issues)
    if not keys:
        print(f"No issues found for project {project}.", file=sys.stderr)
        return 1

    conn = duckdb.connect(str(db_path))
    ensure_duckdb_table(conn)

    print(f"GitHub repo: {github_repo}")
    print(f"DuckDB:      {db_path}")

    for key in keys:
        metrics = collect_metrics_for_issue(jira, github_repo, key, in_progress_status)
        save_metrics(conn, metrics)
        print_metrics(metrics)

    conn.close()
    print(f"\nSaved {len(keys)} row(s) to table '{DUCKDB_TABLE}'.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Jira status history and DORA PR timing metrics.",
    )
    def add_shared_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--site", default=os.getenv("JIRA_SITE"), help="Jira site URL")
        p.add_argument("--project", default=os.getenv("JIRA_PROJECT"), help="Jira project key")
        p.add_argument(
            "--max-issues",
            type=int,
            default=int(os.getenv("JIRA_MAX_ISSUES", "25")),
            help="Max issues when scanning project",
        )
        p.add_argument(
            "--issue",
            action="append",
            dest="issues",
            metavar="KEY",
            help="Specific issue key (repeatable); skips project scan",
        )
        p.add_argument(
            "--github-repo",
            default=None,
            help="owner/repo (default: GITHUB_REPO or git origin)",
        )
        p.add_argument(
            "--db",
            default=None,
            help="DuckDB file path (default: DUCKDB_PATH or metrics.duckdb)",
        )

    add_shared_args(parser)

    sub = parser.add_subparsers(dest="command")

    history = sub.add_parser("history", help="Print status changelog transitions")
    add_shared_args(history)
    history.set_defaults(func=cmd_history)

    collect = sub.add_parser(
        "collect",
        help="Collect Jira + GitHub PR timestamps and save to DuckDB (default)",
    )
    add_shared_args(collect)
    collect.set_defaults(func=cmd_collect)

    args = parser.parse_args()
    if args.command is None:
        args.command = "collect"
        args.func = cmd_collect
    return args


def main() -> int:
    args = parse_args()
    try:
        return args.func(args)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
