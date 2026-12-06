"""PHP compiles from the prepared snapshot alone and links only the system's C libraries."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.relocate import relocate_elf
from runtime_packages.php import build_arguments, license_arguments

PACKAGE = {"os": "linux", "extensions": ["imap", "curl"], "shared_extensions": ["xdebug"]}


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


if __name__ == "__main__":
    unittest.main()
