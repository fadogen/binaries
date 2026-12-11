"""Notices of the libraries the Typesense server links, read from the Bazel WORKSPACE of its release tag.

Typesense publishes its server as a single binary with its own GPL-3.0 text only. Bazel
builds it from the external repositories that the WORKSPACE of the release tag declares,
each pinned by commit, tag, branch or archive checksum. The configuration classifies
every repository as linked into the server or used by the build alone, and names the
license files of each linked one at the pin its classification was reviewed at. A
repository the configuration does not name, a pin that moved, a tag or branch that
names another commit for the release, or a repository the BUILD files of the tree link
while the configuration lists it as build-only, fails the plan, so a new or updated
library is reviewed before it ships.
"""

import ast
import json
import re
import tarfile
import textwrap
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from native_packages.copyleft import copyleft, source

from .tree_notices import linked_repositories, render_tree

CONFIG = Path(__file__).resolve().parents[2] / "config/typesense-notices.json"

GIT_RULES = {"git_repository", "new_git_repository"}
HTTP_RULES = {"http_archive", "http_file"}
COMMIT = re.compile(r"[0-9a-f]{40}")
GITHUB = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")
# The arguments read from a repository rule, which must be literals.
ARGUMENTS = {
    "name",
    "remote",
    "commit",
    "tag",
    "branch",
    "url",
    "urls",
    "sha256",
    "strip_prefix",
    "build_file",
    "build_file_content",
}


def configuration():
    return json.loads(CONFIG.read_text())


def workspace_repositories(text):
    """The repository rules of a WORKSPACE by name, with the literal arguments read here."""
    repositories = {}
    for node in ast.walk(ast.parse(text)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id not in GIT_RULES | HTTP_RULES:
            continue
        rule = {"rule": node.func.id}
        for keyword in node.keywords:
            if keyword.arg in ARGUMENTS:
                try:
                    rule[keyword.arg] = ast.literal_eval(keyword.value)
                except ValueError:
                    raise ValueError(f"The WORKSPACE computes {keyword.arg} of a repository") from None
        name = rule.get("name")
        if not isinstance(name, str) or name in repositories:
            raise ValueError(f"The WORKSPACE declares an unnamed or repeated repository: {name}")
        repositories[name] = rule
    return repositories


def pin(rule):
    """What a repository rule pins: its commit, tag or branch, or its archive checksum."""
    keys = ["commit", "tag", "branch"] if rule["rule"] in GIT_RULES else ["sha256"]
    pins = [rule[key] for key in keys if key in rule]
    if len(pins) != 1 or not isinstance(pins[0], str):
        raise ValueError(f"The WORKSPACE pins {rule['name']} by none or several of {', '.join(keys)}")
    return pins[0]


def license_files(settings):
    """The license files of a linked repository, each a path and whether only its leading comment counts."""
    rows = []
    for row in settings["files"]:
        row = {"path": row} if isinstance(row, str) else dict(row)
        path = PurePosixPath(row["path"])
        if path.is_absolute() or ".." in path.parts or set(row) - {"path", "comment"}:
            raise ValueError(f"Invalid license file in the Typesense notice configuration: {row}")
        rows.append({"path": str(path), "comment": bool(row.get("comment"))})
    return rows


def leading_comment(text, path):
    """The comment a C or C++ file opens with, where libraries that ship no license file keep it."""
    text = text.lstrip()
    if text.startswith("/*"):
        end = text.find("*/")
        if end > 0:
            return text[: end + 2]
    elif text.startswith("//"):
        lines = []
        for line in text.splitlines():
            if not line.startswith("//"):
                break
            lines.append(line)
        return "\n".join(lines)
    raise ValueError(f"{path} opens with no comment")


def archive_member(content, prefix, path):
    """The bytes of `path` under `prefix` in a tar or zip archive, or None when it holds none."""
    name = str(PurePosixPath(prefix, path)) if prefix else path
    if zipfile.is_zipfile(content):
        with zipfile.ZipFile(content) as archive:
            try:
                return archive.read(name)
            except KeyError:
                return None
    with tarfile.open(content) as archive:
        try:
            member = archive.getmember(name)
        except KeyError:
            return None
        if not member.isfile():
            return None
        return archive.extractfile(member).read()


def license_text(data, row):
    text = data.decode("utf-8", errors="replace")
    return leading_comment(text, row["path"]) if row["comment"] else text


def workspace_of(source):
    """The WORKSPACE at the root of a source archive of Typesense."""
    with tarfile.open(source) as archive:
        members = [
            member
            for member in archive.getmembers()
            if PurePosixPath(member.name).parts[1:] == ("WORKSPACE",)
        ]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("The Typesense source archive has no single WORKSPACE at its root")
        return archive.extractfile(members[0]).read().decode()


def reference_commits(repository, rule, release, github):
    """The commits a tag or branch of a GitHub repository gives for a Typesense release.

    A branch gives its newest commit at the date of the release's commit and at its
    publication, the build having run between the two. A tag gives the commit it names
    now, a tag having no history to read at a date.
    """
    api = f"https://api.github.com/repos/{repository}/commits"
    try:
        if "tag" in rule:
            return {github(f"{api}/{quote(rule['tag'], safe='')}")["sha"]}
        commits = set()
        for date in (release["created_at"], release["published_at"]):
            rows = github(
                f"{api}?sha={quote(rule['branch'], safe='')}&until={quote(date, safe=':')}&per_page=1"
            )
            if not rows:
                raise ValueError(f"no commit at {date}")
            commits.add(rows[0]["sha"])
        return commits
    except (OSError, ValueError) as error:
        raise ValueError(f"{repository} could not give the commit of {pin(rule)}: {error}") from error


def plan_notices(archive, config, cache, release, github):
    """Each linked repository of a Typesense source archive with the planned sources of its license files.

    A repository from GitHub gives its files at the pinned commit, which raw URLs address
    immutably; a tag or branch pin names the commit it was reviewed at and the Typesense
    release it was resolved for, and another release resolves it again through `github`.
    An archive gives them from its own bytes, checked against the WORKSPACE checksum.
    """
    repositories = workspace_repositories(workspace_of(archive))
    linked, build = config["linked"], set(config["build"])
    if overlap := sorted(build & set(linked)):
        raise ValueError(
            f"The Typesense notice configuration lists as linked and build-only: {', '.join(overlap)}"
        )
    if unknown := sorted(set(repositories) - build - set(linked)):
        raise ValueError(
            f"Typesense declares repositories its notice configuration does not classify: {', '.join(unknown)}"
        )
    if stale := sorted((build | set(linked)) - set(repositories)):
        raise ValueError(f"Typesense no longer declares: {', '.join(stale)}")
    builds = {
        name: rule
        for name, rule in repositories.items()
        if "build_file" in rule or "build_file_content" in rule
    }
    reached = linked_repositories(archive, builds, config["tree"]["target"])
    if undeclared := sorted(reached - set(repositories)):
        raise ValueError(
            f"The Typesense server links repositories its WORKSPACE does not declare: {', '.join(undeclared)}"
        )
    if built := sorted(reached & build):
        raise ValueError(
            f"The Typesense server links repositories its notice configuration lists as build-only: {', '.join(built)}"
        )
    notices = []
    for name, settings in sorted(linked.items()):
        rule = repositories[name]
        pinned = pin(rule)
        if pinned != settings["pin"]:
            raise ValueError(
                f"Typesense now pins {name} at {pinned}, its notice was reviewed at {settings['pin']}"
            )
        files = license_files(settings)
        row = {"name": name, "license": settings["license"], "os": settings.get("os")}
        if rule["rule"] in GIT_RULES:
            commit = rule.get("commit") or settings.get("commit")
            if "commit" in rule and "commit" in settings:
                raise ValueError(f"The WORKSPACE already pins {name} by commit")
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                raise ValueError(f"The notice of {name} names no commit for its {pinned}")
            match = GITHUB.fullmatch(rule.get("remote", ""))
            if match is None:
                raise ValueError(f"{name} is not a GitHub repository")
            repository = match.group(1)
            if "commit" not in rule:
                if not settings.get("release"):
                    raise ValueError(f"The notice of {name} names no release its {pinned} was resolved for")
                if settings["release"] != release["tag_name"]:
                    found = reference_commits(repository, rule, release, github)
                    if found != {commit}:
                        raise ValueError(
                            f"Typesense {release['tag_name']} builds {name} from {pinned} at "
                            f"{', '.join(sorted(found))}, its notice was reviewed at {commit} "
                            f"for {settings['release']}"
                        )
            row |= {"source": f"https://github.com/{repository}", "revision": commit, "files": []}
            for file in files:
                url = f"https://raw.githubusercontent.com/{repository}/{commit}/{file['path']}"
                planned = cache.source(url)
                license_text(cache.content(planned).read_bytes(), file)
                row["files"].append(file | planned)
        elif rule["rule"] == "http_archive":
            urls = rule.get("urls") or [rule.get("url")]
            planned, errors = None, []
            for url in urls:
                try:
                    planned = cache.source(url, expected=pinned)
                    break
                except Exception as error:  # Bazel tries each mirror in turn.
                    errors.append(f"{url}: {error}")
            if planned is None:
                raise ValueError(f"No archive of {name} could be fetched: {'; '.join(errors)}")
            prefix = rule.get("strip_prefix", "")
            for file in files:
                data = archive_member(cache.content(planned), prefix, file["path"])
                if data is None:
                    raise ValueError(f"The archive of {name} holds no {file['path']}")
                license_text(data, file)
            row |= {
                "source": planned["url"],
                "revision": pinned,
                "archive": planned | {"prefix": prefix},
                "files": files,
            }
        else:
            raise ValueError(f"{name} is a single file, which no library is")
        notices.append(row)
    return notices


def mirrored_sources(notices, cache):
    """The corresponding source of each copyleft library, by repository name.

    An archive is the one the WORKSPACE checksums. A Git repository is the GitHub
    archive of its pinned commit, hashed here like the tag archive of Typesense.
    """
    sources = {}
    for row in notices:
        if not copyleft(row["license"], row["name"]):
            continue
        if "archive" in row:
            sources[row["name"]] = source(row["name"], row["archive"]["url"], row["archive"]["sha256"])
        else:
            url = f"{row['source']}/archive/{row['revision']}.tar.gz"
            sources[row["name"]] = source(row["name"], url, cache.source(url)["sha256"])
    return sources


def for_target(notices, os_name):
    """The notices of the repositories linked on one platform."""
    return [
        {key: value for key, value in row.items() if key != "os"}
        for row in notices
        if row["os"] is None or os_name in row["os"]
    ]


def render(rows, title, target):
    """The Markdown notice of the libraries a Typesense build links, with each license text."""
    introduction = (
        f"The {target} build of {title} links the libraries below, which the Bazel WORKSPACE of its "
        "release tag declares. Each section names a repository as that WORKSPACE does, the revision "
        "it pins and its license, and reproduces the license files of that revision."
    )
    lines = [f"# Libraries in {title}", "", textwrap.fill(introduction, 88)]
    for row, texts in rows:
        lines += [
            "",
            f"## {row['name']}",
            "",
            f"- Source: {row['source']}",
            f"- Revision: {row['revision']}",
            f"- License: {row['license']}",
        ]
        if not texts:
            lines += ["", "The repository carries no license file at this revision."]
        for path, text in texts:
            lines += ["", f"### {path}", "", "````text", text.rstrip("\n"), "````"]
    return "\n".join(lines) + "\n"


def generate(notices, tree, fetch, title, target, destination):
    """Writes the notice of one Typesense build, `fetch` returning the path of a planned source.

    It names the libraries the build links, then the third-party files of its own tree.
    """
    rows = []
    for row in notices:
        texts = []
        if "archive" in row:
            content = fetch(row["archive"])
            for file in row["files"]:
                data = archive_member(content, row["archive"]["prefix"], file["path"])
                if data is None:
                    raise ValueError(f"The archive of {row['name']} holds no {file['path']}")
                texts.append((file["path"], license_text(data, file)))
        else:
            for file in row["files"]:
                texts.append((file["path"], license_text(Path(fetch(file)).read_bytes(), file)))
        rows.append((row, texts))
    Path(destination).write_text(render(rows, title, target) + render_tree(tree, fetch, title))
