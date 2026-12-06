"""Compile PHP from frozen sources, reusing SPC's upstream dependency recipes."""

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

from native_packages.archive import create_archive
from native_packages.common import digest, file_digest, read_json, run, write_json
from native_packages.download import Downloader
from native_packages.planning import archive_name, fingerprint, identity, validate_receipt
from native_packages.relocate import MACHO, binary_files, relocate_elf, sign_macho

from .sources import SourceCache, get_json, request, windows_php_source

# SPC artifacts replaced by planned bytes, keyed by plan component. SPC resolves
# Xdebug through PIE, which also takes pre-releases, while Windows packages use
# the stable PECL release.
PINNED_ARTIFACTS = {"php-src": "php-src", "xdebug": "ext-xdebug"}

# Build tools SPC installs from a prebuilt binary. Nothing they contain is linked
# into PHP; every library is compiled from its source.
HOST_TOOLS = {"pkg-config", "zig"}

# Zig links Linux PHP against glibc 2.17 symbols, so the archive runs on any
# glibc distribution since then and can still load shared extensions.
LINUX_TARGET = "native-native-gnu.2.17"

# SPC's source at its release tag. It carries the license texts SPC ships for
# libraries whose archives lack one.
SPC_SOURCE = "https://github.com/crazywhalecc/static-php-cli/archive/refs/tags/{version}.tar.gz"
BUNDLED_LICENSES = re.compile(r"[A-Za-z0-9][^/]*/src/globals/licenses/([A-Za-z0-9][A-Za-z0-9._-]*\.txt)")

TOKEN_VARIABLES = {"GH_TOKEN", "GITHUB_TOKEN", "GITHUB_USER"}

# The recipe owns the toolchain: an inherited selection would change the build.
TOOLCHAIN_VARIABLES = {"SPC_LIBC", "SPC_TARGET", "SPC_TOOLCHAIN", "SPC_DEFAULT_LDFLAGS"}

# SPC 3.0.0 links macOS with -dead_strip, which drops the PHP functions that only
# extensions call, such as php_get_module_initialized, so Xdebug cannot load.
# An empty value keeps SPC's default from applying.
MACOS_LDFLAGS = ""


def php_packager_digest():
    folder = Path(__file__).parent
    return digest(
        {
            name: file_digest(path)
            for name, path in {
                "php.py": folder / "php.py",
                "archive.py": folder.parent / "native_packages/archive.py",
                "download.py": folder.parent / "native_packages/download.py",
                "common.py": folder.parent / "native_packages/common.py",
                "relocate.py": folder.parent / "native_packages/relocate.py",
                "entitlements": folder.parent / "entitlements-php.plist",
            }.items()
        }
    )


def supported_branches(document, configured):
    supported = document.get("8", {}).get("supported_versions")
    if (
        not isinstance(supported, list)
        or not supported
        or not all(isinstance(item, str) and re.fullmatch(r"[0-9]+\.[0-9]+", item) for item in supported)
    ):
        raise ValueError("PHP.net did not return a valid supported-version list")
    selected = [version for version in configured if version in supported]
    if not selected:
        raise ValueError("No configured PHP branch is maintained; review the support policy")
    return selected


def latest_pecl(name):
    with urlopen(request(f"https://pecl.php.net/rest/r/{name}/stable.txt"), timeout=60) as response:
        version = response.read().decode().strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError(f"Invalid stable PECL release for {name}")
    return version


def php_plan(config, targets, cache):
    branches = supported_branches(
        get_json("https://www.php.net/releases/index.php?json"), config["supported"]
    )
    windows = get_json("https://windows.php.net/downloads/releases/releases.json")
    cache = SourceCache(cache)
    xdebug, redis = latest_pecl("xdebug"), latest_pecl("redis")
    spc_version = config["spc"]["version"]
    spc_source = {
        "name": "spc-source",
        "version": spc_version,
        **cache.source(SPC_SOURCE.format(version=spc_version)),
    }
    packages = []
    for major in branches:
        release = get_json(f"https://www.php.net/releases/index.php?json&version={major}")
        version = release["version"]
        if not re.fullmatch(re.escape(major) + r"\.[0-9]+", version):
            raise ValueError("PHP.net returned a release outside the requested branch")
        source = next(row for row in release["source"] if row["filename"] == f"php-{version}.tar.xz")
        if not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", "")):
            raise ValueError("PHP.net did not provide a source checksum")
        for target in targets:
            package = {
                "service": "php",
                "major": major,
                "version": version,
                "releaseDate": release["date"],
                "os": target["os"],
                "arch": target["arch"],
                "runner": target["runner"],
                "packager": php_packager_digest(),
            }
            if target["os"] == "windows":
                php = windows_php_source(windows, major)
                package.update(
                    engine="vendor", version=php["version"], runner="windows-2025", xdebug=xdebug, redis=redis
                )
                package["releaseDate"] = windows[major][f"nts-{php['abi']}-x64"]["mtime"]
                abi = php["abi"]
                xdebug_url = f"https://xdebug.org/files/php_xdebug-{xdebug}-{major}-nts-{abi}-x86_64.dll"
                redis_url = f"https://downloads.php.net/~windows/pecl/releases/redis/{redis}/php_redis-{redis}-{major}-nts-{abi}-x64.zip"
                # Missing extensions are a failed plan, never a silently reduced package.
                package["components"] = [
                    php,
                    {"name": "xdebug", "version": xdebug, **cache.source(xdebug_url)},
                    {"name": "redis", "version": redis, **cache.source(redis_url)},
                ]
            else:
                os_name = "macos" if target["os"] == "darwin" else "linux"
                arch = "aarch64" if target["arch"] == "arm64" else "x86_64"
                tool = config["spc"]["assets"][f"spc-{os_name}-{arch}.tar.gz"]
                package.update(
                    engine="spc",
                    extensions=config["extensions"],
                    shared_extensions=config["shared_extensions"],
                    xdebug=xdebug,
                )
                xdebug_url = f"https://xdebug.org/files/xdebug-{xdebug}.tgz"
                package["components"] = [
                    {
                        "name": "php-src",
                        "version": version,
                        "url": f"https://www.php.net/distributions/{source['filename']}",
                        "sha256": source["sha256"],
                    },
                    {"name": "xdebug", "version": xdebug, **cache.source(xdebug_url)},
                    {"name": "spc", "version": spc_version, **tool},
                    spc_source,
                    {
                        "name": "recipe",
                        "sha256": digest(
                            {
                                "extensions": config["extensions"],
                                "shared_extensions": config["shared_extensions"],
                            }
                        ),
                    },
                ]
            package["deps"] = fingerprint(package)
            package["id"] = identity(package)
            package["filename"] = archive_name(package, package["deps"])
            packages.append(package)
    return {"packages": packages, "supported": branches, "tools": ["php"]}


def spc_packages(package):
    return [
        "php-cli",
        "php-fpm",
        *(f"ext-{name}" for name in package["extensions"] + package["shared_extensions"]),
    ]


def download_arguments(spc, package):
    pinned = [item for item in package["components"] if item["name"] in PINNED_ARTIFACTS]
    return [
        str(spc),
        "download",
        "--for-packages=" + ",".join(spc_packages(package)),
        *(f"--custom-url={PINNED_ARTIFACTS[item['name']]}:{item['url']}" for item in pinned),
        "--without-suggests",
        # A failed source never falls back to a prebuilt library.
        "--source-only",
        # Declared mirrors are skipped: they can hold an older release than upstream.
        "--no-alt",
        "--retry=2",
    ]


def toolchain_download_arguments(spc):
    # Zig's compiler runtime, built and linked on Linux. SPC resolves its archive
    # from the installed Zig, so it downloads after the doctor installs Zig.
    return [str(spc), "download", "llvm-compiler-rt", "--source-only", "--no-alt", "--retry=2"]


def doctor_arguments(spc):
    # System changes are confined to disposable GitHub runners. Local qualification
    # never installs compiler prerequisites implicitly.
    fix = "--auto-fix" if os.environ.get("GITHUB_ACTIONS") == "true" else "--auto-fix=never"
    return [str(spc), "doctor", fix]


def download_lock(downloads):
    downloads = Path(downloads).resolve()
    cache = read_json(downloads / ".cache.json")
    if not isinstance(cache, dict) or not cache:
        raise ValueError("SPC did not produce a download lock")
    entries = []
    for name, record in sorted(cache.items()):
        if not isinstance(record, dict):
            raise ValueError(f"SPC lock entry {name} is malformed")
        if record.get("source") is not None:
            entries.append((name, "source", None, record["source"]))
        binaries = record.get("binary") or {}
        if not isinstance(binaries, dict):
            raise ValueError(f"SPC lock entry {name} is malformed")
        for platform, entry in sorted(binaries.items()):
            entries.append((name, "binary", platform, entry))
    for name, kind, platform, entry in entries:
        if (
            not isinstance(entry, dict)
            or entry.get("lock_type") != kind
            or (kind == "binary" and entry.get("platform") != platform)
        ):
            raise ValueError(f"SPC lock entry {name} is malformed")
    return entries


def source_snapshot(downloads):
    downloads = Path(downloads).resolve()
    sources = []
    for name, kind, _, entry in download_lock(downloads):
        path = (downloads / (entry.get("filename") or entry.get("dirname") or "")).resolve()
        if not path.is_relative_to(downloads) or path == downloads:
            raise ValueError("SPC lock points outside its downloads directory")
        if entry["cache_type"] in ["archive", "file"]:
            if hashlib.sha1(path.read_bytes()).hexdigest() != entry.get("hash"):
                raise ValueError(f"SPC lock does not describe the downloaded {name}")
            checksum = file_digest(path)
        elif entry["cache_type"] == "git":
            if run(
                [
                    "git",
                    "-C",
                    path,
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ]
            ).strip():
                raise ValueError("SPC Git source differs from its committed tree")
            commit = run(["git", "-C", path, "rev-parse", "HEAD"]).strip()
            if commit != entry.get("hash"):
                raise ValueError(f"SPC lock does not describe the downloaded {name}")
            checksum = digest({"commit": commit})
        else:
            raise ValueError("SPC download must be an archive, a file or a committed Git tree")
        version = entry.get("version")
        if version is not None and not isinstance(version, str):
            raise ValueError(f"SPC lock entry {name} has an invalid version")
        sources.append({"name": name, "kind": kind, "version": version, "sha256": checksum})
    return sources


def json_document(text):
    """Parse the JSON document a command prints after its log lines."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("{"):
            return json.loads("".join(lines[index:]))
    raise ValueError("Command printed no JSON document")


def declared_artifacts(spc, names, workspace, env):
    declared = {}
    for name in names:
        info = json_document(run([spc, "dev:info", name, "--json"], cwd=workspace, env=env))
        if (
            info.get("name") != name
            or info.get("artifact_name") not in [None, name]
            or not isinstance(info.get("artifact"), dict)
        ):
            raise ValueError(f"SPC declares no artifact named {name}")
        declared[name] = info["artifact"]
    return declared


def custom_download(config):
    return config == "custom" or (isinstance(config, dict) and config.get("type") == "custom")


def check_provenance(package, lock, declared):
    """Accept only downloads from the primary location SPC declares for each artifact."""
    pinned = {
        PINNED_ARTIFACTS[item["name"]]: item["url"]
        for item in package["components"]
        if item["name"] in PINNED_ARTIFACTS
    }
    for name, kind, platform, entry in lock:
        config = entry.get("config")
        if name in pinned:
            if kind != "source" or entry["cache_type"] != "archive" or config != {"url": pinned[name]}:
                raise ValueError(f"SPC did not download {name} from its planned URL")
            continue
        if kind == "binary" and name not in HOST_TOOLS:
            raise ValueError(f"SPC took a prebuilt {name} instead of compiling its source")
        artifact = declared[name]
        expected, mirror = artifact.get(kind), artifact.get(f"{kind}-mirror")
        if kind == "binary":
            expected = expected.get(platform) if isinstance(expected, dict) else None
            mirror = mirror.get(platform) if isinstance(mirror, dict) else None
        if expected is None:
            raise ValueError(f"SPC declares no {kind} for {name}")
        if mirror is not None and config == mirror:
            raise ValueError(f"SPC downloaded {name} from a mirror instead of upstream")
        if not custom_download(expected) and config != expected:
            raise ValueError(f"SPC downloaded {name} from a location it does not declare")
    missing = set(pinned) - {name for name, kind, _, _ in lock if kind == "source"}
    if missing:
        raise ValueError("SPC did not download " + ", ".join(sorted(missing)))


def resolved_package(package, sources):
    if not sources or not isinstance(sources, list):
        raise ValueError("Missing PHP source snapshot")
    keys = set()
    for source in sources:
        key = (source.get("name"), source.get("kind"))
        version = source.get("version")
        if (
            not isinstance(key[0], str)
            or key[1] not in ["source", "binary"]
            or key in keys
            or not (version is None or isinstance(version, str))
            or not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", ""))
        ):
            raise ValueError("Invalid or duplicate PHP source fingerprint")
        keys.add(key)
    return package | {"sources": sources, "deps": digest({"base": fingerprint(package), "sources": sources})}


def environment(package, *, github_token):
    result = {
        key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES | TOOLCHAIN_VARIABLES
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if github_token and token:
        result["GITHUB_TOKEN"] = token
    if package["os"] == "linux":
        result["SPC_TARGET"] = LINUX_TARGET
    else:
        result["SPC_DEFAULT_LDFLAGS"] = MACOS_LDFLAGS
    return result


def prepare(package, workspace, cache):
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP recipe changed after planning")
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    tool = next(row for row in package["components"] if row["name"] == "spc")
    archive = Downloader(cache).fetch(tool["url"], tool["sha256"])
    with tarfile.open(archive) as tar:
        if tar.getnames() != ["spc"]:
            raise ValueError("SPC release archive has an unexpected layout")
        tar.extractall(workspace, filter="data")
    source = next(row for row in package["components"] if row["name"] == "spc-source")
    extract_bundled_licenses(
        Downloader(cache).fetch(source["url"], source["sha256"]), workspace / "spc-licenses"
    )
    spc = workspace / "spc"
    if not re.search(rf"(?<![\w.]){re.escape(tool['version'])}(?![\w.])", run([spc, "--version"])):
        raise ValueError("SPC version differs from its pinned release")
    # GitHub's API rate limit needs the token, but SPC also sends it to some
    # other hosts, compiler-rt's among them, so only these commands get it.
    authenticated = environment(package, github_token=True)
    anonymous = environment(package, github_token=False)
    # The doctor installs Zig and pkg-config into the workspace from SPC's
    # recipes; they are downloads like any source and enter the snapshot.
    subprocess.run(doctor_arguments(spc), cwd=workspace, env=authenticated, check=True)
    subprocess.run(download_arguments(spc, package), cwd=workspace, env=authenticated, check=True)
    if package["os"] == "linux":
        subprocess.run(toolchain_download_arguments(spc), cwd=workspace, env=anonymous, check=True)
    lock = download_lock(workspace / "downloads")
    names = sorted({name for name, *_ in lock} - set(PINNED_ARTIFACTS.values()))
    check_provenance(package, lock, declared_artifacts(spc, names, workspace, anonymous))
    sources = source_snapshot(workspace / "downloads")
    check_pinned_sources(package, sources)
    return resolved_package(package, sources)


def extract_bundled_licenses(archive, destination):
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            match = BUNDLED_LICENSES.fullmatch(member.name)
            if match and member.isfile():
                (destination / match.group(1)).write_bytes(tar.extractfile(member).read())
    if not any(destination.iterdir()):
        raise ValueError("SPC source carries no bundled license text")


def complete_licenses(spc, workspace, env):
    """Add the license texts SPC bundles and refuse an artifact left without one.

    SPC 3.0.0 resolves a bundled text, declared as `@/name.txt`, to a path inside
    its phar that it then treats as relative, so it skips the text with a warning.
    """
    directory = workspace / "buildroot/license"
    artifacts = read_json(directory / "SUMMARY.json").get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("SPC dumped no license summary")
    for name in sorted(artifacts):
        if any(directory.glob(f"{glob.escape(name)}_LICENSE*.txt")):
            continue
        metadata = declared_artifacts(spc, [name], workspace, env)[name].get("metadata") or {}
        files = metadata.get("license-files") or []
        files = [files] if isinstance(files, str) else files
        for index, declared in enumerate(files):
            bundled = workspace / "spc-licenses" / declared.removeprefix("@/")
            if not declared.startswith("@/") or not bundled.is_file():
                raise ValueError(f"SPC found no license text {declared} for {name}")
            suffix = "" if len(files) == 1 else f"_{index}"
            shutil.copyfile(bundled, directory / f"{name}_LICENSE{suffix}.txt")
        if not files:
            raise ValueError(f"SPC declares no license text for {name}")


def check_pinned_sources(package, sources):
    downloaded = {row["name"]: row["sha256"] for row in sources if row["kind"] == "source"}
    for item in package["components"]:
        if (
            item["name"] in PINNED_ARTIFACTS
            and downloaded.get(PINNED_ARTIFACTS[item["name"]]) != item["sha256"]
        ):
            raise ValueError(f"Downloaded {item['name']} differs from its planned checksum")


def build_arguments(spc, package):
    return [
        str(spc),
        "build:php",
        ",".join(package["extensions"]),
        "--build-cli",
        "--build-fpm",
        "--build-shared=" + ",".join(package["shared_extensions"]),
        # Compilation reads only the prepared snapshot.
        "--no-download",
    ]


def license_arguments(spc, package):
    toolchain = ["llvm-compiler-rt"] if package["os"] == "linux" else []
    return [
        str(spc),
        "dump-license",
        "--for-packages=" + ",".join(spc_packages(package) + toolchain),
        "--without-suggests",
    ]


def build_native(package, workspace, output, *, signing_identity="-", keychain=None):
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP packager changed after planning")
    workspace, output = Path(workspace).resolve(), Path(output).resolve()
    if source_snapshot(workspace / "downloads") != package["sources"]:
        raise ValueError("PHP source bytes changed after preparation")
    spc = workspace / "spc"
    env = environment(package, github_token=False)
    subprocess.run(build_arguments(spc, package), cwd=workspace, env=env, check=True)
    subprocess.run(license_arguments(spc, package), cwd=workspace, env=env, check=True)
    complete_licenses(spc, workspace, env)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = Path(temporary)
        for old, new in [("php", "php-cli"), ("php-fpm", "php-fpm")]:
            shutil.copy2(workspace / "buildroot/bin" / old, root / new)
        modules = sorted((workspace / "buildroot/modules").glob("*.so"))
        if sorted(path.stem for path in modules) != sorted(package["shared_extensions"]):
            raise ValueError("SPC built a different set of shared PHP extensions")
        extensions = root / "extensions"
        extensions.mkdir()
        for source in modules:
            shutil.copy2(source, extensions / source.name)
        shutil.copytree(workspace / "buildroot/license", root / "license")
        if package["os"] == "linux":
            relocate_elf(root, {}, package["arch"])
        write_json(root / "PROVENANCE.json", package)
        if package["os"] == "darwin":
            sign_macho(root, signing_identity, keychain)
            entitlements = Path(__file__).parent.parent / "entitlements-php.plist"
            for binary in [root / "php-cli", root / "php-fpm"]:
                arguments = [
                    "codesign",
                    "--force",
                    "--sign",
                    signing_identity,
                    "--entitlements",
                    entitlements,
                ]
                arguments += (
                    ["--timestamp=none"]
                    if signing_identity == "-"
                    else ["--timestamp", "--options", "runtime"]
                )
                if keychain:
                    arguments += ["--keychain", keychain]
                run([*arguments, binary])
            for binary in binary_files(root, MACHO):
                run(["codesign", "--verify", "--strict", binary])
        archive = output / package["filename"]
        create_archive(root, archive, ".")
    return finish_archive(package, archive)


def finish_archive(package, archive):
    checksum = file_digest(archive)
    archive = archive.rename(archive.parent / archive_name(package, checksum))
    return package | {"filename": archive.name, "sha256": checksum, "bytes": archive.stat().st_size}


def build_windows(package, output, cache):
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP packager changed after planning")
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    downloader = Downloader(cache)
    sources = {item["name"]: downloader.fetch(item["url"], item["sha256"]) for item in package["components"]}
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = Path(temporary) / f"php-{package['version']}"
        with zipfile.ZipFile(sources["php"]) as archive:
            for member in archive.infolist():
                path = PurePosixPath(member.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in member.filename
                    or ":" in member.filename
                ):
                    raise ValueError("Windows PHP archive escapes its root")
            archive.extractall(root)
        if not (root / "php.exe").is_file() or not (root / "php-cgi.exe").is_file():
            raise ValueError("Windows PHP archive is missing CLI or CGI")
        (root / "php.exe").rename(root / "php-cli.exe")
        shutil.rmtree(root / "dev", ignore_errors=False)
        shutil.copyfile(sources["xdebug"], root / "ext/php_xdebug.dll")
        with zipfile.ZipFile(sources["redis"]) as archive:
            matches = [name for name in archive.namelist() if Path(name).name == "php_redis.dll"]
            if len(matches) != 1:
                raise ValueError("Redis extension archive must contain exactly one DLL")
            (root / "ext/php_redis.dll").write_bytes(archive.read(matches[0]))
        write_json(root / "PROVENANCE.json", package)
        archive = output / package["filename"]
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zipped:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    info = zipfile.ZipInfo(
                        str(path.relative_to(root.parent)).replace("\\", "/"), (1980, 1, 1, 0, 0, 0)
                    )
                    info.compress_type = zipfile.ZIP_DEFLATED
                    zipped.writestr(info, path.read_bytes())
    return finish_archive(package, archive)


def validate_php_receipt(base, receipt, *, verified=True):
    expected = resolved_package(base, receipt.get("sources")) if base["engine"] == "spc" else base
    validate_receipt(expected, receipt, verified=verified)
    return expected
