"""PHP dependencies older than Homebrew's release are reported once, never blocking publication."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.homebrew import FormulaAPI, Unavailable
from runtime_packages.staleness import (
    LABEL,
    issue_title,
    newest,
    published_versions,
    report_stale,
    stale_dependencies,
    tracker,
)
from test_lifecycle import FakeTracker

MIRROR = "https://binaries.fadogen.app/sources/" + "a" * 64


def formula(name, version, *, siblings=(), disabled=False):
    return {
        "name": name,
        "versions": {"stable": version},
        "versioned_formulae": list(siblings),
        "disabled": disabled,
    }


API = FormulaAPI(
    documents={
        "icu4c@79": formula("icu4c@79", "79.1", siblings=["icu4c@80", "icu4c@78", "icu4c@77"]),
        "icu4c@80": formula("icu4c@80", "80.1", disabled=True),
        "icu4c@78": formula("icu4c@78", "78.3"),
        "icu4c@77": formula("icu4c@77", "77.1"),
        "unixodbc": formula("unixodbc", "2.3.14"),
        "curl": formula("curl", "8.23.0"),
    }
)
CATALOGUES = {
    "metadata-php-linux-x86_64.json": {
        "8.4": {
            "sources": [
                {"name": "icu", "version": "release-77-1", "url": MIRROR + "/icu4c-77_1-src.tgz"},
                {"name": "curl", "version": "curl-8_23_0", "url": MIRROR + "/curl-8.23.0.tar.xz"},
                {"name": "unixodbc", "url": MIRROR + "/unixODBC-2.3.12.tar.gz"},
                {"name": "sqlite", "url": MIRROR + "/sqlite-autoconf-3450200.tar.gz"},
            ]
        },
        "8.5": {"sources": [{"name": "icu", "version": "release-78-2", "url": MIRROR + "/icu.tgz"}]},
    },
    "metadata-php-darwin-arm64.json": {
        "8.4": {"sources": [{"name": "icu", "version": "release-77-1", "url": MIRROR + "/icu.tgz"}]},
    },
}


class StalenessTests(unittest.TestCase):
    def test_the_oldest_published_version_is_kept_with_every_target_shipping_it(self):
        found = published_versions(CATALOGUES)
        self.assertEqual(
            found["icu"],
            {"version": "release-77-1", "targets": ["PHP 8.4 darwin-arm64", "PHP 8.4 linux-x86_64"]},
        )
        self.assertEqual(found["unixodbc"]["version"], "2.3.12")
        self.assertNotIn("sqlite", found)

    def test_homebrew_newest_release_spans_versioned_formulae_but_not_disabled_ones(self):
        self.assertEqual(newest(API, "icu4c@79"), "79.1")
        with self.assertRaises(Unavailable):
            newest(API, "icu4c")

    def test_only_mapped_dependencies_behind_homebrew_are_reported(self):
        rows, unresolved = stale_dependencies(
            CATALOGUES, {"icu": "icu4c@79", "unixodbc": "unixodbc", "curl": "curl"}, API
        )
        self.assertEqual(
            [(row["artifact"], row["version"], row["homebrew"]) for row in rows],
            [("icu", "release-77-1", "79.1"), ("unixodbc", "2.3.12", "2.3.14")],
        )
        self.assertEqual(unresolved, {})

    def test_a_mapping_homebrew_no_longer_resolves_does_not_hide_the_others(self):
        rows, unresolved = stale_dependencies(CATALOGUES, {"icu": "icu4c", "unixodbc": "unixodbc"}, API)
        self.assertEqual([row["artifact"] for row in rows], ["unixodbc"])
        self.assertEqual(list(unresolved), ["icu"])
        self.assertIn("icu4c", unresolved["icu"])

    def test_each_pair_of_versions_opens_one_issue_even_once_closed(self):
        rows, _ = stale_dependencies(CATALOGUES, {"icu": "icu4c@79", "unixodbc": "unixodbc"}, API)
        issues = FakeTracker([issue_title(rows[0])])
        self.assertEqual(report_stale(rows, issues), [issue_title(rows[1])])
        self.assertEqual(
            issues.issues[-1]["title"], "Stale PHP dependency: unixodbc 2.3.12, Homebrew ships 2.3.14"
        )
        self.assertIn("PHP 8.4 linux-x86_64", issues.issues[-1]["body"])
        self.assertEqual(report_stale([], FakeTracker()), [])

    def test_the_report_uses_its_own_label(self):
        issues = tracker("fouteox/fadogen-binaries")
        self.assertEqual(issues.labelled, LABEL)


if __name__ == "__main__":
    unittest.main()
