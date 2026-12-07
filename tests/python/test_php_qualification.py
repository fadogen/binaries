"""Exercise FastCGI framing and the final PHP package contract; PHP itself is optional."""

import shutil
import socket
import struct
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from runtime_packages.php_smoke import baseline_cpu, fastcgi_request, ini_option, required_extensions


class PhpQualificationTests(unittest.TestCase):
    def test_fastcgi_executes_the_requested_script_and_collects_split_stdout(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        received = []

        def serve():
            with listener, listener.accept()[0] as stream:
                while True:
                    header = stream.recv(8, socket.MSG_WAITALL)
                    _, kind, request, length, padding, _ = struct.unpack("!BBHHBB", header)
                    received.append((kind, stream.recv(length, socket.MSG_WAITALL) if length else b""))
                    if padding:
                        stream.recv(padding, socket.MSG_WAITALL)
                    if kind == 5 and not length:
                        break
                for kind, content in [
                    (6, b"Content-Type: application/json\r\n\r\n"),
                    (6, b'{"ok":true}'),
                    (3, b"\0" * 8),
                ]:
                    stream.sendall(struct.pack("!BBHHBB", 1, kind, request, len(content), 0, 0) + content)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        try:
            result = fastcgi_request(listener.getsockname()[1], "/folder with spaces/check.php")
            self.assertEqual(result, {"ok": True})
            self.assertTrue(any(b"/folder with spaces/check.php" in content for _, content in received))
        finally:
            server.join(timeout=5)
        self.assertFalse(server.is_alive())

    def test_linux_php_also_runs_on_the_oldest_supported_cpus(self):
        which = {"qemu-x86_64": "/usr/bin/qemu-x86_64", "qemu-aarch64": "/usr/bin/qemu-aarch64"}
        with (
            patch("runtime_packages.php_smoke.shutil.which", which.get),
            patch.dict("os.environ", clear=True),
        ):
            self.assertEqual(
                baseline_cpu({"os": "linux", "arch": "x86_64"}), ["/usr/bin/qemu-x86_64", "-cpu", "Nehalem"]
            )
            self.assertEqual(
                baseline_cpu({"os": "linux", "arch": "arm64"}),
                ["/usr/bin/qemu-aarch64", "-cpu", "cortex-a53"],
            )
            self.assertIsNone(baseline_cpu({"os": "darwin", "arch": "arm64"}))
        with (
            patch("runtime_packages.php_smoke.shutil.which", lambda _: None),
            patch.dict("os.environ", clear=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "install qemu-user"):
                baseline_cpu({"os": "linux", "arch": "x86_64"})
        with patch.dict("os.environ", {"PHP_BASELINE_CPU": "skip"}):
            self.assertIsNone(baseline_cpu({"os": "linux", "arch": "x86_64"}))

    def test_compile_options_are_mapped_to_actual_loaded_module_names(self):
        self.assertEqual(
            required_extensions(["mbregex", "mbstring", "opcache", "pdo_sqlsrv"]),
            {"mbstring", "zend opcache", "pdo_sqlsrv"},
        )

    def test_php_reads_a_windows_short_extension_directory_verbatim(self):
        php = shutil.which("php")
        if php is None:
            self.skipTest("PHP is not installed")
        directory = r"C:\Users\RUNNER~1\AppData\Local\Temp\relocated runtime with spaces\ext"
        result = subprocess.run(
            [php, "-n", "-d", ini_option("extension_dir", directory), "-r", "echo ini_get('extension_dir');"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout, directory)


if __name__ == "__main__":
    unittest.main()
