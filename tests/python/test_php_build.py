"""PHP compiles from the prepared snapshot alone and links only the system's C libraries."""

import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import write_json
from native_packages.relocate import relocate_elf
from runtime_packages.php import (
    build_arguments,
    complete_licenses,
    extract_bundled_licenses,
    license_arguments,
)

PACKAGE = {"service": "php", "os": "linux", "extensions": ["imap", "curl"], "shared_extensions": ["xdebug"]}


class PhpBuildTests(unittest.TestCase):
    def test_compilation_reads_only_the_prepared_snapshot(self):
        arguments = build_arguments("/test/spc", PACKAGE)
        self.assertEqual(arguments[:3], ["/test/spc", "build:php", "imap,curl"])
        self.assertIn("--build-shared=xdebug", arguments)
        self.assertIn("--no-download", arguments)
        self.assertFalse(any(argument.startswith("--with-added-patch") for argument in arguments))

    def test_licenses_cover_the_built_packages_without_suggestions(self):
        packages = "php-cli,php-fpm,ext-imap,ext-curl,ext-xdebug"
        for os_name, expected in [("linux", f"{packages},llvm-compiler-rt"), ("darwin", packages)]:
            with self.subTest(os=os_name):
                arguments = license_arguments("/test/spc", PACKAGE | {"os": os_name})
                self.assertIn(f"--for-packages={expected}", arguments)
                self.assertIn("--without-suggests", arguments)

    def test_linux_php_cannot_need_a_library_the_system_may_lack(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "extensions").mkdir()
            (root / "php-cli").write_bytes(b"\x7fELF cli")
            (root / "extensions/xdebug.so").write_bytes(b"\x7fELF xdebug")
            needed = {"php-cli": "libcrypt.so.1\nlibc.so.6\n", "xdebug.so": "libc.so.6\n"}

            def run(arguments):
                if arguments[:2] == ["patchelf", "--print-needed"]:
                    return needed[Path(arguments[-1]).name]
                return ""

            with (
                patch("native_packages.relocate.run", side_effect=run),
                self.assertRaisesRegex(ValueError, "libcrypt.so.1"),
            ):
                relocate_elf(root, {}, "x86_64")

    def test_only_the_license_texts_spc_bundles_leave_its_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "spc.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name, content in {
                    "static-php-cli-3.0.0/src/globals/licenses/zlib.txt": b"zlib notice",
                    "static-php-cli-3.0.0/src/globals/scripts/zig-cc.sh": b"script",
                    "../src/globals/licenses/escape.txt": b"outside",
                }.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    tar.addfile(info, io.BytesIO(content))
            extract_bundled_licenses(archive, root / "licenses")
            self.assertEqual([path.name for path in (root / "licenses").iterdir()], ["zlib.txt"])
            self.assertEqual((root / "licenses/zlib.txt").read_bytes(), b"zlib notice")

    def test_bundled_license_texts_spc_skipped_are_added_and_others_refused(self):
        declared = {
            "zlib": {"license-files": ["@/zlib.txt"]},
            "icu": {"license-files": ["@/icu.txt", "@/icu-data.txt"]},
            "libheif": {"license-files": ["COPYING"]},
            "brotli": {},
        }

        def run(arguments, **_):
            name = arguments[2]
            return json.dumps({"name": name, "artifact_name": None, "artifact": {"metadata": declared[name]}})

        def workspace(root, artifacts):
            directory = root / "buildroot/license"
            directory.mkdir(parents=True)
            write_json(directory / "SUMMARY.json", {"artifacts": {name: {} for name in artifacts}})
            (directory / "php-src_LICENSE.txt").write_text("PHP License")
            (root / "spc-licenses").mkdir()
            for name in ["zlib.txt", "icu.txt", "icu-data.txt"]:
                (root / "spc-licenses" / name).write_text(name)
            return directory

        with patch("runtime_packages.php.run", side_effect=run):
            with tempfile.TemporaryDirectory() as temporary:
                directory = workspace(Path(temporary), ["php-src", "zlib", "icu"])
                complete_licenses("/test/spc", Path(temporary), {})
                self.assertEqual((directory / "zlib_LICENSE.txt").read_text(), "zlib.txt")
                self.assertEqual((directory / "icu_LICENSE_1.txt").read_text(), "icu-data.txt")
            for artifact, message in [("libheif", "COPYING for libheif"), ("brotli", "brotli")]:
                with tempfile.TemporaryDirectory() as temporary, self.subTest(artifact=artifact):
                    workspace(Path(temporary), ["php-src", artifact])
                    with self.assertRaisesRegex(ValueError, message):
                        complete_licenses("/test/spc", Path(temporary), {})


if __name__ == "__main__":
    unittest.main()
