"""PHP builds must observe all source inputs and keep their exact planned release."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import write_json
from runtime_packages.php import (
    LINUX_TARGETS,
    check_pinned_sources,
    check_provenance,
    declared_artifacts,
    doctor_arguments,
    download_arguments,
    download_lock,
    environment,
    json_document,
    source_snapshot,
    supported_branches,
    toolchain_download_arguments,
)

PHP_SRC = "https://www.php.net/distributions/php-8.5.10.tar.xz"
XDEBUG = "https://xdebug.org/files/xdebug-3.5.3.tgz"
PACKAGE = {
    "service": "php",
    "os": "linux",
    "arch": "x86_64",
    "version": "8.5.10",
    "extensions": ["curl"],
    "shared_extensions": ["xdebug"],
    "components": [
        {"name": "php-src", "url": PHP_SRC, "sha256": "a" * 64},
        {"name": "xdebug", "url": XDEBUG, "sha256": "b" * 64},
        {"name": "spc", "url": "https://github.com/crazywhalecc/static-php-cli/releases/spc.tar.gz"},
    ],
}
CURL = {"type": "ghrel", "repo": "curl/curl", "match": "curl.+\\.tar\\.xz"}
ICONV = {"type": "filelist", "url": "https://ftp.gnu.org/gnu/libiconv/"}
ICONV_MIRROR = {"type": "filelist", "url": "https://ftpmirror.gnu.org/gnu/libiconv/"}
PKG_CONFIG = {"type": "ghrel", "repo": "static-php/hosted", "match": "pkg-config-x86_64-linux-musl-1.2.5.txz"}
DECLARED = {
    "curl": {"source": CURL},
    "libiconv": {"source": ICONV, "source-mirror": ICONV_MIRROR},
    "llvm-compiler-rt": {"source": {"type": "custom", "source-root": "compiler-rt"}},
    "pkg-config": {"source": {"type": "url"}, "binary": {"linux-x86_64": PKG_CONFIG}},
    "zig": {"binary": {"linux-x86_64": {"type": "custom"}}},
    "go-xcaddy": {"binary": "custom"},
    "openssl": {"source": {"type": "url"}, "binary": {"linux-x86_64": {"type": "hosted"}}},
}


def entry(kind, config, cache_type="archive", platform=None):
    result = {"lock_type": kind, "cache_type": cache_type, "config": config}
    return result | ({"platform": platform} if platform else {})


def pinned():
    return [
        ("php-src", "source", None, entry("source", {"url": PHP_SRC})),
        ("ext-xdebug", "source", None, entry("source", {"url": XDEBUG})),
    ]


def lock_archive(downloads, name, content, *, kind="source", version=None):
    """Write a download and the SPC lock entry that describes it."""
    path = downloads / f"{name}.tar.gz"
    path.write_bytes(content)
    cache_path = downloads / ".cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    record = {
        "lock_type": kind,
        "cache_type": "archive",
        "filename": path.name,
        "hash": hashlib.sha1(content).hexdigest(),
        "version": version,
        "config": {},
    }
    if kind == "binary":
        cache[name] = {"source": None, "binary": {"linux-x86_64": record | {"platform": "linux-x86_64"}}}
    else:
        cache[name] = {"source": record, "binary": []}
    write_json(cache_path, cache)
    return path


class PhpInputTests(unittest.TestCase):
    def test_php_download_takes_planned_php_and_xdebug_bytes_and_no_suggestion(self):
        arguments = download_arguments("/test/spc", PACKAGE)
        self.assertEqual(arguments[:2], ["/test/spc", "download"])
        self.assertIn("--for-packages=php-cli,php-fpm,ext-curl,ext-xdebug", arguments)
        self.assertIn(f"--custom-url=php-src:{PHP_SRC}", arguments)
        self.assertIn(f"--custom-url=ext-xdebug:{XDEBUG}", arguments)
        self.assertEqual(sum(argument.startswith("--custom-url=") for argument in arguments), 2)
        self.assertIn("--without-suggests", arguments)
        # Options SPC 3 renamed or dropped make the command fail or mean nothing.
        for removed in ["--with-php", "--prefer-pre-built", "--shallow-clone", "--ignore-cache-sources"]:
            self.assertFalse(any(argument.startswith(removed) for argument in arguments), removed)

    def test_php_downloads_never_fall_back_to_mirrors_or_prebuilt_libraries(self):
        for arguments in [
            download_arguments("/test/spc", PACKAGE),
            toolchain_download_arguments("/test/spc"),
        ]:
            with self.subTest(arguments=arguments):
                self.assertIn("--no-alt", arguments)
                self.assertIn("--source-only", arguments)

    def test_only_github_runners_let_the_doctor_change_the_system(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertEqual(doctor_arguments("/test/spc"), ["/test/spc", "doctor", "--auto-fix"])
        with patch.dict(os.environ, {"GITHUB_ACTIONS": ""}):
            self.assertEqual(doctor_arguments("/test/spc"), ["/test/spc", "doctor", "--auto-fix=never"])

    def test_spc_gets_the_github_token_only_where_asked(self):
        inherited = {
            "GH_TOKEN": "secret",
            "GITHUB_USER": "someone",
            "SPC_LIBC": "glibc",
            "SPC_TOOLCHAIN": "x",
            "SPC_DEFAULT_LDFLAGS": "-Wl,-dead_strip",
            "SPC_EXTRA_PHP_VARS": "ac_cv_func_epoll_pwait2=yes",
            "SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES": "--with github.com/dunglas/mercure/caddy",
            "SPC_CMD_VAR_FRANKENPHP_GO_TAGS": "",
        }
        with patch.dict(os.environ, inherited):
            authenticated = environment(PACKAGE, github_token=True)
            anonymous = environment(PACKAGE, github_token=False)
            macos = environment(PACKAGE | {"os": "darwin"}, github_token=False)
        self.assertEqual(authenticated["GITHUB_TOKEN"], "secret")
        for result in [authenticated, anonymous, macos]:
            self.assertNotIn("GH_TOKEN", result)
            self.assertNotIn("GITHUB_USER", result)
            self.assertNotIn("SPC_LIBC", result)
            self.assertNotIn("SPC_TOOLCHAIN", result)
            # PHP's own build has no Caddy, whatever the environment says.
            self.assertNotIn("SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES", result)
            self.assertNotIn("SPC_CMD_VAR_FRANKENPHP_GO_TAGS", result)
        self.assertNotIn("GITHUB_TOKEN", anonymous)
        self.assertEqual(anonymous["SPC_TARGET"], "x86_64-linux-gnu.2.17")
        arm = environment(PACKAGE | {"arch": "arm64"}, github_token=False)
        self.assertEqual(arm["SPC_TARGET"], "aarch64-linux-gnu.2.17")
        # A native architecture would also select the build runner's CPU model.
        self.assertFalse(any("native" in target for target in LINUX_TARGETS.values()))
        self.assertNotIn("SPC_TARGET", macos)
        # Extensions call PHP functions nothing in PHP itself references.
        self.assertEqual(macos["SPC_DEFAULT_LDFLAGS"], "")
        self.assertNotIn("SPC_DEFAULT_LDFLAGS", anonymous)
        # glibc 2.17 has no epoll_pwait2, whatever Zig's headers declare.
        self.assertEqual(anonymous["SPC_EXTRA_PHP_VARS"], "ac_cv_have_decl_epoll_pwait2=no")
        self.assertNotIn("SPC_EXTRA_PHP_VARS", macos)

    def test_frankenphp_links_no_agpl_module(self):
        # SPC's env.ini adds Mercure and Vulcain, both under the AGPL.
        inherited = {"SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES": "--with github.com/dunglas/mercure/caddy"}
        with patch.dict(os.environ, inherited):
            for platform in [{}, {"os": "darwin", "arch": "arm64"}]:
                result = environment(PACKAGE | {"service": "frankenphp"} | platform, github_token=False)
                modules = result["SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES"]
                self.assertEqual(modules, "--with github.com/dunglas/caddy-cbrotli")
                self.assertNotIn("mercure", modules)
                self.assertNotIn("vulcain", modules)
                self.assertEqual(result["SPC_CMD_VAR_FRANKENPHP_GO_TAGS"], "nomercure")

    def test_downloaded_pinned_sources_must_match_their_planned_bytes(self):
        planned = [
            {"name": "php-src", "kind": "source", "sha256": "a" * 64},
            {"name": "ext-xdebug", "kind": "source", "sha256": "b" * 64},
            {"name": "libxml2", "kind": "source", "sha256": "d" * 64},
        ]
        check_pinned_sources(PACKAGE, planned)
        for sources in [
            [planned[0], {"name": "ext-xdebug", "kind": "source", "sha256": "e" * 64}, planned[2]],
            [planned[0], {"name": "ext-xdebug", "kind": "binary", "sha256": "b" * 64}, planned[2]],
            [planned[0], planned[2]],
        ]:
            with self.subTest(sources=sources), self.assertRaisesRegex(ValueError, "xdebug"):
                check_pinned_sources(PACKAGE, sources)

    def test_downloads_from_declared_primary_locations_pass_provenance(self):
        check_provenance(
            PACKAGE,
            [
                *pinned(),
                ("curl", "source", None, entry("source", CURL)),
                ("libiconv", "source", None, entry("source", ICONV)),
                (
                    "llvm-compiler-rt",
                    "source",
                    None,
                    entry("source", {"url": "https://example.test/rt.tar.xz"}),
                ),
                (
                    "pkg-config",
                    "binary",
                    "linux-x86_64",
                    entry("binary", PKG_CONFIG, platform="linux-x86_64"),
                ),
                ("zig", "binary", "linux-x86_64", entry("binary", {"url": "https://ziglang.org/zig.tar.xz"})),
                (
                    "go-xcaddy",
                    "binary",
                    "linux-x86_64",
                    entry("binary", {"url": "https://go.dev/dl/go1.26.4.linux-amd64.tar.gz"}),
                ),
            ],
            DECLARED,
        )

    def test_mirrors_undeclared_locations_and_prebuilt_libraries_fail_provenance(self):
        cases = {
            "mirror": ("libiconv", "source", None, entry("source", ICONV_MIRROR)),
            "does not declare": ("curl", "source", None, entry("source", CURL | {"repo": "fork/curl"})),
            "prebuilt": ("openssl", "binary", "linux-x86_64", entry("binary", {"type": "hosted"})),
            "declares no binary": ("pkg-config", "binary", "linux-aarch64", entry("binary", PKG_CONFIG)),
        }
        for message, row in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                check_provenance(PACKAGE, [*pinned(), row], DECLARED)

    def test_pinned_sources_must_come_from_their_planned_url(self):
        php_src, xdebug = pinned()
        moved = ("php-src", "source", None, entry("source", {"url": "https://mirror.test/php.tar.xz"}))
        for lock, message in [
            ([moved, xdebug], "php-src from its planned URL"),
            ([php_src], "did not download ext-xdebug"),
        ]:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                check_provenance(PACKAGE, lock, DECLARED)

    def test_artifact_declarations_are_read_after_log_lines(self):
        self.assertEqual(json_document('[WARNING] doctor\n{\n  "a": [1]\n}\n'), {"a": [1]})
        with self.assertRaises(ValueError):
            json_document("[ERROR] nothing\n")
        infos = {
            "curl": {"name": "curl", "artifact_name": None, "artifact": {"source": CURL}},
            "ncurses": {"name": "ncurses", "artifact_name": "ncurses-other", "artifact": {}},
        }
        with patch(
            "runtime_packages.php.run", side_effect=lambda arguments, **_: json.dumps(infos[arguments[2]])
        ):
            self.assertEqual(declared_artifacts("/test/spc", ["curl"], "/w", {}), {"curl": {"source": CURL}})
            with self.assertRaisesRegex(ValueError, "ncurses"):
                declared_artifacts("/test/spc", ["ncurses"], "/w", {})

    def test_invalid_upstream_support_cannot_retire_every_php_version(self):
        for response in [{}, {"8": {}}, {"8": {"supported_versions": []}}]:
            with self.subTest(response=response), self.assertRaises(ValueError):
                supported_branches(response, ["8.3", "8.4", "8.5"])
        self.assertEqual(
            supported_branches({"8": {"supported_versions": ["8.4", "8.5"]}}, ["8.3", "8.4", "8.5"]),
            ["8.4", "8.5"],
        )

    def test_snapshot_records_each_download_with_its_kind_and_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            lock_archive(downloads, "libsodium", b"sodium", version="1.0.21")
            lock_archive(downloads, "zig", b"zig", kind="binary", version="0.16.0")
            self.assertEqual(
                [(row["name"], row["kind"], row["version"]) for row in source_snapshot(downloads)],
                [("libsodium", "source", "1.0.21"), ("zig", "binary", "0.16.0")],
            )
            self.assertEqual(
                [row[:3] for row in download_lock(downloads)][1], ("zig", "binary", "linux-x86_64")
            )

    def test_source_byte_changes_are_detected_but_timestamps_are_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            source = lock_archive(downloads, "libsodium", b"old source")
            first = source_snapshot(downloads)
            source.touch()
            self.assertEqual(source_snapshot(downloads), first)
            lock_archive(downloads, "libsodium", b"new source")
            self.assertNotEqual(source_snapshot(downloads), first)
            # Bytes that no longer match SPC's own lock are never fingerprinted.
            source.write_bytes(b"patched source")
            with self.assertRaisesRegex(ValueError, "does not describe"):
                source_snapshot(downloads)

    def test_git_sources_are_fingerprinted_by_a_clean_locked_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            repository = downloads / "libaom"
            repository.mkdir()

            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", repository, "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "-q")
            (repository / "README").write_text("aom")
            git("add", "README")
            git("commit", "-q", "-m", "aom")
            record = {"lock_type": "source", "cache_type": "git", "dirname": "libaom", "version": "dev-main"}
            write_json(
                downloads / ".cache.json", {"libaom": {"source": record | {"hash": git("rev-parse", "HEAD")}}}
            )
            self.assertEqual(source_snapshot(downloads)[0]["version"], "dev-main")
            (repository / "README").write_text("patched")
            with self.assertRaisesRegex(ValueError, "committed tree"):
                source_snapshot(downloads)
            write_json(downloads / ".cache.json", {"libaom": {"source": record | {"hash": "0" * 40}}})
            git("checkout", "-q", "README")
            with self.assertRaisesRegex(ValueError, "does not describe"):
                source_snapshot(downloads)

    def test_source_lock_cannot_read_outside_downloads_or_take_local_trees(self):
        for record in [
            {"lock_type": "source", "cache_type": "archive", "filename": "../private"},
            {"lock_type": "source", "cache_type": "local", "dirname": "elsewhere"},
            {"lock_type": "binary", "cache_type": "archive", "filename": "php.tar.xz"},
        ]:
            with tempfile.TemporaryDirectory() as temporary, self.subTest(record=record):
                downloads = Path(temporary)
                (downloads / "elsewhere").mkdir()
                write_json(downloads / ".cache.json", {"php-src": {"source": record}})
                with self.assertRaises(ValueError):
                    source_snapshot(downloads)


class DownloadRetryTests(unittest.TestCase):
    def attempt(self, codes):
        from runtime_packages.php import spc_download

        waits, calls = [], iter(codes)
        with patch(
            "runtime_packages.php.subprocess.run",
            side_effect=lambda *_, **__: subprocess.CompletedProcess([], next(calls)),
        ):
            spc_download(["spc", "download"], "/w", {}, sleep=waits.append)
        return waits

    def test_a_failed_download_site_is_tried_again_after_a_wait(self):
        self.assertEqual(self.attempt([0]), [])
        self.assertEqual(self.attempt([75, 75, 0]), [60, 180])
        self.assertEqual(self.attempt([75, 75, 75, 0]), [60, 180, 600])

    def test_other_failures_and_a_site_still_down_fail_the_preparation(self):
        for codes in ([75, 75, 75, 75], [1]):
            with self.subTest(codes=codes), self.assertRaises(subprocess.CalledProcessError):
                self.attempt(codes)


class DowngradeTests(unittest.TestCase):
    def test_locked_versions_order_whatever_their_spelling(self):
        from runtime_packages.php import version_key

        ordered = [
            ["3.2.17RC1", "3.2.17", "3.2.18-alpha", "3.2.18b2", "3.2.18"],
            ["release-77-1", "release-78-2"],
            ["curl-8_9_0", "curl-8_23_0"],
            ["VER-2-14-3", "VER-2-15-0"],
            ["7.1.2-9", "7.1.2-37"],
            ["v1.19", "1.19.1"],
        ]
        for versions in ordered:
            with self.subTest(versions=versions):
                keys = [version_key(version) for version in versions]
                self.assertEqual(keys, sorted(keys))
                self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(version_key("1.19.0"), version_key("v1.19"))
        self.assertEqual(version_key("1.0.22-RELEASE"), version_key("1.0.22"))
        for version in ["main", "1.2.3p1", "6.5+20250216", "1.2.3-custom"]:
            with self.subTest(version=version):
                self.assertIsNone(version_key(version))

    def check(self, version, published, *, downgrades=None, git=False):
        from runtime_packages.php import check_downgrades

        lock = [("icu", "source", None, {"cache_type": "git" if git else "archive"})]
        sources = [{"name": "icu", "kind": "source", "version": version, "sha256": "a" * 64}]
        package = {"downgrades": downgrades or {}}
        check_downgrades(
            package, lock, sources, [{"name": "icu", "url": "u", "sha256": "b" * 64} | published]
        )

    def test_an_older_artifact_fails_unless_php_json_names_it(self):
        with self.assertRaisesRegex(ValueError, "icu release-77-1 is older than the published release-79-1"):
            self.check("release-77-1", {"version": "release-79-1"})
        for version, published in [("main", "release-79-1"), ("1.2.3", "1.2.3p1")]:
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "Cannot order icu"):
                self.check(version, {"version": published})
        self.check("release-77-1", {"version": "release-79-1"}, downgrades={"icu": "release-77-1"})
        for version, published in [
            ("release-79-1", {"version": "release-79-1"}),
            ("release-80-1", {"version": "release-79-1"}),
            ("release-77-1", {}),
            (None, {"version": "release-79-1"}),
        ]:
            with self.subTest(version=version, published=published):
                self.check(version, published)
        self.check("dev-main+073dd79", {"version": "dev-main+ffffff0"}, git=True)


if __name__ == "__main__":
    unittest.main()
