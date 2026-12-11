"""The notices of the libraries Typesense links, classified against the WORKSPACE of its release tag."""

import hashlib
import io
import re
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import digest
from runtime_packages.bazel import (
    COMMIT,
    configuration,
    for_target,
    generate,
    license_files,
    mirrored_sources,
    plan_notices,
    workspace_of,
    workspace_repositories,
)
from runtime_packages.sources import SourceCache

ZLIB = "1" * 40
WORKSPACE = f"""
load("@bazel_tools//tools/build_defs/repo:http.bzl", "http_archive", "http_file")

git_repository(
    name = "rules_perl",
    remote = "https://github.com/bazelbuild/rules_perl.git",
    commit = "{"2" * 40}",
)

new_git_repository(
    name = "com_github_madler_zlib",
    build_file = "//bazel:zlib.BUILD",
    remote = "https://github.com/madler/zlib.git",
    tag = "v1.2.12",
)

http_archive(
    name = "openssl",
    build_file = "//bazel:openssl3.BUILD",
    sha256 = "{{openssl}}",
    strip_prefix = "openssl-3.0.5",
    urls = ["https://mirror.test/openssl-3.0.5.tar.gz", "https://www.openssl.org/source/openssl-3.0.5.tar.gz"],
)

http_archive(
    name = "elfutils",
    sha256 = "{{elfutils}}",
    strip_prefix = "elfutils-0.191",
    url = "https://dl.test/elfutils-0.191.zip",
)
"""


def tar_gz(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


class Cache:
    """A source cache serving fixed bytes by URL, refusing the URLs it holds none for."""

    def __init__(self, directory, objects):
        self.directory, self.objects, self.requested = Path(directory), objects, []

    def source(self, url, *, expected=None):
        self.requested.append(url)
        if url not in self.objects:
            raise OSError(f"unreachable: {url}")
        data = self.objects[url]
        checksum = hashlib.sha256(data).hexdigest()
        if expected is not None and checksum != expected:
            raise ValueError(f"Upstream checksum mismatch: {url}")
        (self.directory / f"{checksum}.tar.gz").write_bytes(data)
        return {"url": url, "sha256": checksum}

    def content(self, source):
        return self.directory / f"{source['sha256']}.tar.gz"


class LibraryNoticeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.openssl = tar_gz({"openssl-3.0.5/LICENSE.txt": "Apache License\n"})
        self.elfutils = zip_bytes({"elfutils-0.191/COPYING-LGPLV3": "GNU LESSER GENERAL PUBLIC LICENSE\n"})
        self.workspace = WORKSPACE.replace("{openssl}", hashlib.sha256(self.openssl).hexdigest()).replace(
            "{elfutils}", hashlib.sha256(self.elfutils).hexdigest()
        )
        self.objects = {
            f"https://raw.githubusercontent.com/madler/zlib/{ZLIB}/zlib.h": (
                b"/* zlib.h\n  Copyright (C) 1995 Jean-loup Gailly */\n#ifndef ZLIB_H\n"
            ),
            "https://www.openssl.org/source/openssl-3.0.5.tar.gz": self.openssl,
            "https://dl.test/elfutils-0.191.zip": self.elfutils,
        }

    def config(self):
        return {
            "build": ["rules_perl"],
            "linked": {
                "com_github_madler_zlib": {
                    "pin": "v1.2.12",
                    "commit": ZLIB,
                    "license": "Zlib",
                    "files": [{"path": "zlib.h", "comment": True}],
                },
                "openssl": {
                    "pin": hashlib.sha256(self.openssl).hexdigest(),
                    "license": "Apache-2.0",
                    "files": ["LICENSE.txt"],
                },
                "elfutils": {
                    "pin": hashlib.sha256(self.elfutils).hexdigest(),
                    "license": "LGPL-3.0-or-later OR GPL-2.0-or-later",
                    "files": ["COPYING-LGPLV3"],
                    "os": ["linux"],
                },
            },
        }

    def plan(self, config=None, workspace=None):
        cache = Cache(self.directory, self.objects)
        return plan_notices(workspace or self.workspace, config or self.config(), cache), cache

    def test_the_workspace_rules_are_read_with_their_literal_arguments(self):
        repositories = workspace_repositories(self.workspace)
        self.assertEqual(set(repositories), {"rules_perl", "com_github_madler_zlib", "openssl", "elfutils"})
        self.assertEqual(repositories["com_github_madler_zlib"]["tag"], "v1.2.12")
        self.assertEqual(repositories["openssl"]["strip_prefix"], "openssl-3.0.5")
        with self.assertRaisesRegex(ValueError, "computes remote"):
            workspace_repositories(
                'git_repository(name = "x", remote = "https://github.com/" + "a/b", commit = "c")'
            )
        with self.assertRaisesRegex(ValueError, "repeated repository: x"):
            workspace_repositories('http_file(name = "x", sha256 = "a")\nhttp_file(name = "x", sha256 = "b")')

    def test_each_linked_library_is_planned_from_its_pinned_revision(self):
        notices, cache = self.plan()
        self.assertEqual([row["name"] for row in notices], ["com_github_madler_zlib", "elfutils", "openssl"])
        zlib, elfutils, openssl = notices
        self.assertEqual(zlib["source"], "https://github.com/madler/zlib")
        self.assertEqual(zlib["revision"], ZLIB)
        self.assertEqual(
            zlib["files"][0]["url"], f"https://raw.githubusercontent.com/madler/zlib/{ZLIB}/zlib.h"
        )
        # Bazel tries each mirror in turn, and so does the plan.
        self.assertEqual(openssl["archive"]["url"], "https://www.openssl.org/source/openssl-3.0.5.tar.gz")
        self.assertEqual(openssl["archive"]["prefix"], "openssl-3.0.5")
        self.assertIn("https://mirror.test/openssl-3.0.5.tar.gz", cache.requested)
        self.assertEqual(elfutils["os"], ["linux"])
        self.assertEqual(
            [row["name"] for row in for_target(notices, "darwin")], ["com_github_madler_zlib", "openssl"]
        )
        self.assertNotIn("os", for_target(notices, "linux")[0])

    def test_a_repository_outside_the_configuration_or_gone_from_the_workspace_fails_the_plan(self):
        config = self.config()
        config["build"].remove("rules_perl")
        with self.assertRaisesRegex(ValueError, "does not classify: rules_perl"):
            self.plan(config)
        config = self.config()
        config["build"].append("rules_pkg")
        with self.assertRaisesRegex(ValueError, "no longer declares: rules_pkg"):
            self.plan(config)
        config = self.config()
        config["build"].append("openssl")
        with self.assertRaisesRegex(ValueError, "linked and build-only: openssl"):
            self.plan(config)

    def test_a_moved_pin_fails_the_plan_until_its_notice_is_reviewed(self):
        with self.assertRaisesRegex(
            ValueError, "now pins com_github_madler_zlib at v1.2.13, its notice was reviewed"
        ):
            self.plan(workspace=self.workspace.replace("v1.2.12", "v1.2.13"))

    def test_a_tag_or_branch_pin_needs_the_reviewed_commit(self):
        config = self.config()
        del config["linked"]["com_github_madler_zlib"]["commit"]
        with self.assertRaisesRegex(ValueError, "names no commit for its v1.2.12"):
            self.plan(config)
        config = self.config()
        config["linked"]["rules_perl"] = {
            "pin": "2" * 40,
            "commit": "2" * 40,
            "license": "Apache-2.0",
            "files": [],
        }
        config["build"].remove("rules_perl")
        with self.assertRaisesRegex(ValueError, "already pins rules_perl by commit"):
            self.plan(config)

    def test_a_missing_license_file_or_comment_fails_the_plan(self):
        config = self.config()
        config["linked"]["openssl"]["files"] = ["COPYING"]
        with self.assertRaisesRegex(ValueError, "archive of openssl holds no COPYING"):
            self.plan(config)
        self.objects[f"https://raw.githubusercontent.com/madler/zlib/{ZLIB}/zlib.h"] = b"#ifndef ZLIB_H\n"
        with self.assertRaisesRegex(ValueError, "zlib.h opens with no comment"):
            self.plan()
        with self.assertRaisesRegex(ValueError, "Invalid license file"):
            license_files({"files": ["../LICENSE"]})

    def test_an_archive_that_differs_from_its_workspace_checksum_is_refused(self):
        self.objects["https://www.openssl.org/source/openssl-3.0.5.tar.gz"] = tar_gz({"openssl-3.0.5/x": "y"})
        with self.assertRaisesRegex(ValueError, "No archive of openssl could be fetched"):
            self.plan()

    def test_the_notice_reproduces_each_license_of_a_target(self):
        notices, cache = self.plan()
        destination = self.directory / "THIRD_PARTY.md"
        tree = tar_gz({"typesense-30.2/BUILD": ""})
        (self.directory / f"{hashlib.sha256(tree).hexdigest()}.tar.gz").write_bytes(tree)
        files = {
            "archive": {
                "url": "https://tree.test",
                "sha256": hashlib.sha256(tree).hexdigest(),
                "prefix": "typesense-30.2",
            },
            "components": [],
        }
        generate(
            for_target(notices, "linux"), files, cache.content, "Typesense 30.2", "linux-x86_64", destination
        )
        text = destination.read_text()
        self.assertTrue(
            text.startswith("# Libraries in Typesense 30.2\n\nThe linux-x86_64 build of Typesense 30.2")
        )
        self.assertIn("## elfutils\n\n- Source: https://dl.test/elfutils-0.191.zip\n", text)
        self.assertIn("- License: LGPL-3.0-or-later OR GPL-2.0-or-later\n", text)
        self.assertIn("### COPYING-LGPLV3\n\n````text\nGNU LESSER GENERAL PUBLIC LICENSE\n````", text)
        self.assertIn("````text\n/* zlib.h\n  Copyright (C) 1995 Jean-loup Gailly */\n````", text)
        no_file = [{**notices[0], "files": []}]
        generate(no_file, files, cache.content, "Typesense 30.2", "linux-x86_64", destination)
        self.assertIn("The repository carries no license file at this revision.", destination.read_text())
        # The third-party files of the tree follow the libraries.
        self.assertIn("\n# Third-party files in Typesense 30.2\n", destination.read_text())

    def test_the_workspace_is_read_from_the_root_of_the_source_archive(self):
        archive = self.directory / "typesense.tar.gz"
        archive.write_bytes(
            tar_gz({"typesense-30.2/WORKSPACE": "workspace", "typesense-30.2/x/WORKSPACE": "nested"})
        )
        self.assertEqual(workspace_of(archive), "workspace")
        archive.write_bytes(tar_gz({"typesense-30.2/BUILD": ""}))
        with self.assertRaisesRegex(ValueError, "no single WORKSPACE"):
            workspace_of(archive)

    def test_each_copyleft_library_has_its_source_mirrored(self):
        notices, cache = self.plan()
        kakasi = {
            "name": "kakasi",
            "license": "GPL-2.0-or-later AND MIT",
            "os": None,
            "source": "https://github.com/typesense/kakasi",
            "revision": "3" * 40,
            "files": [],
        }
        self.objects[f"https://github.com/typesense/kakasi/archive/{'3' * 40}.tar.gz"] = b"kakasi tree"
        sources = mirrored_sources([*notices, kakasi], cache)
        self.assertEqual(sorted(sources), ["elfutils", "kakasi"])
        self.assertEqual(sources["elfutils"]["upstream"], "https://dl.test/elfutils-0.191.zip")
        self.assertEqual(sources["elfutils"]["sha256"], hashlib.sha256(self.elfutils).hexdigest())
        self.assertEqual(
            sources["kakasi"]["upstream"], f"https://github.com/typesense/kakasi/archive/{'3' * 40}.tar.gz"
        )
        self.assertEqual(sources["kakasi"]["file"], f"kakasi-{'3' * 40}.tar.gz")
        self.assertEqual(sources["kakasi"]["sha256"], hashlib.sha256(b"kakasi tree").hexdigest())

    def test_the_cache_keeps_the_sources_of_the_planned_notices(self):
        notices, _ = self.plan()
        cache = SourceCache(self.directory / "cache")
        planned = [notices[0]["files"][0], notices[1]["archive"], notices[2]["archive"]]
        kept = [name for row in planned for name in [f"{digest(row['url'])}.json", f"{row['sha256']}.tar.gz"]]
        for name in [*kept, f"{'b' * 64}.tar.gz"]:
            (cache.directory / name).write_text("{}")
        cache.prune([{"components": [], "notices": notices}])
        self.assertEqual(sorted(path.name for path in cache.directory.iterdir()), sorted(kept))

    def test_the_configuration_names_a_reviewed_commit_for_every_moving_pin(self):
        config = configuration()
        self.assertFalse(set(config["build"]) & set(config["linked"]))
        for name, settings in config["linked"].items():
            with self.subTest(name=name):
                self.assertTrue(settings["license"])
                license_files(settings)
                if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", settings["pin"]):
                    self.assertRegex(settings.get("commit", ""), COMMIT)
                else:
                    self.assertNotIn("commit", settings)


if __name__ == "__main__":
    unittest.main()
