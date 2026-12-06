"""Date the end of upstream support of each configured major and report retirements once."""

import json
import re
import subprocess
from copy import deepcopy
from datetime import date

from .homebrew import end_of_life

LABEL = "end-of-life"


def maintained(service, major, formula):
    """A major Homebrew still maintains, with the support end it announces, if any."""
    ends = end_of_life(formula)
    return {
        "service": service,
        "major": major,
        "formula": formula["name"],
        "endOfLife": ends.isoformat() if ends else None,
        "retired": False,
        "reason": None,
    }


def published_ends(metadata, service, major):
    """Support ends already published for the major, on any platform catalogue."""
    ends = []
    for catalogue in metadata.values():
        versions = catalogue.get(service, {}) if isinstance(catalogue, dict) else {}
        entry = versions.get(major) if isinstance(versions, dict) else None
        if isinstance(entry, dict) and entry.get("endOfLife"):
            ends.append(date.fromisoformat(entry["endOfLife"]))
    return ends


def retired(error, metadata, today):
    """A major Homebrew stopped maintaining, ended on the earliest date known.

    Homebrew's own date comes first. A formula already removed from Homebrew
    keeps the date its archives were published with, and a retirement nobody
    dated ends on the day it is observed. Never later than today.
    """
    ends = [today, *published_ends(metadata, error.service, error.major)]
    if error.end_of_life:
        ends.append(error.end_of_life)
    return {
        "service": error.service,
        "major": error.major,
        "formula": error.formula,
        "endOfLife": min(ends).isoformat(),
        "retired": True,
        "reason": error.reason,
    }


def apply_lifecycle(metadata, lifecycle):
    """Stamp every published entry of a planned major with its support end.

    Entries of majors outside the plan, such as a run filtered by service,
    keep the date they were published with.
    """
    ends = {(row["service"], row["major"]): row["endOfLife"] for row in lifecycle}
    stamped = deepcopy(metadata)
    for catalogue in stamped.values():
        for service, versions in catalogue.items():
            for major, entry in versions.items():
                if (service, major) in ends:
                    entry["endOfLife"] = ends[(service, major)]
    return stamped


def issue_title(row):
    return f"End of life: {row['service']}@{row['major']}"


def issue_body(row):
    service, major = row["service"], row["major"]
    if row["formula"]:
        cause = f"Its last formula, `{row['formula']}`, is disabled"
        cause += f", for the reason `{row['reason']}`." if row["reason"] else "."
    else:
        cause = "Homebrew removed its formula and maintains a newer major."
    return "\n\n".join(
        [
            f"Homebrew no longer maintains {service} {major}. {cause}",
            "The daily packaging run stopped rebuilding this major and does not report it as a failure. "
            "Every archive already published stays served, frozen at its last version, and its "
            f'catalogue entry carries `"endOfLife": "{row["endOfLife"]}"`. Fadogen reads that date: '
            "it no longer offers the major for a new installation, marks existing installations as "
            "end of life, and can still install it for a project whose data needs that major.",
            f'Nothing else is required. To withdraw the archives, remove `"{major}"` from `{service}` '
            "in `.github/config/services.json`: the next run deletes them. This issue is opened once "
            "and closing it does not bring it back.",
        ]
    )


class IssueTracker:
    """GitHub issues of the repository, reached through the runner's `gh api`."""

    def __init__(self, repository):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
            raise ValueError(f"Invalid repository: {repository}")
        self.repository = repository

    def invoke(self, arguments):
        return subprocess.run(["gh", "api", *arguments], capture_output=True, text=True)

    def call(self, arguments):
        result = self.invoke(arguments)
        if result.returncode:
            raise RuntimeError(f"GitHub API call failed: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def ensure_label(self):
        result = self.invoke([f"repos/{self.repository}/labels/{LABEL}"])
        if not result.returncode:
            return
        if "HTTP 404" not in result.stderr:
            raise RuntimeError(f"Cannot read the {LABEL} label: {result.stderr.strip()}")
        self.call(
            [
                "--method",
                "POST",
                f"repos/{self.repository}/labels",
                "-f",
                f"name={LABEL}",
                "-f",
                "color=b60205",
                "-f",
                "description=A configured major that upstream no longer maintains",
            ]
        )

    def titles(self):
        """Titles of every labelled issue, closed ones included, page by page."""
        titles, page = set(), 1
        while True:
            issues = self.call(
                [f"repos/{self.repository}/issues?labels={LABEL}&state=all&per_page=100&page={page}"]
            )
            if not isinstance(issues, list) or not all(
                isinstance(issue, dict) and isinstance(issue.get("title"), str) for issue in issues
            ):
                raise ValueError("Invalid issue listing response")
            titles.update(issue["title"] for issue in issues)
            if len(issues) < 100:
                return titles
            page += 1

    def open(self, title, body):
        self.call(
            [
                "--method",
                "POST",
                f"repos/{self.repository}/issues",
                "-f",
                f"title={title}",
                "-f",
                f"body={body}",
                "-f",
                f"labels[]={LABEL}",
            ]
        )


def report_retired(lifecycle, tracker):
    """Open one issue per retired major that never had one, open or closed."""
    rows = [row for row in lifecycle if row["retired"]]
    if not rows:
        return []
    tracker.ensure_label()
    existing = tracker.titles()
    opened = []
    for row in rows:
        title = issue_title(row)
        if title not in existing:
            tracker.open(title, issue_body(row))
            opened.append(title)
    return opened
