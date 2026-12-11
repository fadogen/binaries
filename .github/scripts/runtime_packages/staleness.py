"""Report the PHP dependencies older than the release Homebrew ships.

The report never blocks publication: SPC pins some dependencies on purpose,
and a stale pin must not hold back PHP's own security releases.
"""

import re

from native_packages.homebrew import Unavailable
from native_packages.lifecycle import IssueTracker

from .php import version_key

LABEL = "stale-dependency"
# A download SPC locks without a version still names its release in its file.
FILE_VERSION = re.compile(r"[^/]*?[-_]v?([0-9]+(?:\.[0-9]+)+)\.(?:tar\.[a-z0-9]+|tgz|zip)")
# The catalogues of compiled packages, and how a report names their builds.
CATALOGUE = re.compile(r"metadata-(php|frankenphp)-([a-z]+-[a-z0-9_]+)\.json")
NAMES = {"php": "PHP", "frankenphp": "FrankenPHP"}


def tracker(repository):
    return IssueTracker(
        repository,
        label=LABEL,
        description="A PHP dependency older than the release Homebrew ships",
        color="fbca04",
    )


def published_version(entry):
    version = entry.get("version")
    if isinstance(version, str):
        return version
    match = FILE_VERSION.fullmatch(entry.get("url", "").rsplit("/", 1)[-1])
    return match[1] if match else None


def published_versions(catalogues):
    """The oldest version of each artifact a published compiled package lists, and where it ships."""
    found = {}
    for name, catalogue in sorted(catalogues.items()):
        match = CATALOGUE.fullmatch(name)
        if match is None:
            raise ValueError(f"Not a catalogue of compiled packages: {name}")
        service, target = match.groups()
        for major, record in sorted(catalogue.items()):
            for entry in record.get("sources", []) if isinstance(record, dict) else []:
                version = published_version(entry)
                if version is None or version_key(version) is None:
                    continue
                place = f"{NAMES[service]} {major} {target}"
                current = found.get(entry["name"])
                if current is None or version_key(version) < version_key(current["version"]):
                    found[entry["name"]] = {"version": version, "targets": [place]}
                elif version_key(version) == version_key(current["version"]):
                    current["targets"].append(place)
    return found


def newest(api, formula):
    """The newest stable release of a formula and its versioned siblings, disabled ones aside."""
    best = None
    for name in [formula, *api.get(formula).get("versioned_formulae", [])]:
        try:
            document = api.get(name)
        except Unavailable:
            continue
        version = (document.get("versions") or {}).get("stable")
        if document.get("disabled") or not isinstance(version, str) or version_key(version) is None:
            continue
        if best is None or version_key(version) > version_key(best):
            best = version
    if best is None:
        raise Unavailable(f"Homebrew ships no stable release of {formula}")
    return best


def stale_dependencies(catalogues, formulae, api):
    """The mapped dependencies behind Homebrew, and the mappings Homebrew no longer resolves.

    A mapping that resolves to no formula or no stable release is set aside, so
    that it cannot hold back the report of the other dependencies.
    """
    rows, unresolved = [], {}
    for artifact, published in sorted(published_versions(catalogues).items()):
        if artifact not in formulae:
            continue
        try:
            latest = newest(api, formulae[artifact])
        except Unavailable as error:
            unresolved[artifact] = str(error)
            continue
        if version_key(published["version"]) < version_key(latest):
            rows.append(
                {
                    "artifact": artifact,
                    "version": published["version"],
                    "formula": formulae[artifact],
                    "homebrew": latest,
                    "targets": sorted(published["targets"]),
                }
            )
    return rows, unresolved


def issue_title(row):
    return f"Stale PHP dependency: {row['artifact']} {row['version']}, Homebrew ships {row['homebrew']}"


def issue_body(row):
    return "\n\n".join(
        [
            f"The packages {', '.join(row['targets'])} are built from {row['artifact']} "
            f"{row['version']}, while Homebrew's `{row['formula']}` ships {row['homebrew']}.",
            "static-php-cli chooses this version: its recipe pins it, or its pattern misses the newer "
            "release. Publication is not blocked, so PHP's own releases keep shipping.",
            "Check whether a newer static-php-cli release resolves it, then raise `spc.version` in "
            "`.github/config/php.json`. Until one does, `spc.fixes.sources` there can pin the newer "
            "release. If the gap is intended, close this issue: it is opened once for each pair of "
            "versions.",
        ]
    )


def report_stale(rows, issues):
    """Open one issue per stale dependency and version pair that never had one, open or closed."""
    if not rows:
        return []
    issues.ensure_label()
    existing = issues.titles()
    opened = []
    for row in rows:
        title = issue_title(row)
        if title not in existing:
            issues.open(title, issue_body(row))
            opened.append(title)
    return opened
