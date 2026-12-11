"""Notices of the third-party files inside the Typesense tree that its server compiles.

Beyond the repositories its WORKSPACE declares, Typesense keeps third-party code in its
own tree, copied or adapted. The files the server compiles are those its BUILD names
for the `typesense-server` target, resolved through its local targets. The configuration
lists each third-party component with its files, its license and where its license text
lives: a comment of the file itself, a file of the upstream project at a commit, or a
notice written in the configuration. It pins the credits of every file it lists, the
comment lines naming a copyright, a license, an author or another project, and a file
of the server with credits the configuration does not list, or with other credits than
those reviewed, fails the plan. The same reading follows what the server links into the
BUILD files the tree keeps for external repositories, which the library notices check
against their classification.
"""

import ast
import hashlib
import re
import tarfile
import textwrap
from pathlib import Path, PurePosixPath

# Comment lines that name where code comes from or under which terms.
CREDIT = re.compile(
    r"copyright|\(c\)\s*\d|\blicen[cs]|\bspdx\b|\bauthors?\b|\badapted\b|\bported\b|\bderived\b"
    r"|\btaken from\b|\bborrowed\b|\binspired by\b|https?://",
    re.IGNORECASE,
)
# The arguments of a BUILD target that bring files or other targets into it.
INPUTS = ("srcs", "hdrs", "textual_hdrs", "deps")
# The arguments that name what a target links: lists of labels, then single labels.
LINKS = (*INPUTS, "implementation_deps", "additional_linker_inputs", "dynamic_deps")
LINK = ("actual", "malloc")
# The rules whose links the arguments above name, those of rules_foreign_cc included. A
# target of another rule or of a macro may link what no argument shows, so reaching one
# fails the walk.
RULES = {
    "alias",
    "cc_binary",
    "cc_import",
    "cc_library",
    "cmake",
    "configure_make",
    "filegroup",
    "genrule",
    "make",
}


def comments(text):
    """The comments of a C or C++ file in order, a run of line comments counting as one.

    String and character literals are skipped, raw strings included, so that a comment
    marker inside one opens no comment.
    """
    blocks, lines, index, length = [], [], 0, len(text)
    previous = 0

    def close():
        if lines:
            blocks.append("\n".join(lines))
            lines.clear()

    while index < length:
        if text.startswith("//", index):
            end = text.find("\n", index)
            end = length if end < 0 else end
            # Only blank space separates a line comment from the one before it.
            if lines and text[previous:index].count("\n") > 1 or text[previous:index].strip():
                close()
            lines.append(text[index:end])
            previous = index = end
        elif text.startswith("/*", index):
            close()
            end = text.find("*/", index + 2)
            if end < 0:
                raise ValueError("A comment is never closed")
            blocks.append(text[index : end + 2])
            previous = index = end + 2
        elif match := re.match(r'R"([^ ()\\\t\n]{0,16})\(', text[index:]):
            end = text.find(f'){match.group(1)}"', index + match.end())
            if end < 0:
                raise ValueError("A raw string is never closed")
            index = end + len(match.group(1)) + 2
        elif text[index] in "\"'":
            quote, index = text[index], index + 1
            while index < length and text[index] != quote:
                if text[index] == "\n" and quote == "'":
                    break
                index += 2 if text[index] == "\\" else 1
            index += 1
        else:
            index += 1
    close()
    return blocks


def credits(text):
    """The comment lines of a file that name a copyright, a license, an author or another project."""
    found = []
    for block in comments(text):
        found += [line.strip() for line in block.splitlines() if CREDIT.search(line)]
    return found


def credit_digest(lines):
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def evaluate(node, path):
    """The labels and patterns a BUILD expression names: lists, `+`, `glob` and every branch of `select`."""
    if isinstance(node, ast.List):
        return [item for element in node.elts for item in evaluate(element, path)]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return evaluate(node.left, path) + evaluate(node.right, path)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "glob" and len(node.args) == 1 and not node.keywords:
            return evaluate(node.args[0], path)
        if node.func.id == "select" and len(node.args) == 1 and isinstance(node.args[0], ast.Dict):
            return [item for value in node.args[0].values for item in evaluate(value, path)]
    raise ValueError(f"Typesense's BUILD computes the {path} in a way not read here")


def targets_of(build, owner="Typesense"):
    """The targets a BUILD file declares by name, and the value of each name it assigns at its top level.

    A name assigned twice, augmented, assigned in pieces or changed through one of its
    methods, such as `append`, has no value here, so an expression reading it fails.
    """
    module = ast.parse(build)
    targets, constants, changed = {}, {}, set()
    for node in module.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in constants:
                changed.add(node.targets[0].id)
            constants[node.targets[0].id] = node.value
    for node in ast.walk(module):
        stores = []
        if isinstance(node, ast.Assign) and not (
            node in module.body and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        ):
            stores = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            stores = [node.target]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            stores = [node.func.value]
        changed |= {name.id for store in stores for name in ast.walk(store) if isinstance(name, ast.Name)}
    constants |= dict.fromkeys(changed)
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names = [keyword.value for keyword in node.keywords if keyword.arg == "name"]
            if names and isinstance(names[0], ast.Constant) and isinstance(names[0].value, str):
                if names[0].value in targets:
                    raise ValueError(f"{owner}'s BUILD declares {names[0].value} twice")
                targets[names[0].value] = node
    return targets, constants


def server_patterns(build, target):
    """The paths and glob patterns of the tree that a BUILD target compiles, through its local targets."""
    targets, _ = targets_of(build)
    patterns, seen, pending = set(), set(), [target]
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name not in targets:
            raise ValueError(f"Typesense's BUILD declares no target {name}")
        for keyword in targets[name].keywords:
            if keyword.arg not in INPUTS:
                continue
            for item in evaluate(keyword.value, f"{keyword.arg} of {name}"):
                if item.startswith(":"):
                    pending.append(item[1:])
                elif item.startswith("//"):
                    raise ValueError(f"{name} depends on another package of the tree: {item}")
                elif not item.startswith("@"):
                    # External repositories carry the notices of the WORKSPACE.
                    patterns.add(item)
    return sorted(patterns)


def glob_pattern(pattern):
    """The regular expression of a Bazel glob: `*` and `?` within a segment, `**` across segments."""
    parts, regex = pattern.split("/"), ""
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            regex += ".*" if last else "(?:[^/]+/)*"
            continue
        regex += "".join(
            "[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in part
        )
        regex += "" if last else "/"
    return re.compile(regex)


def compiled(paths, patterns):
    """The paths of the tree that a pattern of the server names, as Bazel's glob reads them."""
    expressions = [glob_pattern(pattern) for pattern in patterns]
    return sorted(path for path in paths if any(expression.fullmatch(path) for expression in expressions))


def tree_reader(archive):
    """The root of an open Typesense source archive, its files by path and a function reading one."""
    members = [member for member in archive.getmembers() if member.isfile()]
    prefixes = {PurePosixPath(member.name).parts[0] for member in members}
    if len(prefixes) != 1:
        raise ValueError("The Typesense source archive has no single root")
    [prefix] = prefixes
    files = {
        str(PurePosixPath(*PurePosixPath(member.name).parts[1:])): member
        for member in members
        if len(PurePosixPath(member.name).parts) > 1
    }

    def read(path):
        if path not in files:
            raise ValueError(f"The Typesense source archive has no {path}")
        return archive.extractfile(files[path]).read().decode("utf-8", errors="replace")

    return prefix, files, read


def tree_files(source, target):
    """The root of a Typesense source archive and the text of each file `target` compiles."""
    with tarfile.open(source) as archive:
        prefix, files, read = tree_reader(archive)
        if "BUILD" not in files:
            raise ValueError("The Typesense source archive has no BUILD at its root")
        build = read("BUILD")
        patterns = server_patterns(build, target)
        texts = {path: read(path) for path in compiled(files, patterns)}
    return prefix, texts


def value_of(node, names, path):
    """The value of a BUILD expression made of strings and lists of strings.

    It reads literals, `+`, names assigned at the top level, a comprehension over a list,
    and every branch of a `select`, a select of strings giving the list of them. A `glob`
    matches files of the package, never a target, so it stands for no label.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [value_of(element, names, path) for element in node.elts]
        if all(isinstance(item, str) for item in items):
            return items
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = value_of(node.left, names, path), value_of(node.right, names, path)
        if type(left) is type(right):
            return left + right
    elif isinstance(node, ast.Name) and names.get(node.id) is not None:
        return value_of(names[node.id], {**names, node.id: None}, path)
    elif isinstance(node, ast.ListComp) and len(node.generators) == 1:
        [generator] = node.generators
        items = value_of(generator.iter, names, path)
        if isinstance(generator.target, ast.Name) and not generator.ifs and isinstance(items, list):
            values = [
                value_of(node.elt, {**names, generator.target.id: ast.Constant(item)}, path) for item in items
            ]
            if all(isinstance(item, str) for item in values):
                return values
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "glob":
            return []
        if node.func.id == "select" and len(node.args) == 1 and isinstance(node.args[0], ast.Dict):
            branches = [value_of(value, names, path) for value in node.args[0].values]
            if all(isinstance(branch, list) for branch in branches):
                return [item for branch in branches for item in branch]
            # A select of single labels, as `actual` takes, stands for each of them.
            if all(isinstance(branch, str) for branch in branches):
                return branches
    raise ValueError(f"The {path} is computed in a way not read here")


def label_parts(item):
    """The repository, package and target of an absolute label, `@repo` naming `@repo//:repo`."""
    repository, separator, rest = item.removeprefix("@").partition("//")
    if not separator:
        return repository, "", repository
    package, colon, target = rest.partition(":")
    return repository, package, target if colon else package.rsplit("/", 1)[-1]


def build_file_path(label):
    """The path in the tree of a BUILD file the WORKSPACE gives a repository, such as `//bazel:zlib.BUILD`."""
    label = label.removeprefix("@") if label.startswith("@//") else label
    if not label.startswith("//") or ":" not in label:
        raise ValueError(f"The WORKSPACE names a BUILD file outside the tree: {label}")
    package, _, name = label[2:].partition(":")
    return str(PurePosixPath(package, name))


def build_of(repository, rule, read):
    """The BUILD the WORKSPACE gives a repository: a file of the tree or the text of its rule."""
    if "build_file" in rule and "build_file_content" in rule:
        raise ValueError(f"The WORKSPACE gives {repository} a BUILD file and a BUILD content")
    if "build_file_content" in rule:
        return rule["build_file_content"]
    return read(build_file_path(rule["build_file"]))


def linked_repositories(source, builds, target):
    """The external repositories that `target` links as far as the BUILD files of the tree show.

    The walk starts at `target` in the tree's BUILD and follows each label of what a target
    links, every branch of a `select` included, into the BUILD the WORKSPACE gives a
    repository: `builds` holds, by repository name, the rule naming its `build_file` in the
    tree or its `build_file_content`. A repository built from a BUILD file of its own, or a
    package of its own, ends the walk there: what it links in turn is not seen here.
    """
    reached, seen, pending, parsed = set(), set(), [("", target)], {}
    with tarfile.open(source) as archive:
        _, _, read = tree_reader(archive)
        while pending:
            repository, name = pending.pop()
            if (repository, name) in seen:
                continue
            seen.add((repository, name))
            if repository:
                reached.add(repository)
                # A package of the repository other than its root has a BUILD file of its own.
                if repository not in builds or name is None:
                    continue
            if repository not in parsed:
                build = build_of(repository, builds[repository], read) if repository else read("BUILD")
                parsed[repository] = targets_of(build, repository or "Typesense")
            targets, constants = parsed[repository]
            if name not in targets:
                if (repository, name) == ("", target):
                    raise ValueError(f"Typesense's BUILD declares no target {name}")
                # A label that names no target names a file of the package.
                continue
            owner = f"the BUILD of {repository or 'Typesense'}"
            if (rule := targets[name].func.id) not in RULES:
                raise ValueError(f"{name} in {owner} is a {rule}, whose links are not read here")
            for keyword in targets[name].keywords:
                if keyword.arg not in LINKS + LINK:
                    continue
                where = f"{keyword.arg} of {name} in {owner}"
                items = value_of(keyword.value, constants, where)
                if isinstance(items, str) and keyword.arg in LINK:
                    items = [items]
                if not isinstance(items, list):
                    raise ValueError(f"The {where} is no list")
                for item in items:
                    if item.startswith("//external:"):
                        raise ValueError(f"The {where} binds through {item}, which is not read here")
                    if item.startswith("@"):
                        other, package, other_target = label_parts(item)
                        pending.append((other, other_target) if not package else (other, None))
                    elif item.startswith("//"):
                        _, package, other_target = label_parts(f"@{repository}{item}")
                        if package and not repository:
                            raise ValueError(f"{name} depends on another package of the tree: {item}")
                        if not package:
                            pending.append((repository, other_target))
                    elif item.startswith(":") or item in targets:
                        pending.append((repository, item.removeprefix(":")))
    return reached


def text_of(text, indexes, path):
    """The license text a component keeps in comments of one of its files, by their positions."""
    blocks = comments(text)
    for index in indexes:
        if not -len(blocks) <= index < len(blocks):
            raise ValueError(f"{path} has no comment {index}")
    return "\n\n".join(blocks[index] for index in indexes)


def valid_indexes(indexes):
    return (
        isinstance(indexes, list)
        and indexes
        and all(isinstance(index, int) and not isinstance(index, bool) for index in indexes)
    )


def plan_tree_notices(tree, archive, config, cache):
    """The third-party components of the server's tree with the sources of their license texts.

    `tree` is the corresponding source of the release tag, its archive mirrored from
    `upstream`, and `archive` the local path of that archive.
    """
    settings = config["tree"]
    prefix, texts = tree_files(archive, settings["target"])
    components, own = settings["components"], settings["own"]
    listed = {}
    for component in components:
        for path, digest in component["files"].items():
            if path in listed:
                raise ValueError(f"The Typesense tree notice lists {path} twice")
            listed[path] = digest
    for path, row in own.items():
        if path in listed:
            raise ValueError(f"The Typesense tree notice lists {path} as third-party and as Typesense's")
        if not row.get("reason"):
            raise ValueError(f"The Typesense tree notice gives no reason why {path} is Typesense's")
        listed[path] = row["credits"]
    if stale := sorted(set(listed) - set(texts)):
        raise ValueError(f"The Typesense server no longer compiles: {', '.join(stale)}")
    unreviewed = sorted(path for path, text in texts.items() if credits(text) and path not in listed)
    if unreviewed:
        raise ValueError(
            "The Typesense server compiles files whose credits its tree notice does not review: "
            + "; ".join(f"{path}: {' | '.join(credits(texts[path]))}" for path in unreviewed)
        )
    for path, digest in sorted(listed.items()):
        if credit_digest(credits(texts[path])) != digest:
            raise ValueError(
                f"The credits of {path} changed since its review: {' | '.join(credits(texts[path]))}"
            )
    rows = []
    for component in components:
        row = {key: component[key] for key in ["name", "source", "license"]}
        row["files"] = sorted(component["files"])
        spec = component.get("text")
        if spec is not None and "gap" in component:
            raise ValueError(f"The Typesense tree notice gives {component['name']} a text and a gap")
        if spec is None:
            if not component.get("gap"):
                raise ValueError(f"The Typesense tree notice gives {component['name']} no text and no reason")
            row["gap"] = component["gap"]
        elif set(spec) == {"comments"} and valid_indexes(spec["comments"]):
            for path in row["files"]:
                text_of(texts[path], spec["comments"], path)
            row["text"] = {"comments": list(spec["comments"])}
        elif set(spec) == {"url"}:
            row["text"] = {"url": spec["url"], **cache.source(spec["url"])}
        elif set(spec) == {"notice"} and spec["notice"].strip():
            row["text"] = dict(spec)
        else:
            raise ValueError(f"Invalid license text of {component['name']} in the Typesense tree notice")
        rows.append(row)
    return {
        "archive": {"url": tree["upstream"], "sha256": tree["sha256"], "prefix": prefix},
        "components": rows,
    }


def member_text(archive, prefix, path):
    """The text of a file of the tree in its source archive."""
    with tarfile.open(archive) as source:
        try:
            member = source.getmember(str(PurePosixPath(prefix, path)))
        except KeyError:
            raise ValueError(f"The Typesense source archive holds no {path}") from None
        if not member.isfile():
            raise ValueError(f"The Typesense source archive holds no {path}")
        return source.extractfile(member).read().decode("utf-8", errors="replace")


def render_tree(tree, fetch, title):
    """The Markdown section of the third-party files in the tree, `fetch` returning a planned source's path."""
    archive = fetch(tree["archive"])
    introduction = (
        f"The server of {title} also compiles third-party code that Typesense keeps in its own tree, "
        "copied or adapted. Each section names a component, the files of the tree that hold it, where "
        "it comes from and its license, and reproduces its license text."
    )
    lines = ["", f"# Third-party files in {title}", "", textwrap.fill(introduction, 88)]
    for row in tree["components"]:
        lines += [
            "",
            f"## {row['name']}",
            "",
            f"- Source: {row['source']}",
            f"- Files: {', '.join(f'`{path}`' for path in row['files'])}",
            f"- License: {row['license']}",
        ]
        text = row.get("text")
        if text is None:
            lines += ["", textwrap.fill(f"No license text is known: {row['gap']}", 88)]
        elif "comments" in text:
            seen = set()
            for path in row["files"]:
                body = text_of(member_text(archive, tree["archive"]["prefix"], path), text["comments"], path)
                if body not in seen:
                    seen.add(body)
                    lines += ["", f"### {path}", "", "````text", body.rstrip("\n"), "````"]
        elif "url" in text:
            body = Path(fetch(text)).read_bytes().decode("utf-8", errors="replace")
            lines += ["", f"### {text['url']}", "", "````text", body.rstrip("\n"), "````"]
        else:
            for paragraph in text["notice"].strip().split("\n\n"):
                lines += ["", paragraph if paragraph.startswith("- ") else textwrap.fill(paragraph, 88)]
    return "\n".join(lines) + "\n"
