"""Select dbt resources, validate local files and reverse verified unified hunks."""

import json
import re
from pathlib import Path
from decimal import Decimal


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_json(data):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate JSON key")
        return obj

    return json.loads(data, parse_float=Decimal, object_pairs_hook=unique)


def read_json(path):
    obj = parse_json(Path(path).read_text("utf-8"))
    require(isinstance(obj, dict), "expected a JSON object")
    return obj


def safe_path(name):
    path = Path(name)
    require(
        not path.is_absolute()
        and ".." not in path.parts
        and not re.search(r"[\x00-\x1f\\`|<>]", name),
        "invalid project path",
    )
    return path.as_posix()


def models(manifest):
    result = {}
    for uid, node in manifest["nodes"].items():
        if node.get("resource_type") != "model" or node.get("language", "sql") != "sql":
            continue
        name = safe_path(node["original_file_path"])
        require(name not in result, "ambiguous model path")
        result[name] = (uid, node)
    return result


def patches(path):
    """Read conventional git unified text diff, including zero-context hunks."""
    text = path.read_text("utf-8")
    if not text.strip():
        return {}
    lines = text.splitlines()
    result = {}
    name = None
    saw_header = False
    pending_sql = None
    unsupported = "incomplete or unsupported SQL patch; compare both manifests"
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("diff --git "):
            require(pending_sql is None, unsupported)
            saw_header = True
            name = None
            # Metadata-only renames, binary files and truncated Git sections
            # must never look like an empty documentation change.
            if line.rstrip('"').lower().endswith(".sql"):
                pending_sql = line
        elif line.startswith("--- "):
            origin = line[4:].split("\t")[0]
            source_sql = origin.rstrip('"').lower().endswith(".sql")
            if i == len(lines) or not lines[i].startswith("+++ "):
                require(not source_sql, unsupported)
                continue
            saw_header = True
            target = lines[i][4:].split("\t")[0]
            i += 1
            if target != "/dev/null":
                if source_sql:
                    require('"' not in origin and target.lower().endswith(".sql"), unsupported)
                if pending_sql is not None:
                    require(pending_sql.endswith(" " + target), unsupported)
                if target.rstrip('"').lower().endswith(".sql"):
                    require('"' not in target, unsupported)
            pending_sql = None
            if target == "/dev/null" or not target.lower().endswith(".sql"):
                name = None
                continue
            name = safe_path(target.removeprefix("b/"))
            require(name not in result, "repeated diff path")
            result[name] = []
        elif line.startswith("+++ "):
            require(not line[4:].split("\t")[0].rstrip('"').lower().endswith(".sql"), unsupported)
        elif name and line.startswith("@@ "):
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            require(match, "invalid hunk header")
            a, n, b, m = map(int, match.groups("1"))
            old, new = [], []
            while len(old) < n or len(new) < m:
                require(i < len(lines), "truncated diff")
                row = lines[i]
                i += 1
                if row.startswith("\\ No newline"):
                    continue
                require(row and row[0] in " +-", "invalid hunk line")
                if row[0] != "+":
                    old.append(row[1:])
                if row[0] != "-":
                    new.append(row[1:])
            require((len(old), len(new)) == (n, m), "invalid hunk counts")
            result[name].append((a - bool(n), b - bool(m), old, new))
    require(pending_sql is None, unsupported)
    require(saw_header and all(result.values()), "expected a unified diff with SQL hunks")
    return result


def reverse(sql, hunks):
    lines = sql.splitlines()
    base = []
    cursor = 0
    for a, b, old, new in hunks:
        require(
            cursor <= b <= len(lines) and lines[b : b + len(new)] == new, "diff does not match head"
        )
        base.extend(lines[cursor:b])
        require(len(base) == a, "inconsistent diff offsets")
        base.extend(old)
        cursor = b + len(new)
    return "\n".join(base + lines[cursor:])


def raw(node):
    return node.get("raw_code", node.get("raw_sql"))


def analysis_inputs(node, manifest):
    """Compare only fields that affect SQL, relation resolution or scan estimates."""
    dependencies = {}
    for uid in node.get("depends_on", {}).get("nodes", []):
        source = manifest["nodes"].get(uid) or manifest.get("sources", {}).get(uid, {})
        dependencies[uid] = (
            source.get("name"), source.get("source_name"), source.get("package_name"),
            source.get("relation_name"), source.get("identifier"), source.get("alias"),
            (source.get("config") or {}).get("partition_by"),
        )
    return (
        node.get("config"), node.get("name"), node.get("relation_name"), node.get("alias"),
        node.get("compiled_code") or node.get("compiled_sql"), dependencies,
    )


def project_sql(root, path):
    file = (root / path).resolve(strict=True)
    require(file.is_relative_to(root) and file.is_file(), "invalid model file")
    return file.read_text("utf-8")


def select(args, manifest, previous):
    current = models(manifest)
    base = models(previous) if previous is not None else {}
    by_id = {uid: node for uid, node in base.values()}
    diff = patches(args.diff) if args.diff else {}
    names = set(diff) | {safe_path(name) for name in args.changed}
    root = args.project.resolve() if args.project else None
    if args.diff is not None and previous is not None and args.mode == "enforce":
        # Even a syntactically complete patch can omit an entire changed
        # model, for instance after macro expansion or a partial download.
        for path in current.keys() - names:
            uid, node = current[path]
            prior = by_id.get(uid)
            local = project_sql(root, path) if root else None
            require(
                prior is not None and path == safe_path(prior["original_file_path"])
                and raw(prior) == raw(node) and raw(node) and raw(node).strip()
                and (local is None or local.splitlines() == raw(node).splitlines())
                and analysis_inputs(prior, previous) == analysis_inputs(node, manifest),
                "diff excludes a changed SQL model; compare both manifests without a diff",
            )
    if args.diff is not None and not names:
        return
    require(names <= current.keys(), "changed SQL file missing from manifest")
    require(current, "manifest contains no SQL models")
    for path in sorted(names or current.keys()):
        uid, node = current[path]
        sql = project_sql(root, path) if root else raw(node)
        require(sql and sql.strip(), "missing head SQL")
        prior = by_id.get(uid, base.get(path, (None, None))[1])
        before = raw(prior) if prior else ("" if previous is not None else None)
        if prior:
            require(before and before.strip(), "missing base SQL")
        if path in diff:
            reconstructed = reverse(sql, diff[path])
            if prior:
                require(before.splitlines() == reconstructed.splitlines(), "base and diff disagree")
            before = reconstructed
        if (
            previous is not None
            and not names
            and prior
            and before == sql
            and analysis_inputs(prior, previous) == analysis_inputs(node, manifest)
        ):
            continue
        yield uid, path, node, sql, prior, before
