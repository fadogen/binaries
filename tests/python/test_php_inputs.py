"""PHP builds must observe all source inputs and keep their exact planned release."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import write_json
from runtime_packages.php import (
    SPC_PATCH,
    build_arguments,
    check_pinned_sources,
    download_arguments,
    download_environment,
    source_snapshot,
    supported_branches,
)

# Stands in for the SPC globals the patch script uses, so it runs without SPC.
SPC_HARNESS = """<?php
namespace SPC\\store { class FileSystem { public static function removeDir($d) {
    foreach (new \\RecursiveIteratorIterator(new \\RecursiveDirectoryIterator($d,
        \\FilesystemIterator::SKIP_DOTS), \\RecursiveIteratorIterator::CHILD_FIRST) as $f) {
        $f->isDir() ? rmdir($f) : unlink($f);
    }
    return rmdir($d);
} } }
namespace {
    const SOURCE_PATH = __DIR__;
    function patch_point() { return $GLOBALS['argv'][1]; }
    function logger() { return new class { public function info($m) {} }; }
    require $GLOBALS['argv'][2];
}
"""


class PhpInputTests(unittest.TestCase):
    def test_php_download_uses_full_version_and_official_pinned_source(self):
        package = {
            "version": "8.5.10",
            "extensions": ["curl"],
            "shared_extensions": ["xdebug"],
            "components": [
                {"name": "php-src", "url": "https://www.php.net/distributions/php-8.5.10.tar.xz"},
                {"name": "xdebug", "url": "https://xdebug.org/files/xdebug-3.5.3.tgz"},
                {"name": "spc", "url": "https://github.com/crazywhalecc/static-php-cli/releases/spc.tar.gz"},
            ],
        }
        arguments = download_arguments("/test/spc", package)
        self.assertIn("--with-php=8.5.10", arguments)
        self.assertIn("--custom-url=php-src:https://www.php.net/distributions/php-8.5.10.tar.xz", arguments)
        self.assertIn("--custom-url=xdebug:https://xdebug.org/files/xdebug-3.5.3.tgz", arguments)
        self.assertEqual(sum(argument.startswith("--custom-url=") for argument in arguments), 2)
        self.assertIn("--ignore-cache-sources", arguments)
        self.assertIn("--prefer-pre-built", arguments)
        self.assertIn("--without-suggestions", arguments)
        self.assertIn("--shallow-clone", arguments)

    def test_php_download_never_falls_back_to_alternative_sources(self):
        package = {"version": "8.4.28", "extensions": ["iconv"], "shared_extensions": [], "components": []}
        self.assertIn("--no-alt", download_arguments("/test/spc", package))

    def test_php_build_runs_the_imap_patch_inside_spc(self):
        package = {"extensions": ["imap", "curl"], "shared_extensions": ["xdebug"]}
        arguments = build_arguments("/test/spc", package)
        self.assertEqual(arguments[:3], ["/test/spc", "build", "imap,curl"])
        self.assertIn(f"--with-added-patch={SPC_PATCH.resolve()}", arguments)
        self.assertTrue(SPC_PATCH.is_file())

    @unittest.skipUnless(shutil.which("php"), "PHP CLI unavailable")
    def test_imap_patch_removes_only_a_stub_left_by_php_84(self):
        def run(point, files):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name in files:
                    (root / "php-src/ext/imap" / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / "php-src/ext/imap" / name).write_text("")
                (root / "harness.php").write_text(SPC_HARNESS)
                subprocess.run(["php", root / "harness.php", point, SPC_PATCH], check=True)
                return (root / "php-src/ext/imap").is_dir()

        stub = ["tests/oom_imap_mime_header_decode.phpt"]
        self.assertFalse(run("before-exts-extract", stub))
        self.assertTrue(run("after-php-extract", stub))
        self.assertTrue(run("before-exts-extract", ["config.m4", "php_imap.c"]))

    def test_spc_downloads_give_up_on_unreachable_hosts_before_the_step_timeout(self):
        with tempfile.TemporaryDirectory() as configuration:
            environment = download_environment({"os": "linux"}, configuration)
            self.assertEqual(environment["CURL_HOME"], configuration)
            self.assertEqual(environment["SPC_LIBC"], "glibc")
            self.assertEqual((Path(configuration) / ".curlrc").read_text(), "connect-timeout = 20\n")

    def test_downloaded_pinned_sources_must_match_their_planned_bytes(self):
        package = {
            "components": [
                {"name": "php-src", "sha256": "a" * 64},
                {"name": "xdebug", "sha256": "b" * 64},
                {"name": "spc", "sha256": "c" * 64},
            ]
        }
        planned = [
            {"name": "php-src", "sha256": "a" * 64},
            {"name": "xdebug", "sha256": "b" * 64},
            {"name": "libxml2", "sha256": "d" * 64},
        ]
        check_pinned_sources(package, planned)
        for sources in [
            [planned[0], {"name": "xdebug", "sha256": "e" * 64}, planned[2]],
            [planned[0], planned[2]],
        ]:
            with self.subTest(sources=sources), self.assertRaisesRegex(ValueError, "xdebug"):
                check_pinned_sources(package, sources)

    def test_invalid_upstream_support_cannot_retire_every_php_version(self):
        for response in [{}, {"8": {}}, {"8": {"supported_versions": []}}]:
            with self.subTest(response=response), self.assertRaises(ValueError):
                supported_branches(response, ["8.3", "8.4", "8.5"])
        self.assertEqual(
            supported_branches({"8": {"supported_versions": ["8.4", "8.5"]}}, ["8.3", "8.4", "8.5"]),
            ["8.4", "8.5"],
        )

    def test_source_byte_changes_are_detected_but_timestamps_are_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            source = downloads / "sodium.tar.gz"
            source.write_bytes(b"old source")
            write_json(
                downloads / ".lock.json", {"libsodium": {"source_type": "archive", "filename": source.name}}
            )
            first = source_snapshot(downloads)
            source.touch()
            self.assertEqual(source_snapshot(downloads), first)
            source.write_bytes(b"patched source")
            self.assertNotEqual(source_snapshot(downloads), first)

    def test_source_lock_cannot_read_outside_downloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            write_json(
                downloads / ".lock.json", {"php-src": {"source_type": "archive", "filename": "../private"}}
            )
            with self.assertRaises(ValueError):
                source_snapshot(downloads)


if __name__ == "__main__":
    unittest.main()
