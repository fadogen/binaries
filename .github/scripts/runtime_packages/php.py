"""Compile PHP from frozen sources, reusing SPC's upstream dependency recipes."""

import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from xml.etree import ElementTree

from native_packages.archive import create_archive
from native_packages.common import digest, file_digest, read_json, run, write_json
from native_packages.copyleft import MIRROR, SOURCE_KEY, file_name, source_key
from native_packages.download import Downloader
from native_packages.planning import archive_name, fingerprint, identity, validate_receipt
from native_packages.relocate import MACHO, binary_files, relocate_elf, sign_macho
from native_packages.vendor import published

from .sources import SourceCache, get_json, request, windows_php_source

# SPC artifacts replaced by planned bytes, keyed by plan component. SPC resolves
# Xdebug through PIE, which also takes pre-releases, while Windows packages use
# the stable PECL release.
PINNED_ARTIFACTS = {"php-src": "php-src", "xdebug": "ext-xdebug"}

# Build tools SPC installs from a prebuilt binary. Nothing they contain is linked
# into PHP; every library is compiled from its source. Go's runtime and standard
# library do link into FrankenPHP, and their license texts ship with it.
HOST_TOOLS = {"pkg-config", "zig", "go-xcaddy"}

# The services this recipe compiles: PHP's CLI and FPM, and FrankenPHP, a second
# build of the same branch with thread safety, which FrankenPHP requires.
COMPILED = {"php", "frankenphp"}

# License texts at the root of a Go module.
GO_LICENSE_FILE = re.compile(r"(?:LICEN[CS]E|COPYING|NOTICE|PATENTS)(?:[._-][A-Za-z0-9._-]*)?", re.IGNORECASE)
# The header of every GNU license. Go links each module statically: PHP cannot be
# combined with the GPL or the AGPL, and the LGPL would ask for the module's
# corresponding source and the means to relink, which no Go build offers.
GO_GNU_LICENSE = re.compile(r"GNU (?:AFFERO |LESSER |LIBRARY )?GENERAL PUBLIC LICENSE\s+Version")

# Zig links Linux PHP against glibc 2.17 symbols, so the archive runs on any
# glibc distribution since then and can still load shared extensions. The
# architecture is named: a native one also makes Zig compile for the build
# runner's own CPU model, whose AVX-512 or SVE most machines lack.
LINUX_TARGETS = {"x86_64": "x86_64-linux-gnu.2.17", "arm64": "aarch64-linux-gnu.2.17"}

# SPC's source at its release tag. It carries the license texts SPC ships for
# libraries whose archives lack one.
SPC_SOURCE = "https://github.com/crazywhalecc/static-php-cli/archive/refs/tags/{version}.tar.gz"
BUNDLED_LICENSES = re.compile(r"[A-Za-z0-9][^/]*/src/globals/licenses/([A-Za-z0-9][A-Za-z0-9._-]*\.txt)")

# PHP's license cannot be combined with the GPL or the AGPL. The LGPL can.
STRONG_COPYLEFT = re.compile(r"A?GPL-[0-9][A-Za-z0-9.+-]*", re.IGNORECASE)

# A version SPC locks reads as its numbers, whatever separates them, then an
# optional pre-release tag: `v1.2.1`, `curl-8_23_0`, `release-77-1`, `3.2.17RC1`.
# A whole locked version: a name prefix, numbers, then a pre-release tag or a
# release marker such as libsodium's "-RELEASE". Any other suffix is unordered.
VERSION = re.compile(
    r"[^0-9]*([0-9]+(?:[._-][0-9]+)*)"
    r"(?:[._-]?(dev|alpha|beta|pre|rc|a|b)[._-]?([0-9]*)|[._-](?:release|stable|final))?",
    re.IGNORECASE,
)
PRERELEASES = ["dev", "alpha", "beta", "pre", "rc"]

TOKEN_VARIABLES = {"GH_TOKEN", "GITHUB_TOKEN", "GITHUB_USER"}

# The recipe owns the toolchain: an inherited selection would change the build.
TOOLCHAIN_VARIABLES = {
    "SPC_LIBC",
    "SPC_TARGET",
    "SPC_TOOLCHAIN",
    "SPC_DEFAULT_LDFLAGS",
    "SPC_EXTRA_PHP_VARS",
    "SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES",
    "SPC_CMD_VAR_FRANKENPHP_GO_TAGS",
}

# SPC's env.ini adds the Caddy modules of Mercure and Vulcain to every FrankenPHP.
# Both are under the AGPL, which PHP cannot be combined with, and Octane needs
# neither: its Caddyfile names Mercure only when the application configures a hub.
# Caddy keeps the Brotli encoder that Caddyfile asks for, and the `nomercure` tag
# leaves out the Mercure hub FrankenPHP itself would link.
FRANKENPHP_XCADDY_MODULES = "--with github.com/dunglas/caddy-cbrotli"
FRANKENPHP_GO_TAGS = "nomercure"

# PHP 8.6's configure defines HAVE_EPOLL_PWAIT2 when the headers declare
# epoll_pwait2, even after the link test failed. Zig's glibc headers declare it,
# but glibc 2.17 lacks it: it came with 2.35. Presetting the probe makes PHP
# wait with epoll_wait, which it also falls back to at runtime.
LINUX_CONFIGURE_VARIABLES = "ac_cv_have_decl_epoll_pwait2=no"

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


def release_numbers(version):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version or ""):
        raise ValueError(f"Invalid PHP version in a PECL release: {version}")
    return tuple(int(part) for part in version.split("."))


def declared_php_range(document):
    """The lowest and highest PHP a PECL package.xml declares, the highest None when unbounded."""
    php = ElementTree.fromstring(document).find(
        "{*}dependencies/{*}required/{*}php",
    )
    if php is None or php.find("{*}min") is None:
        raise ValueError("PECL release declares no minimum PHP version")
    highest = php.find("{*}max")
    return (
        release_numbers(php.find("{*}min").text),
        None if highest is None else release_numbers(highest.text),
    )


def pecl_php_range(name, version):
    url = f"https://pecl.php.net/rest/r/{name}/package.{version}.xml"
    with urlopen(request(url), timeout=60) as response:
        return declared_php_range(response.read())


def supports_branch(php_range, branch):
    """Whether a release declaring this PHP range supports the minor version `branch`."""
    lowest, highest = php_range
    minor = release_numbers(branch)
    return lowest[:2] <= minor and (highest is None or minor <= highest[:2])


def shipped_branches(name, available):
    """The PHP branches a PECL extension ships for, out of those it was checked on.

    Its publisher supports a new PHP branch some time after the branch's release,
    so the extension may be missing on the branches newer than every branch it
    ships for. Missing anywhere else, or everywhere, is a failed plan, never a
    silently reduced package.
    """
    shipped = [branch for branch, present in available.items() if present]
    if available and not shipped:
        raise ValueError(f"{name} is available for no supported PHP branch")
    newest = max(map(release_numbers, shipped), default=())
    gaps = [branch for branch in available if branch not in shipped and release_numbers(branch) < newest]
    if gaps:
        raise ValueError(f"{name} is missing for PHP {', '.join(gaps)}")
    return shipped


def incompatible_releases(config, branch):
    """The extension releases php.json records as failing to compile on `branch`.

    The branch leaves such an extension out while SPC still resolves the
    recorded release, and compiles it again from its next release on. Like a
    missing DLL, a recorded extension may only be missing on the newest branches.
    """
    recorded = config["incompatible"]
    unsupported = sorted(set(recorded) - set(config["supported"]))
    if unsupported:
        raise ValueError(
            f"php.json records incompatible releases for unsupported PHP {', '.join(unsupported)}"
        )
    for name in sorted({name for releases in recorded.values() for name in releases}):
        if name not in config["extensions"]:
            raise ValueError(f"php.json records an incompatible release of {name}, which no build compiles")
        shipped_branches(name, {major: name not in recorded.get(major, {}) for major in config["supported"]})
    releases = recorded.get(branch, {})
    for name, release in releases.items():
        if not isinstance(release, str) or not release.strip():
            raise ValueError(f"php.json records no release for the incompatible {name}")
    return dict(sorted(releases.items()))


def windows_dlls(windows, branches, releases):
    """The PECL DLLs of each branch's Windows package, keyed by extension name.

    `releases` holds each extension's stable release and the branches it supports.
    """
    abi = {major: windows_php_source(windows, major)["abi"] for major in branches}
    urls = {
        "xdebug": "https://xdebug.org/files/php_xdebug-{release}-{major}-nts-{abi}-x86_64.dll",
        "redis": "https://downloads.php.net/~windows/pecl/releases/redis/{release}/php_redis-{release}-{major}-nts-{abi}-x64.zip",
    }
    dlls = {major: {} for major in branches}
    for name, (release, supported) in releases.items():
        url = {major: urls[name].format(release=release, major=major, abi=abi[major]) for major in supported}
        for major in shipped_branches(
            f"The {name} DLL", {major: published(url[major]) for major in supported}
        ):
            dlls[major][name] = (release, url[major])
    return dlls


def php_plan(config, targets, cache):
    branches = supported_branches(
        get_json("https://www.php.net/releases/index.php?json"), config["supported"]
    )
    windows = get_json("https://windows.php.net/downloads/releases/releases.json")
    cache = SourceCache(cache)
    xdebug, redis = latest_pecl("xdebug"), latest_pecl("redis")
    # A new PHP branch ships before the stable Xdebug declares it, and the plan
    # adds Xdebug to that branch once a stable release does.
    xdebug_php = pecl_php_range("xdebug", xdebug)
    xdebug_branches = shipped_branches(
        "Xdebug", {major: supports_branch(xdebug_php, major) for major in branches}
    )
    if any(target["os"] == "windows" for target in targets):
        dlls = windows_dlls(
            windows, branches, {"xdebug": (xdebug, xdebug_branches), "redis": (redis, branches)}
        )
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
        with_xdebug = major in xdebug_branches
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
                # The package names each DLL it carries, and the catalogue repeats them.
                package.update(engine="vendor", version=php["version"], runner="windows-2025")
                package.update({name: release for name, (release, _) in dlls[major].items()})
                package["releaseDate"] = windows[major][f"nts-{php['abi']}-x64"]["mtime"]
                package["components"] = [
                    php,
                    *(
                        {"name": name, "version": release, **cache.source(url)}
                        for name, (release, url) in dlls[major].items()
                    ),
                ]
            else:
                os_name = "macos" if target["os"] == "darwin" else "linux"
                arch = "aarch64" if target["arch"] == "arm64" else "x86_64"
                tool = config["spc"]["assets"][f"spc-{os_name}-{arch}.tar.gz"]
                shared_extensions = [
                    name for name in config["shared_extensions"] if name != "xdebug" or with_xdebug
                ]
                incompatible = incompatible_releases(config, major)
                package.update(
                    engine="spc",
                    extensions=config["extensions"],
                    shared_extensions=shared_extensions,
                    incompatible=incompatible,
                    licenses=config["licenses"],
                    downgrades=config["downgrades"],
                )
                if with_xdebug:
                    package["xdebug"] = xdebug
                xdebug_url = f"https://xdebug.org/files/xdebug-{xdebug}.tgz"
                package["components"] = [
                    {
                        "name": "php-src",
                        "version": version,
                        "url": f"https://www.php.net/distributions/{source['filename']}",
                        "sha256": source["sha256"],
                    },
                    *(
                        [{"name": "xdebug", "version": xdebug, **cache.source(xdebug_url)}]
                        if with_xdebug
                        else []
                    ),
                    {"name": "spc", "version": spc_version, **tool},
                    spc_source,
                    {
                        "name": "recipe",
                        # The license table decides whether a build may be published.
                        "sha256": digest(
                            {
                                "extensions": config["extensions"],
                                "shared_extensions": shared_extensions,
                                "incompatible": incompatible,
                                "licenses": config["licenses"],
                            }
                        ),
                    },
                ]
            packages.append(planned(package))
            if package["engine"] == "spc":
                packages.append(planned(frankenphp_package(package, config["frankenphp"])))
    return {"packages": packages, "supported": branches, "tools": ["php", "frankenphp"]}


def planned(package):
    package["deps"] = fingerprint(package)
    package["id"] = identity(package)
    package["filename"] = archive_name(package, package["deps"])
    return package


def frankenphp_package(php, frankenphp):
    """The FrankenPHP of a branch and Unix target, from the recipe of its PHP package.

    `frankenphp` names the oldest FrankenPHP release the build accepts, the
    packages it builds in, whose absence FrankenPHP would only note with a tag,
    and the extensions of PHP it leaves out because SPC refuses them in a
    thread safe build.
    """
    if (
        not isinstance(frankenphp.get("minimum"), str)
        or version_key(frankenphp["minimum"]) is None
        or not all(
            isinstance(frankenphp.get(key), list)
            and all(isinstance(name, str) and name for name in frankenphp[key])
            for key in ["packages", "without"]
        )
    ):
        raise ValueError("php.json describes no valid FrankenPHP build")
    without = frankenphp["without"]
    if len(set(without)) != len(without) or not set(without) <= set(php["extensions"]):
        raise ValueError("FrankenPHP leaves out an extension its PHP does not build, or one twice")
    package = {key: value for key, value in php.items() if key not in ["deps", "id", "filename"]}
    components = []
    for component in php["components"]:
        if component["name"] == "recipe":
            component = {
                "name": "recipe",
                "sha256": digest({"php": component["sha256"], "frankenphp": frankenphp}),
            }
        components.append(dict(component))
    return package | {
        "service": "frankenphp",
        "frankenphp_minimum": frankenphp["minimum"],
        "packages": list(frankenphp["packages"]),
        "extensions": [name for name in php["extensions"] if name not in without],
        "without": list(without),
        "components": components,
    }


def spc_packages(package):
    if package["service"] == "frankenphp":
        sapis = ["frankenphp", *package["packages"]]
    else:
        sapis = ["php-cli", "php-fpm"]
    return [*sapis, *(f"ext-{name}" for name in package["extensions"] + package["shared_extensions"])]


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


# SPC exits with this code when a download site fails, after curl's own retries.
# ftp.gnu.org refuses connections for minutes at a time, so a failed download
# waits and runs again before the target gives up.
DOWNLOAD_ERROR = 75
DOWNLOAD_WAITS = (60, 180)


def spc_download(arguments, workspace, env, *, sleep=time.sleep):
    for wait in (*DOWNLOAD_WAITS, None):
        code = subprocess.run(arguments, cwd=workspace, env=env).returncode
        if code == 0:
            return
        if code != DOWNLOAD_ERROR or wait is None:
            raise subprocess.CalledProcessError(code, arguments)
        print(f"A download site failed, SPC downloads again in {wait} seconds", flush=True)
        sleep(wait)


def shipped_sources(*records):
    """The archive the catalogue ships for each source, the first record naming it winning.

    Each record is the `sources` of a published package: every source SPC
    downloaded for it, with its version and the bytes upstream served, mirrored
    under their SHA-256 on binaries.fadogen.app. php-src and Xdebug come from
    planned URLs and are left out, and so is any source without a version.
    """
    shipped = {}
    for record in records:
        for row in record or []:
            if not isinstance(row, dict):
                raise ValueError("Invalid published PHP source")
            name, version, url = row.get("name"), row.get("version"), row.get("url")
            if name in PINNED_ARTIFACTS.values() or name == "spc-source" or version is None:
                continue
            key = SOURCE_KEY.fullmatch(url.removeprefix(MIRROR)) if isinstance(url, str) else None
            if (
                not isinstance(name, str)
                or not isinstance(version, str)
                or key is None
                or key[1] != row.get("sha256")
            ):
                raise ValueError(f"Published PHP source {name} is not a mirrored archive")
            shipped.setdefault(name, {"name": name, "version": version, "sha256": key[1], "url": url})
    return shipped


def locked_sources(downloads):
    """The sources SPC has downloaded so far, none before its lock exists."""
    lock = Path(downloads) / ".cache.json"
    if not lock.exists() or not read_json(lock):
        return set()
    return {name for name, kind, _, _ in download_lock(downloads) if kind == "source"}


def unreachable_sources(spc, names, workspace, env):
    """The sources among `names` whose site fails when SPC downloads each one alone.

    Each probe downloads into a scratch directory, so nothing it fetches enters
    the build, whether or not the target needs that source.
    """
    failed = []
    with tempfile.TemporaryDirectory(prefix="probe-", dir=workspace) as scratch:
        for name in names:
            arguments = [str(spc), "download", name, "--source-only", "--no-alt", "--retry=2"]
            code = subprocess.run(arguments, cwd=workspace, env=env | {"DOWNLOAD_PATH": scratch}).returncode
            if code == DOWNLOAD_ERROR:
                failed.append(name)
    return failed


def replaceable_sources(spc, names, workspace, env):
    """The sources among `names` SPC downloads as an archive the catalogue can stand in for.

    A Git tree, a download SPC programs itself, or a name this SPC no longer
    declares is left out.
    """
    usable = []
    for name in names:
        info = subprocess.run(
            [str(spc), "dev:info", name, "--json"], cwd=workspace, env=env, capture_output=True, text=True
        )
        if info.returncode != 0:
            continue
        declared = json_document(info.stdout)
        artifact = declared.get("artifact")
        if declared.get("name") != name or declared.get("artifact_name") not in [None, name]:
            continue
        source = artifact.get("source") if isinstance(artifact, dict) else None
        if isinstance(source, dict) and source.get("type") not in [None, "git", "custom"]:
            usable.append(name)
    return usable


def download_sources(arguments, spc, workspace, env, shipped, *, sleep=time.sleep):
    """Download from upstream, taking a source whose site stays down from the catalogue.

    When SPC still fails after its waits, each shipped archive source it has
    not downloaded yet is tried alone. Those whose site fails come from the
    archive the catalogue ships through a custom URL, and the download runs
    again, the other sources still from upstream. The shipped sources can name
    more than the target requests, the sibling's among them, and SPC resolves
    the requested ones only as it downloads. Returns the shipped rows the build
    downloaded, by name.
    """
    workspace = Path(workspace)
    taken = {}
    while True:
        redirects = [f"--custom-url={name}:{row['url']}" for name, row in sorted(taken.items())]
        try:
            spc_download([*arguments, *redirects], workspace, env, sleep=sleep)
            break
        except subprocess.CalledProcessError as error:
            if error.returncode != DOWNLOAD_ERROR:
                raise
            missing = sorted(set(shipped) - locked_sources(workspace / "downloads") - set(taken))
            failed = unreachable_sources(
                spc, replaceable_sources(spc, missing, workspace, env), workspace, env
            )
            if not failed:
                raise
            for name in failed:
                taken[name] = shipped[name]
                print(f"The site of {name} failed: the download takes it from the catalogue", flush=True)
    taken = record_shipped_versions(workspace / "downloads", taken)
    for name, row in sorted(taken.items()):
        print(
            f"::warning::The site of {name} failed: SPC took {name} {row['version']} "
            f"from {row['url']}, the archive the catalogue ships",
            flush=True,
        )
    return taken


def record_shipped_versions(downloads, taken):
    """Check each source taken from the catalogue and lock the version it ships.

    SPC applies a custom URL only to a source the build requests, so a taken
    source absent from the lock never entered the build and is left out. SPC
    locks no version for a custom URL. The shipped version is the one
    upstream's download locked for the same bytes. Returns the taken sources
    the build downloaded.
    """
    if not taken:
        return {}
    downloads = Path(downloads).resolve()
    cache = read_json(downloads / ".cache.json")
    downloaded = {}
    for name, row in taken.items():
        entry = (cache.get(name) or {}).get("source")
        if entry is None:
            continue
        if (
            not isinstance(entry, dict)
            or entry.get("cache_type") != "archive"
            or entry.get("config") != {"url": row["url"]}
            or entry.get("version") is not None
        ):
            raise ValueError(f"SPC did not download {name} from the catalogue")
        path = (downloads / str(entry.get("filename"))).resolve()
        if not path.is_relative_to(downloads) or not path.is_file() or file_digest(path) != row["sha256"]:
            raise ValueError(f"Downloaded {name} differs from the archive the catalogue ships")
        entry["version"] = row["version"]
        downloaded[name] = row
    write_json(downloads / ".cache.json", cache)
    return downloaded


def release_arguments(spc, names):
    return [
        str(spc),
        "download",
        ",".join(f"ext-{name}" for name in names),
        "--source-only",
        "--no-alt",
        "--retry=2",
    ]


def extension_releases(spc, names, workspace, env):
    """The release SPC resolves for each named extension today.

    SPC downloads their sources alone, apart from the build's, and its lock
    names each release as the build's own download would.
    """
    if not names:
        return {}
    downloads = Path(workspace).resolve() / "releases"
    if downloads.exists():
        shutil.rmtree(downloads)
    spc_download(release_arguments(spc, names), workspace, env | {"DOWNLOAD_PATH": str(downloads)})
    locked = {
        name: entry.get("version") for name, kind, _, entry in download_lock(downloads) if kind == "source"
    }
    releases = {}
    for name in names:
        release = locked.get(f"ext-{name}")
        if not isinstance(release, str):
            raise ValueError(f"SPC locked no release of ext-{name}")
        releases[name] = release
    return releases


def withheld_extensions(incompatible, releases):
    """The extensions a build leaves out, those still at the release recorded as failing."""
    withheld = {}
    for name, release in incompatible.items():
        if releases[name] == release:
            withheld[name] = release
        else:
            print(
                f"ext-{name} {releases[name]} follows the incompatible {release}: the build compiles it",
                flush=True,
            )
    return withheld


def go_download_arguments(spc):
    # The Go toolchain FrankenPHP builds with, which a build without downloads
    # must find already there. SPC publishes it only as a binary, from go.dev,
    # so it cannot join the download of sources.
    return [str(spc), "download", "go-xcaddy", "--binary-only", "--no-alt", "--retry=2"]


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


def check_provenance(package, lock, declared, taken=None):
    """Accept only downloads from the primary location SPC declares for each artifact.

    php-src and Xdebug come from their planned URLs, and each source in `taken`
    from the archive the catalogue ships for it.
    """
    pinned = {
        PINNED_ARTIFACTS[item["name"]]: item["url"]
        for item in package["components"]
        if item["name"] in PINNED_ARTIFACTS
    }
    planned = pinned | {name: row["url"] for name, row in (taken or {}).items()}
    for name, kind, platform, entry in lock:
        config = entry.get("config")
        if name in planned:
            if kind != "source" or entry["cache_type"] != "archive" or config != {"url": planned[name]}:
                raise ValueError(f"SPC did not download {name} from its planned URL")
            continue
        if kind == "binary" and name not in HOST_TOOLS:
            raise ValueError(f"SPC took a prebuilt {name} instead of compiling its source")
        artifact = declared[name]
        expected, mirror = artifact.get(kind), artifact.get(f"{kind}-mirror")
        if kind == "binary":
            # A custom binary, such as the Go toolchain, is declared once for every platform.
            expected = expected.get(platform) if isinstance(expected, dict) else expected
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


def resolved_package(package, sources, withheld):
    """The planned package as prepared: its source snapshot and the extensions it leaves out."""
    if not sources or not isinstance(sources, list):
        raise ValueError("Missing PHP source snapshot")
    if not isinstance(withheld, dict) or any(
        package["incompatible"].get(name) != release for name, release in withheld.items()
    ):
        raise ValueError("PHP leaves out an extension release php.json does not record as incompatible")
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
    resolved = package | {
        "extensions": [name for name in package["extensions"] if name not in withheld],
        "withheld": withheld,
        "sources": sources,
        "deps": digest({"base": fingerprint(package), "withheld": withheld, "sources": sources}),
    }
    if package["service"] == "frankenphp":
        resolved["frankenphp"] = frankenphp_release(package, sources)
    return resolved


def frankenphp_release(package, sources):
    """The FrankenPHP release SPC downloaded, refused below the floor php.json sets."""
    found = [row["version"] for row in sources if row["name"] == "frankenphp" and row["kind"] == "source"]
    release = found[0].removeprefix("v") if len(found) == 1 and isinstance(found[0], str) else None
    if release is None or version_key(release) is None:
        raise ValueError("SPC locked no FrankenPHP release")
    if version_key(release) < version_key(package["frankenphp_minimum"]):
        raise ValueError(f"FrankenPHP {release} is older than the floor {package['frankenphp_minimum']}")
    return release


def environment(package, *, github_token):
    result = {
        key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES | TOOLCHAIN_VARIABLES
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if github_token and token:
        result["GITHUB_TOKEN"] = token
    if package["os"] == "linux":
        result["SPC_TARGET"] = LINUX_TARGETS[package["arch"]]
        result["SPC_EXTRA_PHP_VARS"] = LINUX_CONFIGURE_VARIABLES
    else:
        result["SPC_DEFAULT_LDFLAGS"] = MACOS_LDFLAGS
    if package["service"] == "frankenphp":
        result["SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES"] = FRANKENPHP_XCADDY_MODULES
        result["SPC_CMD_VAR_FRANKENPHP_GO_TAGS"] = FRANKENPHP_GO_TAGS
    return result


def version_key(version):
    """An ordering key for a locked version, or None when it holds no number."""
    match = VERSION.fullmatch(version)
    if not match:
        return None
    numbers = [int(part) for part in re.split(r"[._-]", match[1])]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    tag = (match[2] or "").lower()
    tag = {"a": "alpha", "b": "beta"}.get(tag, tag)
    # A release sorts after each of its pre-releases.
    rank = PRERELEASES.index(tag) if tag else len(PRERELEASES)
    return tuple(numbers), rank, int(match[3] or 0)


def check_downgrades(package, lock, sources, published):
    """Refuse an artifact older than the one the target's published package was built from.

    Git artifacts carry no comparable version. A downgrade passes only when
    `downgrades` in php.json names the artifact with that exact version.
    """
    git = {name for name, _, _, entry in lock if entry.get("cache_type") == "git"}
    previous = {
        entry["name"]: entry["version"]
        for entry in published or []
        if isinstance(entry, dict) and isinstance(entry.get("version"), str)
    }
    for source in sources:
        name, version = source["name"], source["version"]
        if source["kind"] != "source" or name in git or version is None or name not in previous:
            continue
        if version == previous[name] or package["downgrades"].get(name) == version:
            continue
        old, new = version_key(previous[name]), version_key(version)
        if old is None or new is None:
            raise ValueError(f"Cannot order {name} {version} after the published {previous[name]}")
        if new < old:
            raise ValueError(
                f"{name} {version} is older than the published {previous[name]}: "
                "name it in the downgrades of php.json to accept it"
            )


def prepare(package, workspace, cache, published=None, sibling=None):
    """Download and check the target's inputs, then describe them as a snapshot.

    An extension SPC still resolves at a release php.json records as
    incompatible with the branch is left out of the download and the build.
    `published` lists the sources of the package the target currently serves,
    and `sibling` those of the other compiled service on the same branch and
    target: a source whose site stays down comes from one of their archives.
    """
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
    incompatible = package["incompatible"]
    releases = extension_releases(spc, list(incompatible), workspace, authenticated)
    withheld = withheld_extensions(incompatible, releases)
    built = [name for name in package["extensions"] if name not in withheld]
    taken = download_sources(
        download_arguments(spc, package | {"extensions": built}),
        spc,
        workspace,
        authenticated,
        shipped_sources(published, sibling),
    )
    if package["service"] == "frankenphp":
        spc_download(go_download_arguments(spc), workspace, anonymous)
    if package["os"] == "linux":
        spc_download(toolchain_download_arguments(spc), workspace, anonymous)
    lock = download_lock(workspace / "downloads")
    names = sorted({name for name, *_ in lock} - set(PINNED_ARTIFACTS.values()))
    check_provenance(package, lock, declared_artifacts(spc, names, workspace, anonymous), taken)
    sources = source_snapshot(workspace / "downloads")
    check_downgrades(package, lock, sources, published)
    check_pinned_sources(package, sources)
    return resolved_package(package, sources, withheld)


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


def combinable_with_php(expression):
    """Whether a license expression leaves PHP a term it can be combined with.

    An expression is refused when each of its top level alternatives names a GPL
    or AGPL license outside the GCC runtime exception. A nested alternative is
    read as a whole, which can only refuse more.
    """
    tokens = re.findall(r"[()]|[^\s()]+", expression)
    alternatives, current, depth = [], [], 0
    for token in tokens:
        depth += {"(": 1, ")": -1}.get(token, 0)
        if depth == 0 and token.upper() == "OR":
            alternatives.append(current)
            current = []
        else:
            current.append(token)
    alternatives.append(current)

    def strong(terms):
        for index, term in enumerate(terms):
            clause = terms[index + 1 : index + 3]
            exempt = (
                len(clause) == 2 and clause[0] == "WITH" and clause[1].lower().startswith("gcc-exception-")
            )
            if STRONG_COPYLEFT.fullmatch(term) and not exempt:
                return True
        return False

    return not all(strong(terms) for terms in alternatives)


def check_licenses(package, workspace):
    """Name the license of every source artifact and refuse one PHP cannot ship.

    SPC's summary gives the license it declares. Where it declares none, or
    `Custom`, the license comes from php.json.
    """
    artifacts = read_json(Path(workspace) / "buildroot/license/SUMMARY.json").get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("SPC dumped no license summary")
    licenses = {}
    for source in package["sources"]:
        name = source["name"]
        if source["kind"] != "source":
            continue
        if not isinstance(artifacts.get(name), dict):
            raise ValueError(f"SPC dumped no license for {name}")
        expression = artifacts[name].get("license")
        if expression in [None, "Custom"]:
            expression = package["licenses"].get(name)
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"No license is known for {name}: declare it in php.json")
        if not combinable_with_php(expression):
            raise ValueError(f"{name} is licensed under {expression}, which PHP cannot be combined with")
        licenses[name] = expression
    return licenses


def checked_out_files(tree):
    """The files Git checks out in a tree, those of its submodules included.

    SPC initializes only the submodules a source names. Another submodule stays
    an empty directory that the build cannot read, so it is left out, and one
    holding files Git did not check out is refused.
    """
    names = []
    for entry in run(["git", "-C", tree, "ls-files", "-z", "--stage", "--recurse-submodules"]).split("\0"):
        if not entry:
            continue
        details, name = entry.split("\t", 1)
        if details.split(" ", 1)[0] != "160000":
            names.append(name)
            continue
        path = tree / name
        if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
            raise ValueError(f"Git tree {tree.name} holds files Git did not check out in submodule {name}")
    return sorted(names)


def tree_archive(tree, prefix, destination):
    """Write a reproducible tar.gz of the files Git checks out in a tree.

    Submodule files are included. Entries are sorted, owned by root, dated at
    the epoch and either executable or not, so the same tree yields the same
    bytes with the same zlib.
    """
    tree = Path(tree)
    names = checked_out_files(tree)
    if not names:
        raise ValueError(f"Git tree {tree.name} tracks no file")
    with (
        destination.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for name in names:
            path = tree / name
            status = path.lstat()
            info = tarfile.TarInfo(f"{prefix}/{name}")
            if stat.S_ISLNK(status.st_mode):
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, os.readlink(path), 0o777
                tar.addfile(info)
            elif stat.S_ISREG(status.st_mode):
                info.size, info.mode = status.st_size, 0o755 if status.st_mode & 0o111 else 0o644
                with path.open("rb") as stream:
                    tar.addfile(info, stream)
            else:
                raise ValueError(f"Git tree {tree.name} holds an unsupported file: {name}")
    return destination


def corresponding_sources(package, workspace, cache):
    """Gather the complete input of the build under its content-addressed keys.

    Every source artifact SPC downloaded, a Git tree as a reproducible archive,
    and SPC's own source at its release tag. Prebuilt host tools are not linked
    into PHP and are left out. Each file lands in `corresponding/` at the path of
    its key on binaries.fadogen.app.
    """
    workspace = Path(workspace).resolve()
    downloads, directory = workspace / "downloads", workspace / "corresponding"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir()
    # SPC locks no version for a custom URL.
    planned = {"php-src": package["version"]}
    if "xdebug" in package:
        planned["ext-xdebug"] = package["xdebug"]
    entries = []

    def add(name, version, path, file):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", file):
            raise ValueError(f"No usable file name for the {name} source: {file}")
        entry = {"name": name, "version": version, "file": file, "sha256": file_digest(path)}
        destination = directory / source_key(entry)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        entries.append(entry)

    with tempfile.TemporaryDirectory() as temporary:
        for name, kind, _, entry in download_lock(downloads):
            if kind != "source":
                continue
            version = entry.get("version") or planned.get(name)
            if entry["cache_type"] == "git":
                root = f"{name}-{entry['hash'][:12]}"
                path = tree_archive(downloads / entry["dirname"], root, Path(temporary) / f"{root}.tar.gz")
            else:
                path = downloads / entry["filename"]
            add(name, version, path, path.name)
    spc = next(row for row in package["components"] if row["name"] == "spc-source")
    add(
        "spc-source",
        spc["version"],
        Downloader(cache).fetch(spc["url"], spc["sha256"]),
        file_name(spc["url"]),
    )
    return entries


def validate_corresponding_sources(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("PHP receipt names no corresponding source")
    keys = set()
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "version", "file", "sha256"}
            or not isinstance(entry["name"], str)
            or not (entry["version"] is None or isinstance(entry["version"], str))
            or not isinstance(entry["file"], str)
            or not isinstance(entry["sha256"], str)
            or not SOURCE_KEY.fullmatch(source_key(entry))
            or source_key(entry) in keys
        ):
            raise ValueError(f"Invalid or duplicate PHP corresponding source: {entry}")
        keys.add(source_key(entry))
    if not {"php-src", "spc-source"} <= {entry["name"] for entry in entries}:
        raise ValueError("PHP corresponding sources omit PHP or SPC")


def stage_sources(receipt, workspace, destination, keys):
    """Copy the corresponding sources the bucket lacks to where the workflow collects them."""
    validate_corresponding_sources(receipt.get("corresponding_sources"))
    gathered, destination = Path(workspace).resolve() / "corresponding", Path(destination)
    staged = []
    for entry in receipt["corresponding_sources"]:
        key = source_key(entry)
        if key in keys:
            continue
        if file_digest(gathered / key) != entry["sha256"]:
            raise ValueError(f"Corresponding source changed after the build: {key}")
        (destination / key).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(gathered / key, destination / key)
        staged.append(key)
    return staged


def recipe_commit():
    """The fadogen-binaries commit whose recipe built the archive."""
    commit = (
        os.environ.get("GITHUB_SHA") or run(["git", "-C", Path(__file__).parent, "rev-parse", "HEAD"]).strip()
    )
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Cannot name the commit of the build recipe")
    return commit


def check_pinned_sources(package, sources):
    downloaded = {row["name"]: row["sha256"] for row in sources if row["kind"] == "source"}
    for item in package["components"]:
        if (
            item["name"] in PINNED_ARTIFACTS
            and downloaded.get(PINNED_ARTIFACTS[item["name"]]) != item["sha256"]
        ):
            raise ValueError(f"Downloaded {item['name']} differs from its planned checksum")


def build_arguments(spc, package):
    if package["service"] == "frankenphp":
        sapis = ["--build-frankenphp", "--enable-zts", "--with-packages=" + ",".join(package["packages"])]
    else:
        sapis = ["--build-cli", "--build-fpm"]
    return [
        str(spc),
        "build:php",
        ",".join(package["extensions"]),
        *sapis,
        *(
            ["--build-shared=" + ",".join(package["shared_extensions"])]
            if package["shared_extensions"]
            else []
        ),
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


def build_native(package, workspace, output, cache, *, signing_identity="-", keychain=None):
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP packager changed after planning")
    workspace, output = Path(workspace).resolve(), Path(output).resolve()
    if source_snapshot(workspace / "downloads") != package["sources"]:
        raise ValueError("PHP source bytes changed after preparation")
    # Gathered before compilation can touch a Git tree.
    sources = corresponding_sources(package, workspace, cache)
    spc = workspace / "spc"
    env = environment(package, github_token=False)
    subprocess.run(build_arguments(spc, package), cwd=workspace, env=env, check=True)
    subprocess.run(license_arguments(spc, package), cwd=workspace, env=env, check=True)
    complete_licenses(spc, workspace, env)
    check_licenses(package, workspace)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = Path(temporary)
        names = [("frankenphp", "frankenphp")]
        if package["service"] == "php":
            names = [("php", "php-cli"), ("php-fpm", "php-fpm")]
        executables = []
        for old, new in names:
            shutil.copy2(workspace / "buildroot/bin" / old, root / new)
            executables.append(root / new)
        modules = sorted((workspace / "buildroot/modules").glob("*.so"))
        if sorted(path.stem for path in modules) != sorted(package["shared_extensions"]):
            raise ValueError("SPC built a different set of shared PHP extensions")
        extensions = root / "extensions"
        extensions.mkdir()
        for source in modules:
            shutil.copy2(source, extensions / source.name)
        shutil.copytree(workspace / "buildroot/license", root / "license")
        if package["service"] == "frankenphp":
            go_licenses(workspace, root / "frankenphp", root / "license/go")
        if package["os"] == "linux":
            relocate_elf(root, {}, package["arch"])
        write_json(
            root / "PROVENANCE.json",
            package | {"recipe_commit": recipe_commit(), "corresponding_sources": sources},
        )
        if package["os"] == "darwin":
            sign_macho(root, signing_identity, keychain)
            entitlements = Path(__file__).parent.parent / "entitlements-php.plist"
            for binary in executables:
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
    return finish_archive(package, archive) | {"corresponding_sources": sources}


def go_escaped(text):
    """A module path or version with its upper case letters escaped as Go escapes them."""
    return re.sub(r"[A-Z]", lambda match: "!" + match[0].lower(), text)


def go_module_directory(cache, path, version):
    """Where Go's module cache keeps a module."""
    return cache / f"{go_escaped(path)}@{go_escaped(version)}"


def go_source(path, version):
    """Where the exact source of a module, or of Go itself, can be downloaded."""
    if path == "go":
        return f"https://go.dev/dl/{version}.src.tar.gz"
    return f"https://proxy.golang.org/{go_escaped(path)}/@v/{go_escaped(version)}.zip"


def go_modules(report):
    """The modules `go version -m` names, each as the path and version Go built from.

    A module replaced by a local directory is FrankenPHP's own source, whose
    license SPC already dumps, and is left out.
    """
    modules, current = [], None
    for line in report.splitlines():
        fields = line.strip().split("\t")
        if fields[0] == "dep" and len(fields) >= 3:
            current = (fields[1], fields[2])
            modules.append(current)
        elif fields[0] == "=>" and current is not None:
            modules.remove(current)
            if len(fields) >= 3 and not fields[1].startswith(("/", ".")):
                modules.append((fields[1], fields[2]))
            current = None
        else:
            current = None
    if not modules:
        raise ValueError("Go names no module in the FrankenPHP binary")
    return sorted(set(modules))


def go_licenses(workspace, binary, destination):
    """Copy the license texts of Go and of every module linked into the binary.

    The modules are read from the binary itself, and their texts from the module
    cache xcaddy filled during the build. A module without a license text, or
    under a GNU license, is refused. `SOURCES.txt` names where the exact source
    of each one can be downloaded, which the MPL asks of a binary.
    """
    roots = list(Path(workspace).glob("pkgroot/*/go-xcaddy"))
    if len(roots) != 1:
        raise ValueError("SPC installed no single Go toolchain")
    goroot = roots[0]
    env = os.environ | {"GOTOOLCHAIN": "local", "GOENV": "off", "GOROOT": str(goroot)}
    report = run([goroot / "bin/go", "version", "-m", binary], env=env)
    match = re.match(r"[^\n]*: (go[0-9][0-9A-Za-z.+-]*)\n", report)
    if not match:
        raise ValueError("Go names no toolchain in the FrankenPHP binary")
    entries = [("go", match[1], goroot)]
    cache = goroot / "go/pkg/mod"
    entries += [
        (path, version, go_module_directory(cache, path, version)) for path, version in go_modules(report)
    ]
    for path, version, directory in entries:
        files = (
            sorted(
                item
                for item in directory.iterdir()
                if item.is_file() and GO_LICENSE_FILE.fullmatch(item.name)
            )
            if directory.is_dir()
            else []
        )
        if not files:
            raise ValueError(f"Go module {path}@{version} carries no license text")
        target = destination / f"{path}@{version}"
        target.mkdir(parents=True)
        for file in files:
            text = file.read_text(errors="replace")
            if GO_GNU_LICENSE.search(text):
                raise ValueError(
                    f"Go module {path}@{version} is under a GNU license, which FrankenPHP cannot carry"
                )
            shutil.copyfile(file, target / file.name)
    (destination / "SOURCES.txt").write_text(
        "".join(f"{path}@{version} {go_source(path, version)}\n" for path, version, _ in entries)
    )
    return [f"{path}@{version}" for path, version, _ in entries]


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
        if "xdebug" in sources:
            shutil.copyfile(sources["xdebug"], root / "ext/php_xdebug.dll")
        if "redis" in sources:
            with zipfile.ZipFile(sources["redis"]) as archive:
                matches = [name for name in archive.namelist() if Path(name).name == "php_redis.dll"]
                if len(matches) != 1:
                    raise ValueError("Redis extension archive must contain exactly one DLL")
                (root / "ext/php_redis.dll").write_bytes(archive.read(matches[0]))
        write_json(root / "PROVENANCE.json", package | {"recipe_commit": recipe_commit()})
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
    """Check a receipt of PHP or FrankenPHP against its plan, resolved as it was prepared."""
    expected = base
    if base["engine"] == "spc":
        expected = resolved_package(base, receipt.get("sources"), receipt.get("withheld"))
        validate_corresponding_sources(receipt.get("corresponding_sources"))
    validate_receipt(expected, receipt, verified=verified)
    return expected
