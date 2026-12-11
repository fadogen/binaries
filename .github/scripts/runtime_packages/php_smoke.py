"""Execute the packaged PHP CLI and FPM/CGI, including their shared extensions."""

import json
import os
import shutil
import socket
import struct
from urllib.request import urlopen

from native_packages.smoke import free_port, require

from .smoke import wait_ready


def required_extensions(extensions):
    aliases = {"mbregex": "mbstring", "opcache": "zend opcache"}
    return {aliases.get(name, name).lower() for name in extensions}


def ini_option(name, value):
    # PHP quotes only -d values starting with a symbol. A raw Windows drive path
    # lets the "~" of the runner's short temporary path act as an INI operator.
    return f'{name}="{value}"'


def fastcgi_request(port, script):
    def record(kind, content):
        return struct.pack("!BBHHBB", 1, kind, 1, len(content), 0, 0) + content

    def encoded_length(length):
        return bytes([length]) if length < 128 else struct.pack("!I", length | 0x80000000)

    parameters = b""
    for name, value in {
        "REQUEST_METHOD": "GET",
        "SCRIPT_FILENAME": str(script),
        "SERVER_PROTOCOL": "HTTP/1.1",
        "GATEWAY_INTERFACE": "CGI/1.1",
        "REDIRECT_STATUS": "1",
    }.items():
        name, value = name.encode(), value.encode()
        parameters += encoded_length(len(name)) + encoded_length(len(value)) + name + value
    with socket.create_connection(("127.0.0.1", port), timeout=10) as stream:
        stream.sendall(
            record(1, struct.pack("!HB5x", 1, 0)) + record(4, parameters) + record(4, b"") + record(5, b"")
        )

        def read(size):
            data = b""
            while len(data) < size:
                chunk = stream.recv(size - len(data))
                require(chunk, "FPM closed before finishing the response")
                data += chunk
            return data

        stdout, stderr = b"", b""
        while True:
            version, kind, request, length, padding, _ = struct.unpack("!BBHHBB", read(8))
            require(version == 1 and request == 1, "Unexpected FastCGI response")
            content = read(length)
            read(padding)
            if kind == 6:
                stdout += content
            elif kind == 7:
                stderr += content
            elif kind == 3:
                require(content == b"\0" * 8 and not stderr, "FPM request failed: " + stderr.decode())
                break
            require(len(stdout) + len(stderr) < 1_000_000, "Unbounded FPM response")
    return parse_cgi(stdout.decode())


def parse_cgi(response):
    headers, separator, content = response.partition("\r\n\r\n")
    if not separator:
        headers, separator, content = response.partition("\n\n")
    require(separator and "Status: 500" not in headers, "Invalid CGI response: " + response[-2000:])
    return json.loads(content)


WINDOWS_EXTENSIONS = [
    "bz2",
    "curl",
    "dba",
    "enchant",
    "exif",
    "ffi",
    "fileinfo",
    "ftp",
    "gd",
    "gettext",
    "gmp",
    "intl",
    "ldap",
    "mbstring",
    "mysqli",
    "odbc",
    "openssl",
    "pdo_mysql",
    "pdo_odbc",
    "pdo_pgsql",
    "pdo_sqlite",
    "pgsql",
    "shmop",
    "soap",
    "sockets",
    "sodium",
    "sqlite3",
    "sysvshm",
    "tidy",
    "xsl",
    "zip",
]


# QEMU models of the oldest CPUs Linux PHP must run on: x86-64-v2 and ARMv8.0.
# A PHP compiled for the build runner's own CPU, with AVX-512 or SVE, dies
# there with SIGILL. Only the Fedora container, which lacks QEMU, skips them.
BASELINE_CPUS = {"x86_64": ("qemu-x86_64", "Nehalem"), "arm64": ("qemu-aarch64", "cortex-a53")}


def baseline_cpu(package):
    """The emulator and CPU model that qualify a Linux package, or None where skipped."""
    if package["os"] != "linux" or os.environ.get("PHP_BASELINE_CPU") == "skip":
        return None
    name, model = BASELINE_CPUS[package["arch"]]
    emulator = shutil.which(name)
    require(emulator, f"{name} is missing: install qemu-user to run PHP on a baseline CPU")
    return [emulator, "-cpu", model]


def php_options(harness, package):
    """The CLI options that load a package's extensions, and the extensions they load."""
    windows = package["os"] == "windows"
    extension_dir = harness.root / ("ext" if windows else "extensions")
    options = ["-n", "-d", ini_option("extension_dir", extension_dir), "-d", "display_errors=stderr"]
    # A package names each PECL extension it adds to PHP: Xdebug everywhere, and
    # Redis on Windows, where the official build leaves it out.
    if windows:
        extensions = WINDOWS_EXTENSIONS + [name for name in ["redis"] if name in package]
        for extension in extensions:
            options += ["-d", f"extension={extension}"]
    else:
        extensions = package["extensions"]
    zend_extensions = [name for name in ["xdebug"] if name in package]
    for extension in zend_extensions:
        options += ["-d", f"zend_extension={extension}"]
    return options, extensions + zend_extensions


def probe_script(harness):
    """Write a script that exercises the build and prints what it found."""
    probe = harness.scratch / "probe.php"
    probe.write_text(
        """<?php
header('Content-Type: application/json');
$database = new PDO('sqlite:"""
        + (harness.scratch / "persistent.sqlite").as_posix()
        + """');
$database->exec('CREATE TABLE IF NOT EXISTS proof (value TEXT)');
if (!$database->query('SELECT COUNT(*) FROM proof')->fetchColumn()) {
    $database->exec("INSERT INTO proof VALUES ('relocated')");
}
echo json_encode([
    'version' => PHP_VERSION,
    'extensions' => array_map('strtolower', get_loaded_extensions()),
    'xdebug' => phpversion('xdebug'),
    'redis' => phpversion('redis'),
    'database' => $database->query('SELECT value FROM proof')->fetchColumn(),
    'intl' => Normalizer::normalize("e\\u{0301}"),
    'sodium' => strlen(sodium_crypto_generichash('qualification')),
    'image' => imagepng(imagecreatetruecolor(2, 2), __DIR__.'/image.png'),
], JSON_THROW_ON_ERROR);
"""
    )
    return probe


def probe_check(package, loaded):
    """The check of what the probe printed, which returns the modules PHP loaded."""
    expected = required_extensions(loaded)

    def check(result):
        require(result["version"] == package["version"], "PHP runtime version differs from the plan")
        missing = expected - set(result["extensions"])
        require(not missing, f"Missing loaded PHP extensions: {sorted(missing)}")
        require(
            result["database"] == "relocated"
            and result["intl"] == "é"
            and result["sodium"] == 32
            and result["image"]
        )
        for extension in ["xdebug", "redis"]:
            if extension in package:
                require(result[extension] == package[extension], f"Wrong {extension} version")
        return sorted(result["extensions"])

    return check


def php(harness, package):
    """Qualify PHP's CLI and FPM, or CGI on Windows, and return the modules the CLI loads."""
    windows = package["os"] == "windows"
    options, loaded = php_options(harness, package)
    probe = probe_script(harness)
    check = probe_check(package, loaded)
    cli = harness.root / ("php-cli.exe" if windows else "php-cli")
    modules = check(json.loads(harness.command([cli, *options, probe])))
    if emulation := baseline_cpu(package):
        check(json.loads(harness.command([*emulation, cli, *options, probe])))
        harness.command([*emulation, harness.root / "php-fpm", *options, "-v"])
    port = free_port()
    if windows:
        arguments = [harness.root / "php-cgi.exe", *options, "-b", f"127.0.0.1:{port}"]
    else:
        config = harness.scratch / "php-fpm.conf"
        config.write_text(
            "[global]\ndaemonize = no\nerror_log = /dev/stderr\n[qualification]\n"
            f"listen = 127.0.0.1:{port}\npm = static\npm.max_children = 1\ncatch_workers_output = yes\n"
        )
        arguments = [harness.root / "php-fpm", *options, "--fpm-config", config]
    for _ in range(2):
        process = harness.start(arguments)
        result = wait_ready(process, lambda: fastcgi_request(port, probe))
        check(result)
        harness.stop(process)
    return modules


# A worker that counts the requests it served, which only one long-lived
# process answering every request can do.
WORKER = """<?php
$served = 0;
$handler = static function () use (&$served): void {
    $served++;
    header('Content-Type: text/plain');
    echo $served;
};
while (frankenphp_handle_request($handler)) {
    gc_collect_cycles();
}
"""

# The module FrankenPHP adds to the PHP it embeds when it runs a script.
FRANKENPHP_MODULES = {"frankenphp-cli"}


def frankenphp_environment(harness, package):
    """The environment that has FrankenPHP's PHP read only a qualification php.ini.

    Before PHP 8.6, `frankenphp php-cli` takes a script or `-r` and nothing
    else, so the options a CLI takes on its command line go to an ini file
    named by PHPRC, and an empty PHP_INI_SCAN_DIR keeps any other one out.
    """
    options, loaded = php_options(harness, package)
    settings = [value for flag, value in zip(options[1::2], options[2::2], strict=True) if flag == "-d"]
    require(options[0] == "-n" and len(settings) * 2 == len(options) - 1, "Unexpected PHP options")
    directory = harness.scratch / "frankenphp-ini"
    directory.mkdir()
    (directory / "php.ini").write_text("".join(f"{setting}\n" for setting in settings))
    environment = {
        "PHPRC": str(directory),
        "PHP_INI_SCAN_DIR": "",
        "XDG_CONFIG_HOME": str(harness.scratch / "config"),
        "XDG_DATA_HOME": str(harness.scratch / "data"),
    }
    if package["os"] == "windows":
        # Caddy keeps its configuration and data under the AppData of Windows.
        environment["APPDATA"] = str(harness.scratch / "appdata")
    return environment, loaded


def octane_release(build_info):
    """The FrankenPHP release Laravel Octane reads from `frankenphp build-info`.

    Octane 2 takes the first line that starts with `dep` and names
    github.com/dunglas/frankenphp, and keeps what follows its last `v`. Below
    its floor it offers to download another FrankenPHP into the project,
    which Fadogen's own binary exists to avoid. SPC builds FrankenPHP from a
    local source tree, so only the release its Caddy module requires names it.
    """
    for line in build_info.splitlines():
        if line.startswith("dep") and "github.com/dunglas/frankenphp" in line:
            return line.strip().rpartition("v")[2]
    return None


def frankenphp(harness, package):
    """Qualify FrankenPHP: its release, its PHP, its extensions and a worker.

    Returns the modules its PHP loads, FrankenPHP's own left out, which
    publication compares with those of the PHP package of the same branch and
    target.
    """
    binary = harness.root / ("frankenphp.exe" if package["os"] == "windows" else "frankenphp")
    environment, loaded = frankenphp_environment(harness, package)
    require(
        f"FrankenPHP v{package['frankenphp']} PHP {package['version']} Caddy"
        in harness.command([binary, "version"], env=environment),
        "FrankenPHP reports another release or another PHP",
    )
    require(
        octane_release(harness.command([binary, "build-info"], env=environment)) == package["frankenphp"],
        "Octane would read another FrankenPHP release from build-info",
    )
    require(
        harness.command([binary, "php-cli", "-r", "echo PHP_VERSION, ' ', PHP_ZTS;"], env=environment)
        == f"{package['version']} 1",
        "FrankenPHP's PHP is another version or is not thread safe",
    )
    probe = probe_script(harness)
    check = probe_check(package, loaded)
    modules = check(json.loads(harness.command([binary, "php-cli", probe], env=environment)))
    if emulation := baseline_cpu(package):
        check(json.loads(harness.command([*emulation, binary, "php-cli", probe], env=environment)))
    site = harness.scratch / "worker-site"
    site.mkdir()
    worker = site / "index.php"
    worker.write_text(WORKER)
    port = free_port()
    # One worker thread, so that both requests reach the same worker.
    process = harness.start(
        [binary, "php-server", "--listen", f"127.0.0.1:{port}", "--root", site, "--worker", f"{worker},1"],
        env=environment,
    )

    def served():
        with urlopen(f"http://127.0.0.1:{port}/", timeout=10) as response:
            return response.read().decode()

    require(wait_ready(process, served) == "1", "The worker did not answer its first request")
    require(served() == "2", "The worker did not keep its state across requests")
    harness.stop(process)
    return [name for name in modules if name not in FRANKENPHP_MODULES]
