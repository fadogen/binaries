"""Resolve public formula metadata once, before any runner starts packaging."""

import json
import re
from datetime import date
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .common import retry_network


class Unavailable(ValueError):
    """An upstream formula or target bottle is not published."""


class Retired(Exception):
    """Homebrew no longer maintains any formula serving a configured major.

    Deliberately not an Unavailable: a retired major is an expected lifecycle
    event that the plan must record, never a missing target to report.
    """

    def __init__(self, service, major, last=None):
        self.service, self.major = service, major
        self.formula = last["name"] if last else None
        self.deprecation_date = homebrew_date(last, "deprecation_date") if last else None
        self.disable_date = homebrew_date(last, "disable_date") if last else None
        self.reason = (last.get("disable_reason") or last.get("deprecation_reason")) if last else None
        super().__init__(f"Homebrew no longer maintains {service}@{major}")


def homebrew_date(document, field):
    """A lifecycle date of a formula, as Homebrew means it.

    `deprecation_date` starts a warning period: Homebrew advises against the
    formula from that day, sometimes a year before upstream support ends.
    `disable_date` is the day Homebrew stops building and installing it, so
    the day a repackaged archive stops receiving updates. Neither is the
    upstream end of support.
    """
    return date.fromisoformat(document[field]) if document.get(field) else None


def version_key(version):
    if not re.fullmatch(r"\d+(?:\.\d+)*", version):
        raise Unavailable(f"Not a stable numeric release: {version}")
    return tuple(int(part) for part in version.split("."))


def release_key(document):
    return version_key(document["versions"]["stable"])


def major_of(document):
    return document["versions"]["stable"].split(".")[0]


def runtime_dependencies(document, tag):
    variation = document.get("variations", {}).get(tag, {})
    dependencies = list(variation.get("dependencies", document.get("dependencies", [])))
    if tag.endswith("_linux"):
        for dependency in variation.get("uses_from_macos", document.get("uses_from_macos", [])):
            if isinstance(dependency, str):
                dependencies.append(dependency)
            else:
                dependencies.extend(name for name, kind in dependency.items() if kind != "build")
    return sorted(set(dependencies))


def select_bottle(document, tags):
    files = document.get("bottle", {}).get("stable", {}).get("files", {})
    for tag in [*tags, "all"]:
        if tag in files:
            return tag, files[tag]
    raise Unavailable(f"No bottle for {document['name']} on {', '.join(tags)}")


class FormulaAPI:
    def __init__(self, *, documents=None, base="https://formulae.brew.sh/api/formula"):
        self.documents = dict(documents or {})
        self.missing = set()
        self.offline = documents is not None
        self.base = base.rstrip("/")

    def get(self, name):
        if not re.fullmatch(r"[a-z0-9][a-z0-9@+._-]*", name):
            raise ValueError(f"Invalid formula name: {name}")
        if name not in self.documents:
            if self.offline or name in self.missing:
                raise Unavailable(f"Unknown formula: {name}")
            request = Request(
                f"{self.base}/{quote(name, safe='@')}.json", headers={"User-Agent": "Fadogen-Binaries"}
            )
            try:

                def download():
                    with urlopen(request, timeout=60) as response:
                        return json.load(response)

                self.documents[name] = retry_network(download)
            except HTTPError as error:
                if error.code == 404:
                    self.missing.add(name)
                    raise Unavailable(f"Unknown formula: {name}") from error
                raise
        return self.documents[name]

    def family(self, service, majors):
        """Every published formula with a stable numeric release, reachable from the configured majors.

        An unversioned formula may not exist, as for PostgreSQL, so each
        configured versioned formula also contributes the siblings it lists.
        """
        seeds = [service, *(f"{service}@{major}" for major in sorted(majors))]
        names = set(seeds)
        for name in seeds:
            try:
                names.update(self.get(name).get("versioned_formulae", []))
            except Unavailable:
                continue
        documents = []
        for name in sorted(names):
            try:
                document = self.get(name)
                version_key(document["versions"]["stable"])
            except Unavailable:
                continue
            documents.append(document)
        return documents

    def resolve(self, service, major, majors=()):
        """Return the newest maintained formula serving the major.

        Raises Retired when Homebrew stopped maintaining the major: every
        formula serving it is disabled, or none is left while a newer major is
        maintained. Raises Unavailable when nothing serves the major and nothing
        newer is maintained, an unreleased major or a configuration error.
        """
        documents = self.family(service, {major, *majors})
        serving = [document for document in documents if major_of(document) == major]
        maintained = [document for document in serving if not document.get("disabled")]
        if maintained:
            return max(maintained, key=release_key)
        newer = [
            document
            for document in documents
            if not document.get("disabled") and int(major_of(document)) > int(major)
        ]
        if serving or newer:
            raise Retired(service, major, max(serving, key=release_key) if serving else None)
        raise Unavailable(f"No maintained formula serves {service}@{major}")

    def component(self, name, tags, *, role=None):
        document = self.get(name)
        tag, bottle = select_bottle(document, tags)
        dependencies = (
            []
            if role == "compiler-runtime"
            else runtime_dependencies(document, tags[0] if tag == "all" else tag)
        )
        return {
            "name": document["name"],
            "version": document["versions"]["stable"],
            "revision": document.get("revision", 0),
            "tag": tag,
            "url": bottle["url"],
            "sha256": bottle["sha256"],
            "license": document.get("license"),
            "source": document.get("urls", {}).get("stable", {}),
            "formula_commit": document.get("tap_git_head"),
            "formula_path": document.get("ruby_source_path"),
            "formula_checksum": document.get("ruby_source_checksum"),
            "dependencies": dependencies,
            "role": role,
        }

    def closure(self, formula, tags):
        ordered, visited, visiting = [], set(), set()
        linux = any(tag.endswith("_linux") for tag in tags)

        def visit(name):
            if name in visiting:
                raise ValueError(f"Dependency cycle at {name}")
            if name in visited:
                return
            visiting.add(name)
            component = self.component(
                name, tags, role="compiler-runtime" if name == "gcc" and linux else None
            )
            for dependency in component["dependencies"]:
                visit(dependency)
            ordered.append(component)
            visiting.remove(name)
            visited.add(name)

        visit(formula)
        if linux:
            # Homebrew implicitly supplies GCC runtimes on Linux. Keep the shared
            # libraries, not the compiler executable or its toolchain dependencies.
            visit("gcc")
        return ordered
