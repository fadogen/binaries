"""A PHP branch carries each PECL extension once a stable release supports it."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from runtime_packages.php import (
    build_arguments,
    declared_php_range,
    extension_releases,
    incompatible_releases,
    release_arguments,
    resolved_package,
    shipped_branches,
    supports_branch,
    windows_dlls,
    withheld_extensions,
)


def package_xml(php):
    return f"""<?xml version="1.0" encoding="ISO-8859-1"?>
<package version="2.0" xmlns="http://pear.php.net/dtd/package-2.0">
 <name>xdebug</name>
 <dependencies>
  <required>
   <php>{php}</php>
   <pearinstaller><min>1.9.1</min></pearinstaller>
  </required>
 </dependencies>
</package>
""".encode("iso-8859-1")


def windows_release(version, abi):
    return {
        "version": version,
        f"nts-{abi}-x64": {
            "mtime": "2026-11-20T00:00:00+00:00",
            "zip": {"path": f"php-{version}-nts-Win32-{abi}-x64.zip", "sha256": "a" * 64},
        },
    }


WINDOWS = {
    "8.4": windows_release("8.4.28", "vs17"),
    "8.5": windows_release("8.5.13", "vs17"),
    "8.6": windows_release("8.6.0", "vs18"),
}


class DeclaredSupportTests(unittest.TestCase):
    def test_the_package_xml_range_bounds_the_supported_branches(self):
        bounded = declared_php_range(package_xml("<min>8.0.0</min><max>8.5.99</max>"))
        self.assertEqual(bounded, ((8, 0, 0), (8, 5, 99)))
        self.assertTrue(supports_branch(bounded, "8.0"))
        self.assertTrue(supports_branch(bounded, "8.5"))
        self.assertFalse(supports_branch(bounded, "8.6"))
        self.assertFalse(supports_branch(declared_php_range(package_xml("<min>8.1.0</min>")), "8.0"))

    def test_a_release_without_a_maximum_supports_every_later_branch(self):
        unbounded = declared_php_range(package_xml("<min>7.4.0</min>"))
        self.assertEqual(unbounded, ((7, 4, 0), None))
        self.assertTrue(supports_branch(unbounded, "8.6"))

    def test_a_release_without_a_php_requirement_is_refused(self):
        for php in ["", "<max>8.5.99</max>", "<min>8.x</min>"]:
            with self.subTest(php=php), self.assertRaises(ValueError):
                declared_php_range(package_xml(php))


class ShippedBranchTests(unittest.TestCase):
    def test_only_branches_newer_than_every_shipped_one_may_lack_the_extension(self):
        self.assertEqual(shipped_branches("Redis", {"8.4": True, "8.5": True, "8.6": False}), ["8.4", "8.5"])
        self.assertEqual(shipped_branches("Xdebug", {}), [])
        with self.assertRaisesRegex(ValueError, "Redis is missing for PHP 8.4"):
            shipped_branches("Redis", {"8.4": False, "8.5": True, "8.6": False})

    def test_a_release_available_for_no_branch_fails_the_plan(self):
        with self.assertRaisesRegex(ValueError, "Redis is available for no supported PHP branch"):
            shipped_branches("Redis", {"8.4": False, "8.5": False})

    def test_each_branch_carries_the_dlls_published_for_its_abi(self):
        available = {
            "https://xdebug.org/files/php_xdebug-3.5.3-8.4-nts-vs17-x86_64.dll",
            "https://xdebug.org/files/php_xdebug-3.5.3-8.5-nts-vs17-x86_64.dll",
            "https://downloads.php.net/~windows/pecl/releases/redis/6.3.0/php_redis-6.3.0-8.4-nts-vs17-x64.zip",
            "https://downloads.php.net/~windows/pecl/releases/redis/6.3.0/php_redis-6.3.0-8.5-nts-vs17-x64.zip",
        }
        probed = []

        def published(url):
            probed.append(url)
            return url in available

        with patch("runtime_packages.php.published", published):
            dlls = windows_dlls(
                WINDOWS,
                ["8.4", "8.5", "8.6"],
                {"xdebug": ("3.5.3", ["8.4", "8.5"]), "redis": ("6.3.0", ["8.4", "8.5", "8.6"])},
            )
        self.assertEqual(list(dlls["8.5"]), ["xdebug", "redis"])
        self.assertEqual(dlls["8.5"]["redis"][0], "6.3.0")
        self.assertEqual(dlls["8.6"], {})
        # Xdebug is not probed on a branch its release does not declare.
        self.assertNotIn("https://xdebug.org/files/php_xdebug-3.5.3-8.6-nts-vs18-x86_64.dll", probed)
        self.assertIn(
            "https://downloads.php.net/~windows/pecl/releases/redis/6.3.0/php_redis-6.3.0-8.6-nts-vs18-x64.zip",
            probed,
        )


def php_config(incompatible):
    return {
        "supported": ["8.4", "8.5", "8.6"],
        "extensions": ["curl", "igbinary", "redis"],
        "incompatible": incompatible,
    }


INCOMPATIBLE = {"igbinary": "3.2.17RC1", "redis": "6.3.0"}
PACKAGE = {
    "service": "php",
    "extensions": ["curl", "igbinary", "redis"],
    "incompatible": INCOMPATIBLE,
    "components": [],
}
SOURCES = [{"name": "curl", "kind": "source", "version": "8.17.0", "sha256": "d" * 64}]


class IncompatibleReleaseTests(unittest.TestCase):
    def test_a_branch_carries_the_releases_recorded_against_it(self):
        config = php_config({"8.6": {"redis": "6.3.0", "igbinary": "3.2.17RC1"}})
        self.assertEqual(incompatible_releases(config, "8.6"), INCOMPATIBLE)
        self.assertEqual(list(incompatible_releases(config, "8.6")), ["igbinary", "redis"])
        self.assertEqual(incompatible_releases(config, "8.5"), {})

    def test_a_record_the_plan_cannot_honour_fails_it(self):
        for incompatible, message in [
            ({"8.3": {"redis": "6.3.0"}}, "unsupported PHP 8.3"),
            ({"8.6": {"apcu": "5.1.24"}}, "apcu, which no build compiles"),
            ({"8.5": {"redis": "6.3.0"}}, "redis is missing for PHP 8.5"),
            ({major: {"redis": "6.3.0"} for major in ["8.4", "8.5", "8.6"]}, "no supported PHP branch"),
            ({"8.6": {"redis": ""}}, "no release for the incompatible redis"),
        ]:
            with self.subTest(incompatible=incompatible), self.assertRaisesRegex(ValueError, message):
                incompatible_releases(php_config(incompatible), "8.6")


class WithheldExtensionTests(unittest.TestCase):
    def test_an_extension_leaves_the_build_until_its_next_release(self):
        releases = {"igbinary": "3.2.17", "redis": "6.3.0"}
        self.assertEqual(withheld_extensions(INCOMPATIBLE, releases), {"redis": "6.3.0"})
        self.assertEqual(withheld_extensions({}, {}), {})

    def test_the_prepared_package_names_and_drops_what_it_withholds(self):
        resolved = resolved_package(PACKAGE, SOURCES, {"redis": "6.3.0"})
        self.assertEqual(resolved["extensions"], ["curl", "igbinary"])
        self.assertEqual(resolved["withheld"], {"redis": "6.3.0"})
        self.assertNotEqual(resolved["deps"], resolved_package(PACKAGE, SOURCES, {})["deps"])

    def test_only_a_recorded_release_may_be_withheld(self):
        for withheld in [None, {"curl": "8.17.0"}, {"redis": "6.3.1"}]:
            with self.subTest(withheld=withheld), self.assertRaises(ValueError):
                resolved_package(PACKAGE, SOURCES, withheld)

    def test_releases_come_from_a_download_of_the_recorded_extensions_alone(self):
        self.assertEqual(
            release_arguments("/test/spc", ["igbinary", "redis"]),
            ["/test/spc", "download", "ext-igbinary,ext-redis", "--source-only", "--no-alt", "--retry=2"],
        )
        calls = []

        def download(arguments, workspace, env):
            calls.append((arguments, env))
            lock = {
                "ext-igbinary": {"source": {"lock_type": "source", "version": "3.2.17"}},
                "ext-redis": {"source": {"lock_type": "source", "version": "6.3.0"}},
            }
            Path(env["DOWNLOAD_PATH"]).mkdir()
            Path(env["DOWNLOAD_PATH"], ".cache.json").write_text(json.dumps(lock))

        with tempfile.TemporaryDirectory() as workspace, patch("runtime_packages.php.spc_download", download):
            stale = Path(workspace, "releases")
            stale.mkdir()
            Path(stale, "redis-6.2.0.tgz").write_text("")
            releases = extension_releases("/test/spc", ["igbinary", "redis"], workspace, {"PATH": "/bin"})
            self.assertEqual(releases, {"igbinary": "3.2.17", "redis": "6.3.0"})
            self.assertEqual(
                calls[0][1]["DOWNLOAD_PATH"], os.path.join(os.path.realpath(workspace), "releases")
            )
            self.assertFalse(Path(stale, "redis-6.2.0.tgz").exists())
            with self.assertRaisesRegex(ValueError, "no release of ext-apcu"):
                extension_releases("/test/spc", ["apcu"], workspace, {})
        self.assertEqual(extension_releases("/test/spc", [], "/nowhere", {}), {})


class SharedExtensionTests(unittest.TestCase):
    def test_a_build_without_shared_extensions_requests_none(self):
        arguments = build_arguments(
            "/test/spc", {"service": "php", "extensions": ["curl"], "shared_extensions": []}
        )
        self.assertFalse(any(argument.startswith("--build-shared") for argument in arguments))


if __name__ == "__main__":
    unittest.main()
