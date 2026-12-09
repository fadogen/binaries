"""Adapt verified receipts to the catalogues consumed by Fadogen."""

from copy import deepcopy

from native_packages.planning import identity, validate_receipt

from .php import COMPILED, validate_php_receipt


def catalogue_name(package):
    name = package["service"]
    if package["os"] != "any":
        name += f"-{package['os']}-{package['arch']}"
    return f"metadata-{name}.json"


def record_path(package):
    if package["service"] in COMPILED:
        return [package["major"]]
    if package["service"] == "reverb":
        return ["reverb"]
    return []


def previous_record(package, catalogues):
    record = catalogues.get(catalogue_name(package), {})
    for key in record_path(package):
        record = record.get(key, {})
    if not isinstance(record, dict):
        raise ValueError(f"Invalid catalogue record for {identity(package)}")
    return record


def selected_packages(packages, catalogues, *, force=False):
    selected = []
    for package in packages:
        previous = previous_record(package, catalogues)
        field = "version" if package["service"] == "sshpass" else "latest"
        # Only a build gathers the corresponding source of compiled PHP, so a
        # record published without it is built again until its sources are mirrored.
        unsourced = package.get("engine") == "spc" and "sources" not in previous
        if (
            force
            or unsourced
            or previous.get(field) != package["version"]
            or previous.get("deps") != package["deps"]
        ):
            selected.append(package)
    return selected


def matching_modules(catalogues, receipts, packages):
    """Hold back each FrankenPHP receipt whose PHP loads other modules than PHP.

    A branch's FrankenPHP must load the modules of its PHP on the same target,
    less the extensions its plan leaves out: the PHP built in this run, or else
    the one published. Returns the receipts to publish and the identities of
    the FrankenPHP packages that differ, including a published one that a new
    PHP leaves behind, which keeps its record and is only reported.
    """

    def branch(row):
        return row["major"], row["os"], row["arch"]

    def published(row, service):
        return previous_record(row | {"service": service}, catalogues).get("modules")

    without = {branch(row): set(row["without"]) for row in packages if row["service"] == "frankenphp"}

    def frankenphp_modules(row, modules):
        """The modules a branch's FrankenPHP must load beside a PHP that loads `modules`."""
        if modules is None:
            return None
        return [name for name in modules if name not in without.get(branch(row), set())]

    php = {branch(row): row.get("modules") for row in receipts if row["service"] == "php"}
    built = {branch(row) for row in receipts if row["service"] == "frankenphp"}
    accepted, mismatched = [], set()
    for receipt in receipts:
        if receipt["service"] == "frankenphp":
            reference = php[branch(receipt)] if branch(receipt) in php else published(receipt, "php")
            expected = frankenphp_modules(receipt, reference)
            if expected is None or receipt.get("modules") != expected:
                mismatched.add(identity(receipt))
                continue
        elif receipt["service"] == "php" and branch(receipt) not in built:
            current = published(receipt, "frankenphp")
            if current is not None and current != frankenphp_modules(receipt, receipt.get("modules")):
                mismatched.add(identity(receipt | {"service": "frankenphp"}))
        accepted.append(receipt)
    return accepted, sorted(mismatched)


def merge_catalogues(catalogues, receipts, packages):
    expected = {identity(package): package for package in packages}
    if len(expected) != len(packages):
        raise ValueError("Duplicate package in the plan")
    result, seen = deepcopy(catalogues), set()
    # The complete plan already contains PHP.net's validated support policy.
    # Failed builds retain their published record; retired branches do not.
    for name in {catalogue_name(row) for row in packages if row["service"] in COMPILED}:
        supported = {row["major"] for row in packages if catalogue_name(row) == name}
        result[name] = {major: row for major, row in result.get(name, {}).items() if major in supported}
    for receipt in receipts:
        key = identity(receipt)
        if key not in expected or key in seen:
            raise ValueError(f"Unexpected or duplicate receipt: {key}")
        package = expected[key]
        if package["service"] in COMPILED:
            validate_php_receipt(package, receipt)
        else:
            validate_receipt(package, receipt)
        name = catalogue_name(package)
        field = "version" if package["service"] == "sshpass" else "latest"
        record = {field: receipt["version"], **{key: receipt[key] for key in ["sha256", "filename", "deps"]}}
        if package["service"] in COMPILED:
            record.update(releaseDate=package["releaseDate"], isEol=False)
            for extension in ["xdebug", "redis"]:
                if extension in package:
                    record[extension] = package[extension]
            # The modules the qualification loaded: those of a branch's FrankenPHP
            # must equal those of its PHP, less the extensions it leaves out.
            if "modules" in receipt:
                record["modules"] = receipt["modules"]
        if package["service"] == "frankenphp":
            record["frankenphp"] = validate_php_receipt(package, receipt)["frankenphp"]
        path = record_path(package)
        if path:
            parent = result.setdefault(name, {})
            for key in path[:-1]:
                parent = parent.setdefault(key, {})
            parent[path[-1]] = record
        else:
            result[name] = record
        seen.add(identity(receipt))
    return result
