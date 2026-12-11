"""Portable PHP packaging must work with the CLI's relative, content-addressed cache."""

import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from runtime_packages.build import assemble_runtime
from runtime_packages.planning import packager_digest


class RuntimeBuildTests(unittest.TestCase):
    def test_reverb_installer_runs_as_a_phar_after_changing_into_the_source_tree(self):
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            cache, source = Path(".cache"), Path("source/app")
            cache.mkdir()
            for name in ["app", "bootstrap/cache", "config", "routes", "storage", "vendor"]:
                (source / name).mkdir(parents=True, exist_ok=True)
            for name in ["artisan", "composer.json", "composer.lock", "LICENSE"]:
                (source / name).write_text("{}")
            # The downloader stores every verified object under a .tar.gz name.
            cached = cache / f"{'b' * 64}.tar.gz"
            cached.write_text("verified installer")
            with tarfile.open(cache / "reverb.tar.gz", "w:gz") as archive:
                archive.add(source, arcname="app")
            package = {
                "service": "reverb",
                "engine": "composer",
                "packager": packager_digest(),
                "components": [
                    {"name": "reverb", "url": "source", "sha256": "a" * 64},
                    {"name": "composer", "url": "installer", "sha256": "b" * 64},
                ],
            }

            def install(arguments, *, cwd, check):
                installer = Path(cwd) / arguments[1]
                self.assertEqual(installer.suffix, ".phar")
                self.assertEqual(installer.read_text(), "verified installer")
                return subprocess.CompletedProcess(arguments, 0)

            with (
                patch(
                    "runtime_packages.build.Downloader.fetch",
                    side_effect=[cache / "reverb.tar.gz", cached],
                ),
                patch("runtime_packages.build.shutil.which", return_value="/usr/bin/php"),
                patch("runtime_packages.build.subprocess.run", side_effect=install),
            ):
                assemble_runtime(package, Path("result"), cache)
            self.assertTrue(Path("result/artisan").is_file())
            self.assertTrue(Path("result/LICENSE").is_file())

    def typesense_package(self, components, notices=()):
        return {
            "service": "typesense",
            "engine": "vendor",
            "version": "30.2",
            "os": "linux",
            "arch": "x86_64",
            "packager": packager_digest(),
            "components": components,
            "notices": list(notices),
            "tree_notices": {
                "archive": {"url": "tree", "sha256": "e" * 64, "prefix": "typesense-30.2"},
                "components": [
                    {
                        "name": "backward-cpp",
                        "source": "https://github.com/bombela/backward-cpp",
                        "license": "MIT",
                        "files": ["include/backward.hpp"],
                        "text": {"comments": [0]},
                    }
                ],
            },
        }

    def test_typesense_ships_the_gpl_text_of_its_release_tag_and_the_notices_of_its_libraries(self):
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            cache = Path(".cache")
            cache.mkdir()
            server = Path("typesense-server")
            server.write_text("server")
            with tarfile.open(cache / "typesense.tar.gz", "w:gz") as archive:
                archive.add(server, arcname="typesense-server")
            notice = cache / f"{'b' * 64}.tar.gz"
            notice.write_text("GNU GENERAL PUBLIC LICENSE Version 3")
            header = cache / f"{'c' * 64}.tar.gz"
            header.write_text("/* zlib.h\n  Copyright (C) 1995 Jean-loup Gailly */\n#ifndef ZLIB_H\n")
            license = Path("openssl-3.0.5/LICENSE.txt")
            license.parent.mkdir()
            license.write_text("Apache License\n")
            with tarfile.open(cache / "openssl.tar.gz", "w:gz") as archive:
                archive.add(license.parent, arcname="openssl-3.0.5")
            header = Path("typesense-30.2/include/backward.hpp")
            header.parent.mkdir(parents=True)
            header.write_text("/*\n * backward.hpp\n * Copyright 2013 Google Inc.\n */\n#pragma once\n")
            with tarfile.open(cache / "tree.tar.gz", "w:gz") as archive:
                archive.add(header.parents[1], arcname="typesense-30.2")
            package = self.typesense_package(
                [
                    {"name": "typesense", "url": "archive", "sha256": "a" * 64},
                    {"name": "license", "url": "notice", "sha256": "b" * 64},
                ],
                [
                    {
                        "name": "com_github_madler_zlib",
                        "license": "Zlib",
                        "source": "https://github.com/madler/zlib",
                        "revision": "1" * 40,
                        "files": [{"path": "zlib.h", "comment": True, "url": "header", "sha256": "c" * 64}],
                    },
                    {
                        "name": "openssl",
                        "license": "Apache-2.0",
                        "source": "https://example.test/openssl-3.0.5.tar.gz",
                        "revision": "d" * 64,
                        "archive": {"url": "openssl", "sha256": "d" * 64, "prefix": "openssl-3.0.5"},
                        "files": [{"path": "LICENSE.txt", "comment": False}],
                    },
                ],
            )
            with patch(
                "runtime_packages.build.Downloader.fetch",
                side_effect=[
                    cache / "typesense.tar.gz",
                    notice,
                    cache / f"{'c' * 64}.tar.gz",
                    cache / "openssl.tar.gz",
                    cache / "tree.tar.gz",
                ],
            ):
                assemble_runtime(package, Path("result"), cache)
            self.assertEqual(Path("result/LICENSE").read_text(), "GNU GENERAL PUBLIC LICENSE Version 3")
            self.assertTrue(Path("result/typesense-server").is_file())
            libraries = Path("result/THIRD_PARTY.md").read_text()
            self.assertIn("The linux-x86_64 build of Typesense 30.2 links the libraries below", libraries)
            self.assertIn(
                "## com_github_madler_zlib\n\n- Source: https://github.com/madler/zlib\n", libraries
            )
            self.assertIn("````text\n/* zlib.h\n  Copyright (C) 1995 Jean-loup Gailly */\n````", libraries)
            self.assertNotIn("ZLIB_H", libraries)
            self.assertIn("### LICENSE.txt\n\n````text\nApache License\n````", libraries)
            # The third-party files of the tree follow, their texts read from the tag's archive.
            self.assertIn("\n# Third-party files in Typesense 30.2\n", libraries)
            self.assertIn("### include/backward.hpp\n\n````text\n/*\n * backward.hpp\n", libraries)

    def test_typesense_without_its_license_text_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            cache = Path(".cache")
            cache.mkdir()
            server = Path("typesense-server")
            server.write_text("server")
            with tarfile.open(cache / "typesense.tar.gz", "w:gz") as archive:
                archive.add(server, arcname="typesense-server")
            package = self.typesense_package([{"name": "typesense", "url": "archive", "sha256": "a" * 64}])
            with (
                patch("runtime_packages.build.Downloader.fetch", return_value=cache / "typesense.tar.gz"),
                self.assertRaisesRegex(ValueError, "exactly one license text"),
            ):
                assemble_runtime(package, Path("result"), cache)


if __name__ == "__main__":
    unittest.main()
