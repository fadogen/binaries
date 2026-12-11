"""Notices of the third-party files the Typesense server compiles from its own tree."""

import ast
import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import digest
from runtime_packages.bazel import configuration
from runtime_packages.sources import SourceCache
from runtime_packages.tree_notices import (
    comments,
    compiled,
    credit_digest,
    credits,
    linked_repositories,
    plan_tree_notices,
    render_tree,
    server_patterns,
    targets_of,
    value_of,
)

BUILD = """
load("@com_grail_bazel_compdb//:defs.bzl", "compilation_database")

filegroup(
    name = "src_files",
    srcs = glob(["src/*.cpp"]),
)

cc_library(
    name = "headers",
    hdrs = glob([
        "include/**/*.h",
        "include/**/*.hpp",
    ]),
)

cc_library(
    name = "common_deps",
    deps = [":headers", "@curl//:curl"],
)

cc_library(
    name = "linux_deps",
    deps = ["@elfutils//:libdw"],
)

cc_binary(
    name = "typesense-server",
    srcs = ["src/main/typesense_server.cpp", ":src_files"],
    copts = ["-O2"],
    deps = [":common_deps"] + select({
        "@platforms//os:linux": [":linux_deps"],
        "//conditions:default": [],
    }),
)

cc_binary(
    name = "benchmark",
    srcs = ["src/main/benchmark.cpp", ":src_files"],
)
"""

MIT = """/**
 * MIT License
 *
 * Copyright (c) 2017 Someone <someone@example.com>
 */
#pragma once
"""

FILES = {
    "BUILD": BUILD,
    "src/main/typesense_server.cpp": "int main() { return 0; }\n",
    "src/main/benchmark.cpp": "// Copyright 2020 Benchmark Author\n",
    "src/index.cpp": '#include "trie.h"\nconst char *url = "https://example.com/not-a-comment";\n',
    "src/art.cpp": "// Typesense's radix tree.\nvoid art() {}\n",
    "include/trie.h": MIT,
    "include/tsl/map.h": MIT.replace("2017", "2018"),
    "include/tsl/set.h": MIT.replace("2017", "2018"),
    "include/hash.hpp": "#pragma once\n// https://github.com/upstream/hash\n",
    "include/tdigest.h": "// https://arxiv.org/pdf/1902.04023\n#pragma once\n",
    "test/collection_test.cpp": "// Copyright of a test\n",
}

UPSTREAM = "https://raw.githubusercontent.com/upstream/hash/" + "a" * 40 + "/LICENSE"


def tar_gz(files, prefix="typesense-30.2"):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{prefix}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def credit(text):
    return credit_digest(credits(text))


class Cache:
    """A source cache serving fixed bytes by URL."""

    def __init__(self, directory, objects):
        self.directory, self.objects = Path(directory), objects

    def source(self, url, *, expected=None):
        if url not in self.objects:
            raise OSError(f"unreachable: {url}")
        data = self.objects[url]
        checksum = hashlib.sha256(data).hexdigest()
        (self.directory / f"{checksum}.tar.gz").write_bytes(data)
        return {"url": url, "sha256": checksum}

    def content(self, source):
        return self.directory / f"{source['sha256']}.tar.gz"


class CommentTests(unittest.TestCase):
    def test_a_run_of_line_comments_is_one_comment_until_a_blank_line_or_code(self):
        text = "// one\n// two\n\n// three\nint x; // four\n/* five\n six */ // seven\n"
        self.assertEqual(
            comments(text), ["// one\n// two", "// three", "// four", "/* five\n six */", "// seven"]
        )

    def test_literals_open_no_comment(self):
        text = (
            'const char *a = "// not a comment /* either";\n'
            "char b = '\"'; // after a quote character\n"
            'auto c = R"x(/* raw */ "quoted" // still raw)x";\n'
            'const char *d = "escaped \\" // still a string";\n'
            "/* real */\n"
        )
        self.assertEqual(comments(text), ["// after a quote character", "/* real */"])

    def test_an_unclosed_comment_fails(self):
        with self.assertRaisesRegex(ValueError, "never closed"):
            comments("/* open\n")

    def test_credits_are_the_comment_lines_naming_an_origin_or_terms(self):
        text = (
            "// Copyright (c) 2016 Someone\n"
            "// Adapted from: https://stackoverflow.com/a/1\n"
            "// SPDX-License-Identifier: MIT\n"
            "// Author: Wang Yi\n"
            "// partial update is not supported, refresh when Unauthorized\n"
            'const char *u = "https://example.com";\n'
        )
        self.assertEqual(
            credits(text),
            [
                "// Copyright (c) 2016 Someone",
                "// Adapted from: https://stackoverflow.com/a/1",
                "// SPDX-License-Identifier: MIT",
                "// Author: Wang Yi",
            ],
        )


class BuildTests(unittest.TestCase):
    def test_the_server_compiles_the_files_its_local_targets_name_in_every_branch(self):
        patterns = server_patterns(BUILD, "typesense-server")
        self.assertEqual(
            patterns, ["include/**/*.h", "include/**/*.hpp", "src/*.cpp", "src/main/typesense_server.cpp"]
        )
        self.assertEqual(
            compiled(FILES, patterns),
            [
                "include/hash.hpp",
                "include/tdigest.h",
                "include/trie.h",
                "include/tsl/map.h",
                "include/tsl/set.h",
                "src/art.cpp",
                "src/index.cpp",
                "src/main/typesense_server.cpp",
            ],
        )

    def test_globs_match_as_bazel_reads_them(self):
        paths = [
            "include/a.h",
            "include/x/y/b.h",
            "include/c.hpp",
            "src/include/d.h",
            "src/e.cpp",
            "src/f/g.cpp",
        ]
        self.assertEqual(compiled(paths, ["include/**/*.h"]), ["include/a.h", "include/x/y/b.h"])
        self.assertEqual(compiled(paths, ["src/*.cpp"]), ["src/e.cpp"])
        self.assertEqual(compiled(paths, ["src/**"]), ["src/e.cpp", "src/f/g.cpp", "src/include/d.h"])
        self.assertEqual(compiled(paths, ["src/?.cpp", "include/c.hpp"]), ["include/c.hpp", "src/e.cpp"])
        self.assertEqual(compiled(["include/a+b.h"], ["include/a+b.h"]), ["include/a+b.h"])

    def test_a_build_this_reader_cannot_follow_fails(self):
        for build, error in [
            ('cc_binary(name = "typesense-server", srcs = SOURCES)', "computes the srcs"),
            ('cc_binary(name = "typesense-server", srcs = glob(["*.cc"], exclude = ["x.cc"]))', "computes"),
            ('cc_binary(name = "typesense-server", deps = ["//lib:x"])', "another package"),
            ('cc_binary(name = "typesense-server", deps = [":missing"])', "no target missing"),
            ('cc_binary(name = "server")', "no target typesense-server"),
            ('filegroup(name = "typesense-server")\nfilegroup(name = "typesense-server")', "twice"),
        ]:
            with self.subTest(build=build), self.assertRaisesRegex(ValueError, error):
                server_patterns(build, "typesense-server")


class LinkedRepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / "typesense.tar.gz"

    def walk(self, files, builds):
        self.archive.write_bytes(tar_gz(files))
        return linked_repositories(self.archive, builds, "typesense-server")

    def test_a_build_expression_is_read_through_names_comprehensions_and_every_branch(self):
        build = (
            'HEADERS = ["a.h", "b.h"]\n'
            'DEPS = ["@one"] + select({":linux": ["@two//:lib"], "//conditions:default": []})\n'
            'x = ["include/" + header for header in HEADERS]\n'
            'y = DEPS + glob(["src/*.cc"], exclude = ["src/x.cc"])\n'
            'z = "@" + "three"\n'
        )
        _, names = targets_of(build)
        self.assertEqual(value_of(names["x"], names, "x"), ["include/a.h", "include/b.h"])
        self.assertEqual(value_of(names["y"], names, "y"), ["@one", "@two//:lib"])
        self.assertEqual(value_of(names["z"], names, "z"), "@three")
        for expression in ['"a" + ["b"]', "UNKNOWN", '[f"{x}" for x in ["a"]]', 'depset(["@x"])']:
            with self.subTest(expression=expression), self.assertRaisesRegex(ValueError, "computed in a way"):
                value_of(ast.parse(expression).body[0].value, names, "x")

    def test_a_name_changed_after_its_assignment_has_no_value(self):
        for build in [
            'DEPS = []\nDEPS.append("@x")\n',
            'DEPS = []\nDEPS += ["@x"]\n',
            'DEPS = []\nDEPS = ["@x"]\n',
            'DEPS = [[]]\nDEPS[0] = "@x"\n',
        ]:
            with self.subTest(build=build):
                _, names = targets_of(build)
                with self.assertRaisesRegex(ValueError, "computed in a way"):
                    value_of(ast.parse("DEPS").body[0].value, names, "deps")

    def test_the_walk_follows_the_build_files_the_tree_keeps_for_repositories(self):
        files = {
            "BUILD": (
                'cc_library(name = "deps", deps = ["@curl", "@brpc//:brpc", "@abseil//absl/strings:str"])\n'
                'cc_binary(name = "typesense-server", srcs = [":deps"], deps = select({\n'
                '    "@platforms//os:linux": ["@elfutils//:libdw"], "//conditions:default": []}))\n'
                'cc_test(name = "tests", deps = ["@googletest//:gtest"])\n'
            ),
            "bazel/curl.BUILD": (
                'cmake(name = "curl", toolchains = ["@rules_perl//:toolchain"], deps = ["@openssl"])\n'
            ),
            "bazel/openssl/BUILD": (
                'genrule(name = "gen", srcs = ["//:gen.pl"], outs = ["gen.c"])\n'
                'cc_library(name = "openssl", hdrs = [":gen"], deps = ["//crypto:core"])\n'
            ),
            "bazel/abseil.BUILD": 'cc_library(name = "unused", deps = ["@never"])\n',
        }
        builds = {
            "curl": {"build_file": "//bazel:curl.BUILD"},
            "openssl": {"build_file": "@//bazel/openssl:BUILD"},
            "abseil": {"build_file": "//bazel:abseil.BUILD"},
        }
        # brpc and elfutils keep BUILD files of their own, and a package of abseil other
        # than its root has its own too: the walk stops at each. A toolchain links nothing,
        # and a test target is not the server.
        self.assertEqual(self.walk(files, builds), {"abseil", "brpc", "curl", "elfutils", "openssl"})

    def test_the_walk_follows_aliases_allocators_and_build_contents(self):
        build = (
            'alias(name = "tls", actual = select({":linux": "@openssl", "//conditions:default": "@boringssl"}))\n'
            'cc_binary(name = "typesense-server", srcs = [":tls"], malloc = "@jemalloc")\n'
        )
        builds = {
            "openssl": {"build_file_content": 'cc_library(name = "openssl", deps = ["@zlib//:zlib"])'},
            "jemalloc": {"build_file_content": 'cc_library(name = "jemalloc")'},
        }
        self.assertEqual(self.walk({"BUILD": build}, builds), {"boringssl", "jemalloc", "openssl", "zlib"})

    def test_a_walk_this_reader_cannot_follow_fails(self):
        server = 'cc_binary(name = "typesense-server", deps = ["@x"])'
        for build, builds, error in [
            ('cc_binary(name = "server")', {}, "declares no target typesense-server"),
            ('cc_binary(name = "typesense-server", deps = ["//lib:x"])', {}, "another package"),
            ('cc_binary(name = "typesense-server", deps = DEPS)', {}, "deps of typesense-server"),
            ('cc_binary(name = "typesense-server", deps = "@x")', {}, "is no list"),
            (server, {"x": {"build_file": "@x//:BUILD"}}, "outside the tree"),
            (server, {"x": {"build_file": "//bazel:x.BUILD"}}, "no bazel/x.BUILD"),
            (
                server,
                {"x": {"build_file": "//b:x", "build_file_content": ""}},
                "a BUILD file and a BUILD content",
            ),
            (
                'cc_binary(name = "typesense-server", deps = ["//external:ssl"])',
                {},
                "binds through //external:ssl",
            ),
            (
                'cc_binary(name = "typesense-server", deps = [":proto"])\ncc_proto_library(name = "proto")',
                {},
                "proto in the BUILD of Typesense is a cc_proto_library",
            ),
        ]:
            with self.subTest(build=build, builds=builds), self.assertRaisesRegex(ValueError, error):
                self.walk({"BUILD": build}, builds)


class TreeNoticeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.files = dict(FILES)

    def config(self):
        return {
            "tree": {
                "target": "typesense-server",
                "components": [
                    {
                        "name": "trie",
                        "source": "https://github.com/upstream/trie",
                        "license": "MIT",
                        "files": {
                            "include/trie.h": credit(MIT),
                            "include/tsl/map.h": credit(self.files["include/tsl/map.h"]),
                            "include/tsl/set.h": credit(self.files["include/tsl/set.h"]),
                        },
                        "text": {"comments": [0]},
                    },
                    {
                        "name": "hash",
                        "source": "https://github.com/upstream/hash",
                        "license": "Unlicense",
                        "files": {
                            "include/hash.hpp": credit(self.files["include/hash.hpp"]),
                            "src/art.cpp": credit(""),
                        },
                        "text": {"url": UPSTREAM},
                    },
                    {
                        "name": "answers",
                        "source": "https://stackoverflow.com",
                        "license": "CC-BY-SA-4.0",
                        "files": {"src/index.cpp": credit("")},
                        "text": {
                            "notice": "Adapted from answers.\n\n- https://stackoverflow.com/a/1 by Someone"
                        },
                    },
                ],
                "own": {
                    "include/tdigest.h": {
                        "credits": credit(self.files["include/tdigest.h"]),
                        "reason": "Typesense's own, citing a paper.",
                    }
                },
            }
        }

    def plan(self, config=None):
        archive = self.directory / "typesense.tar.gz"
        archive.write_bytes(tar_gz(self.files))
        # The corresponding source of the tag, as the plan of the runtime declares it.
        tree = {
            "name": "typesense",
            "file": "typesense-30.2.tar.gz",
            "upstream": "https://github.com/typesense/typesense/archive/v30.2.tar.gz",
            "sha256": "f" * 64,
        }
        cache = Cache(self.directory, {UPSTREAM: b"This is free and unencumbered software.\n"})
        return plan_tree_notices(tree, archive, config or self.config(), cache), archive, cache

    def test_each_component_is_planned_with_its_files_and_the_source_of_its_text(self):
        planned, _, _ = self.plan()
        self.assertEqual(
            planned["archive"],
            {
                "url": "https://github.com/typesense/typesense/archive/v30.2.tar.gz",
                "sha256": "f" * 64,
                "prefix": "typesense-30.2",
            },
        )
        trie, upstream, answers = planned["components"]
        self.assertEqual(trie["files"], ["include/trie.h", "include/tsl/map.h", "include/tsl/set.h"])
        self.assertEqual(trie["text"], {"comments": [0]})
        self.assertEqual(upstream["text"]["url"], UPSTREAM)
        self.assertRegex(upstream["text"]["sha256"], "^[0-9a-f]{64}$")
        self.assertEqual(answers["text"]["notice"][:21], "Adapted from answers.")

    def test_a_compiled_file_with_credits_nobody_reviewed_fails_the_plan(self):
        # A file outside the server, such as a benchmark or a test, is never read.
        self.files["src/collection.cpp"] = "// Ported from Lucene\nvoid f() {}\n"
        with self.assertRaisesRegex(ValueError, "does not review: src/collection.cpp: // Ported from Lucene"):
            self.plan()

    def test_changed_credits_fail_the_plan_until_reviewed_again(self):
        self.files["include/trie.h"] = MIT.replace("MIT License", "Apache License 2.0")
        with self.assertRaisesRegex(ValueError, "credits of include/trie.h changed since its review"):
            self.plan()
        self.files["include/trie.h"] = MIT
        self.files["src/art.cpp"] += "// Derived from libart\n"
        with self.assertRaisesRegex(ValueError, "credits of src/art.cpp changed"):
            self.plan()

    def test_a_file_the_server_no_longer_compiles_fails_the_plan(self):
        config = self.config()
        del self.files["include/tdigest.h"]
        with self.assertRaisesRegex(ValueError, "no longer compiles: include/tdigest.h"):
            self.plan(config)

    def test_an_inconsistent_configuration_fails_the_plan(self):
        cases = []
        twice = self.config()
        twice["tree"]["own"]["include/trie.h"] = {"credits": credit(MIT), "reason": "x"}
        cases.append((twice, "third-party and as Typesense's"))
        repeated = self.config()
        repeated["tree"]["components"][1]["files"]["include/trie.h"] = credit(MIT)
        cases.append((repeated, "lists include/trie.h twice"))
        reasonless = self.config()
        reasonless["tree"]["own"]["include/tdigest.h"]["reason"] = ""
        cases.append((reasonless, "no reason why include/tdigest.h"))
        textless = self.config()
        del textless["tree"]["components"][0]["text"]
        cases.append((textless, "gives trie no text and no reason"))
        both = self.config()
        both["tree"]["components"][0]["gap"] = "unknown"
        cases.append((both, "gives trie a text and a gap"))
        for spec in [
            {"comments": []},
            {"comments": [True]},
            {"comment": 0},
            {"notice": " "},
            {"url": UPSTREAM, "x": 1},
        ]:
            invalid = self.config()
            invalid["tree"]["components"][0]["text"] = spec
            cases.append((invalid, "Invalid license text of trie"))
        missing = self.config()
        missing["tree"]["components"][0]["text"] = {"comments": [3]}
        cases.append((missing, "include/trie.h has no comment 3"))
        for config, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.plan(config)

    def test_a_component_without_a_known_text_names_its_gap(self):
        config = self.config()
        del config["tree"]["components"][0]["text"]
        config["tree"]["components"][0]["gap"] = "the repository publishes no license."
        planned, archive, cache = self.plan(config)
        self.assertEqual(planned["components"][0]["gap"], "the repository publishes no license.")
        text = render_tree(
            planned, lambda row: archive if row["sha256"] == "f" * 64 else cache.content(row), "T"
        )
        self.assertIn("No license text is known: the repository publishes no license.", text)

    def test_the_notice_reproduces_each_distinct_text_once(self):
        planned, archive, cache = self.plan()
        text = render_tree(
            planned,
            lambda row: archive if row["sha256"] == "f" * 64 else cache.content(row),
            "Typesense 30.2",
        )
        self.assertTrue(
            text.startswith("\n# Third-party files in Typesense 30.2\n\nThe server of Typesense 30.2")
        )
        self.assertIn(
            "## trie\n\n- Source: https://github.com/upstream/trie\n"
            "- Files: `include/trie.h`, `include/tsl/map.h`, `include/tsl/set.h`\n- License: MIT\n",
            text,
        )
        # tsl/set.h repeats the comment of tsl/map.h, so only map.h shows it.
        self.assertIn("### include/trie.h\n\n````text\n/**\n * MIT License", text)
        self.assertIn("### include/tsl/map.h\n\n````text\n/**\n * MIT License", text)
        self.assertNotIn("### include/tsl/set.h", text)
        self.assertIn(f"### {UPSTREAM}\n\n````text\nThis is free and unencumbered software.\n````", text)
        self.assertIn("\nAdapted from answers.\n\n- https://stackoverflow.com/a/1 by Someone\n", text)

    def test_the_cache_keeps_the_upstream_texts_of_the_tree(self):
        planned, _, _ = self.plan()
        cache = SourceCache(self.directory / "cache")
        upstream = planned["components"][1]["text"]
        kept = [f"{digest(row['url'])}.json" for row in [planned["archive"], upstream]]
        kept += [f"{row['sha256']}.tar.gz" for row in [planned["archive"], upstream]]
        for name in [*kept, f"{'b' * 64}.tar.gz"]:
            (cache.directory / name).write_text("{}")
        cache.prune([{"components": [], "tree_notices": planned}])
        self.assertEqual(sorted(path.name for path in cache.directory.iterdir()), sorted(kept))

    def test_the_configuration_reviews_each_file_once_with_a_text_or_a_reason(self):
        tree = configuration()["tree"]
        paths = [path for component in tree["components"] for path in component["files"]] + list(tree["own"])
        self.assertEqual(len(paths), len(set(paths)))
        for component in tree["components"]:
            with self.subTest(component=component["name"]):
                self.assertTrue(component["license"] and component["source"].startswith("https://"))
                self.assertEqual(sum(key in component for key in ["text", "gap"]), 1)
                if "url" in component.get("text", {}):
                    self.assertRegex(
                        component["text"]["url"], r"^https://raw\.githubusercontent\.com/.+/[0-9a-f]{40}/"
                    )
        self.assertTrue(all(row["reason"] for row in tree["own"].values()))
        json.dumps(tree)


if __name__ == "__main__":
    unittest.main()
