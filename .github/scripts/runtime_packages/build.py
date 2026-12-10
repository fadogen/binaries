"""Repackage sources without changing the application's extraction contract."""

import os
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

from native_packages.archive import create_archive
from native_packages.build import REPOSITORY, assemble
from native_packages.build import packager_digest as native_packager_digest
from native_packages.common import file_digest, read_json, write_json
from native_packages.download import Downloader
from native_packages.layout import relative_link
from native_packages.planning import archive_name
from native_packages.relocate import relocate_elf, relocate_macho, sign_macho

from .bazel import generate as generate_library_notice
from .crates import NOTICE, generate
from .planning import packager_digest


def extract(source, destination):
    with tarfile.open(source) as archive:
        archive.extractall(destination, filter="data")


# What the vp installer keeps from its npm package: the binary, the lockfile
# its first start installs the vite-plus package from, and on Windows the
# trampoline it copies as each shim.
VP_FILES = {
    "windows": ["vp.exe", "vp-shim.exe", "vp-install-lock.yaml"],
    "unix": ["vp", "vp-install-lock.yaml"],
}


def assemble_vp(package, root, cache):
    binary, notice = (
        next(row for row in package["components"] if row["name"] == name) for name in ["vp", "license"]
    )
    with tempfile.TemporaryDirectory() as temporary:
        extract(Downloader(cache).fetch(binary["url"], binary["sha256"]), temporary)
        files = VP_FILES["windows" if package["os"] == "windows" else "unix"]
        for name in files:
            source = Path(temporary) / "package" / name
            if not source.is_file():
                raise ValueError(f"vp package has no {name}")
            shutil.copyfile(source, root / name)
    (root / files[0]).chmod(0o755)
    shutil.copyfile(Downloader(cache).fetch(notice["url"], notice["sha256"]), root / "LICENSE")


def crate_notice(package, root, cache):
    """Writes the notice of the crates a Rust runtime links next to its own license."""
    crates = package.get("crates")
    if crates is None:
        return
    source = Downloader(cache).fetch(crates["url"], crates["sha256"])
    title = f"{package['service']} {package['version']}"
    generate(source, crates, package["os"], package["arch"], title, root / NOTICE)


def assemble_runtime(package, root, cache, *, signing_identity="-", keychain=None):
    if package["packager"] != packager_digest():
        raise ValueError("Runtime packager changed after planning")
    if package["engine"] == "homebrew":
        assemble(
            package | {"packager": native_packager_digest()},
            root,
            cache,
            signing_identity=signing_identity,
            keychain=keychain,
        )
        relative_link(root / package["service"], root / "bin" / package["service"])
        crate_notice(package, root, cache)
        return
    root.mkdir()
    if package["engine"] == "npm":
        assemble_vp(package, root, cache)
        crate_notice(package, root, cache)
        if package["os"] == "darwin":
            relocate_macho(root, {})
            sign_macho(root, signing_identity, keychain)
        elif package["os"] == "linux":
            relocate_elf(root, {}, package["arch"])
        return
    component = package["components"][0]
    source = Downloader(cache).fetch(component["url"], component["sha256"])
    if package["engine"] == "phar":
        shutil.copyfile(source, root / "composer")
        (root / "composer").chmod(0o755)
    elif package["engine"] == "vendor":
        extract(source, root)
        executable = root / "typesense-server"
        if not executable.is_file():
            raise ValueError("Typesense archive has no root executable")
        executable.chmod(0o755)
        notices = [row for row in package["components"] if row["name"] == "license"]
        if len(notices) != 1:
            raise ValueError("Typesense plan must carry exactly one license text")
        shutil.copyfile(Downloader(cache).fetch(notices[0]["url"], notices[0]["sha256"]), root / "LICENSE")
        generate_library_notice(
            package["notices"],
            package["tree_notices"],
            lambda planned: Downloader(cache).fetch(planned["url"], planned["sha256"]),
            f"Typesense {package['version']}",
            f"{package['os']}-{package['arch']}",
            root / NOTICE,
        )
        if package["os"] == "darwin":
            relocate_macho(root, {})
            sign_macho(root, signing_identity, keychain)
        else:
            relocate_elf(root, {}, package["arch"])
    elif package["engine"] == "composer":
        tool = next(row for row in package["components"] if row["name"] == "composer")
        installer = Downloader(cache).fetch(tool["url"], tool["sha256"])
        php = os.environ.get("PHP_BINARY") or shutil.which("php")
        if php is None:
            raise RuntimeError("PHP is required to install Reverb's locked dependencies")
        with tempfile.TemporaryDirectory() as temporary:
            # PHP opens a PHAR named like the cache's .tar.gz objects as a tar
            # archive unless it starts with "<?php"; Composer's starts with a shebang.
            composer = Path(temporary) / "composer.phar"
            shutil.copyfile(installer, composer)
            extracted = Path(temporary) / "source"
            extracted.mkdir()
            extract(source, extracted)
            directories = list(extracted.iterdir())
            if len(directories) != 1 or not directories[0].is_dir():
                raise ValueError("Reverb source archive has an unexpected root")
            app = directories[0]
            before = file_digest(app / "composer.lock")
            subprocess.run(
                [
                    php,
                    composer,
                    "install",
                    "--no-dev",
                    "--prefer-dist",
                    "--no-interaction",
                    "--optimize-autoloader",
                ],
                cwd=app,
                check=True,
            )
            subprocess.run([php, composer, "audit", "--locked", "--no-dev"], cwd=app, check=True)
            if file_digest(app / "composer.lock") != before:
                raise ValueError("Composer changed the committed dependency lock")
            for name in [
                "app",
                "bootstrap",
                "config",
                "routes",
                "storage",
                "vendor",
                "artisan",
                "composer.json",
                "composer.lock",
                "LICENSE",
            ]:
                path = app / name
                if path.is_dir():
                    shutil.copytree(path, root / name)
                else:
                    shutil.copyfile(path, root / name)
            # Only the checked-in public local defaults are distributed. No build
            # key, database, private environment or generated configuration cache is copied.
            for file in (root / "bootstrap/cache").glob("*.php"):
                file.unlink()
            example = app / ".env.example"
            if example.exists():
                defaults = example.read_text().replace("APP_DEBUG=true", "APP_DEBUG=false")
                defaults = defaults.replace("CACHE_STORE=database", "CACHE_STORE=array")
                defaults = defaults.replace("SESSION_DRIVER=database", "SESSION_DRIVER=array")
                (root / ".env").write_text(defaults)
    else:
        raise ValueError(f"Unknown runtime engine: {package['engine']}")


def create_zip(tree, destination):
    """A Windows archive of `tree`, its files at the root, with fixed times and order."""
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(tree.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(path.relative_to(tree).as_posix(), (1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, path.read_bytes())


def build(package, output, cache, *, signing_identity="-", keychain=None):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        tree = Path(temporary) / "runtime"
        assemble_runtime(package, tree, cache, signing_identity=signing_identity, keychain=keychain)
        provenance = tree / "PROVENANCE.json"
        write_json(
            provenance,
            {
                **(read_json(provenance) if provenance.exists() else {}),
                "service": package["service"],
                "version": package["version"],
                "inputs": package["components"],
                "deps": package["deps"],
                "packager": package["packager"],
                "repository": REPOSITORY,
            },
        )
        archive = output / package["filename"]
        if package["os"] == "windows":
            create_zip(tree, archive)
        else:
            create_archive(tree, archive, ".")
    checksum = file_digest(archive)
    archive = archive.rename(output / archive_name(package, checksum))
    return package | {"filename": archive.name, "sha256": checksum, "bytes": archive.stat().st_size}
