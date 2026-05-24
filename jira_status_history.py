#!/usr/bin/env python3
"""Print status transition timestamps from Jira issue changelogs."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from jira import JIRA

REPO_ROOT = Path(__file__).resolve().parent
load_dotenv(REPO_ROOT / ".env", override=True)


@dataclass(frozen=True)
class StatusChange:
    issue_key: str
    at: str
    from_status: str | None
    to_status: str | None
    author: str


def env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if value is None or value.strip() == "":
        raise SystemExit(f"Missing required environment variable: {name}")
    return value.strip()


def connect(site: str, email: str, token: str) -> JIRA:
    return JIRA(server=site.rstrip("/"), basic_auth=(email, token))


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


def fetch_changes(
    jira: JIRA,
    keys: list[str],
) -> list[StatusChange]:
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="List Jira status changes (from issue changelog)."
    )
    parser.add_argument(
        "--site",
        default=os.getenv("JIRA_SITE"),
        help="Jira Cloud site URL (default: JIRA_SITE from .env)",
    )
    parser.add_argument(
        "--project",
        default=os.getenv("JIRA_PROJECT"),
        help="Project key to scan (default: JIRA_PROJECT from .env)",
    )
    parser.add_argument(
        "--max-issues",
        type=int,
        default=int(os.getenv("JIRA_MAX_ISSUES", "25")),
        help="Max issues when scanning project (default: JIRA_MAX_ISSUES)",
    )
    parser.add_argument(
        "--issue",
        action="append",
        dest="issues",
        metavar="KEY",
        help="Specific issue key(s), e.g. PROJ-1 (skips project scan)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        site = args.site or env("JIRA_SITE")
        project = args.project or env("JIRA_PROJECT")
        email = env("JIRA_EMAIL")
        token = env("JIRA_API_TOKEN")
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1

    jira = connect(site, email, token)
    keys = fetch_issue_keys(jira, project, args.max_issues, args.issues)
    if not keys:
        print(f"No issues found for project {project}.", file=sys.stderr)
        return 1

    changes = fetch_changes(jira, keys)
    print_changes(changes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
