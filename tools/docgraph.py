#!/usr/bin/env python3
"""docgraph: build docs/index.md from front matter and check the documentation graph.

    python3 tools/docgraph.py           write docs/index.md and report problems
    python3 tools/docgraph.py --check   write nothing; fail on errors or a stale index (CI)

Run from the repository root. Front matter is a flat YAML subset: `key: value`,
`key: [a, b]`, or `key:` followed by `- item` lines. Standard library only.
"""
import argparse
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote as url_unquote

PREFIXES = ("REQ", "ARCH", "DESIGN", "IMPL", "QA", "BUG", "REL")
ID_RE = re.compile(r"\b(?:%s)-\d{3,}\b" % "|".join(PREFIXES))
RELATIONS = {  # relationship -> allowed target types (None: same type as the source)
    "satisfies": {"REQ"}, "implements": {"REQ"}, "conforms_to": {"ARCH"},
    "realizes": {"DESIGN"}, "verifies": {"REQ", "BUG"}, "covers": {"IMPL"},
    "violates": {"REQ"}, "found_in": {"IMPL"}, "ships": {"REQ", "BUG"},
    "depends_on": None, "supersedes": None,
}
PATH_KEYS = ("code", "tests")
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
LINK = re.compile(r"\]\(([^)\s]+)\)")
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)


def kind(doc_id):
    return doc_id.split("-")[0]


def order(doc_id):
    return PREFIXES.index(kind(doc_id)), int(doc_id.split("-")[1])


def as_list(value):
    return value if isinstance(value, list) else [value] if value else []


def unquote(text):
    text = text.strip()
    return text[1:-1] if len(text) > 1 and text[0] == text[-1] and text[0] in "'\"" else text


def parse_front_matter(text):
    match = FRONT_MATTER.match(text)
    if not match:
        return None, text
    meta, current = {}, None
    for raw in match.group(1).splitlines():
        line = re.sub(r"\s+#\s.*$", "", raw).rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.match(r"\s*-\s+(.*)", line)
        if item and current:
            meta[current].append(unquote(item.group(1)))
            continue
        key, sep, value = line.partition(":")
        if not sep or line[0].isspace():
            continue  # nested structures are out of scope
        key, value = key.strip(), value.strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key] = [unquote(v) for v in value[1:-1].split(",") if v.strip()]
        else:
            meta[key] = unquote(value) if value else []
        current = key if isinstance(meta[key], list) else None
    return meta, text[match.end():]


def last_commit_date(paths):
    """Date (YYYY-MM-DD) of the last commit touching any of the paths; None without git."""
    try:
        result = subprocess.run(["git", "log", "-1", "--format=%cd", "--date=short", "--", *paths],
                                capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def load(docs_dir, index_path, errors, warnings):
    docs = {}
    for path in sorted(docs_dir.rglob("*.md")):
        if path == index_path:
            continue
        meta, body = parse_front_matter(path.read_text(encoding="utf-8").replace("\r\n", "\n"))
        doc_id = (meta or {}).get("id")
        if not isinstance(doc_id, str) or not doc_id:
            warnings.append(f"{path}: no `id` in front matter, so the graph cannot see it")
        elif not ID_RE.fullmatch(doc_id):
            errors.append(f"{path}: invalid ID {doc_id!r} (expected e.g. REQ-001)")
        elif doc_id in docs:
            errors.append(f"{path}: duplicate ID {doc_id} (also {docs[doc_id]['path']})")
        else:
            if path.stem != doc_id and not path.stem.startswith(doc_id + "-"):
                errors.append(f"{path}: file name should start with {doc_id}")
            docs[doc_id] = {"path": path, "meta": meta, "body": CODE.sub("", body)}
    return docs


def check(docs, errors, warnings):
    incoming = defaultdict(list)  # target -> [(source, relationship)]
    for doc_id, doc in docs.items():
        meta, path = doc["meta"], doc["path"]
        for key, value in meta.items():
            if key not in RELATIONS and key != "id" and any(
                    ID_RE.fullmatch(v.partition("@")[0].strip()) for v in as_list(value)):
                warnings.append(f"{doc_id}: `{key}` holds IDs but is not a known relationship")
        for relation, allowed in RELATIONS.items():
            for ref in as_list(meta.get(relation)):
                target, _, pin = (part.strip() for part in ref.partition("@"))
                if target not in docs:
                    errors.append(f"{doc_id}: {relation} {target}, which does not exist")
                    continue
                expected = allowed or {kind(doc_id)}
                if kind(target) not in expected:
                    errors.append(f"{doc_id}: {relation} must point to "
                                  f"{'/'.join(sorted(expected))}, not {target}")
                target_meta = docs[target]["meta"]
                if pin and pin != target_meta.get("version"):
                    warnings.append(f"{doc_id}: written against {target} v{pin}, which is now "
                                    f"v{target_meta.get('version')}; review and re-pin")
                if (relation != "supersedes" and target_meta.get("status") == "deprecated"
                        and meta.get("status") != "deprecated"):
                    warnings.append(f"{doc_id}: {relation} {target}, which is deprecated")
                incoming[target].append((doc_id, relation))
        for mentioned in sorted(set(ID_RE.findall(doc["body"])) - docs.keys()):
            errors.append(f"{doc_id}: mentions {mentioned}, which does not exist")
        for target in LINK.findall(doc["body"]):
            if target.startswith("#") or re.match(r"[a-zA-Z][\w+.-]*:", target):
                continue  # same-page anchor or external URL
            if not (path.parent / url_unquote(target.split("#")[0])).exists():
                errors.append(f"{doc_id}: broken link {target}")
        paths = [p for key in PATH_KEYS for p in as_list(meta.get(key))]
        for p in paths:
            if not Path(p).exists():
                errors.append(f"{doc_id}: path {p} does not exist")
        reviewed = meta.get("last_reviewed")
        changed = last_commit_date(paths) if paths and reviewed else None
        if changed and changed > str(reviewed):
            warnings.append(f"{doc_id}: code changed on {changed}, after last_reviewed {reviewed}")
    return incoming


def check_coverage(docs, incoming, warnings):
    def linked(target, *relations):
        return [s for s, r in incoming[target] if r in relations]

    for doc_id, doc in docs.items():
        meta, k = doc["meta"], kind(doc_id)
        if k == "REQ" and meta.get("status") == "approved":
            if not linked(doc_id, "implements", "satisfies"):
                warnings.append(f"{doc_id}: approved, but no DESIGN or ARCH addresses it")
            if not linked(doc_id, "verifies"):
                warnings.append(f"{doc_id}: approved, but no QA verifies it")
        elif k == "IMPL" and not as_list(meta.get("code")):
            warnings.append(f"{doc_id}: lists no code paths")
        elif k == "BUG":
            if not as_list(meta.get("violates")):
                warnings.append(f"{doc_id}: does not say which requirement it violates")
            if meta.get("status") == "resolved" and not linked(doc_id, "verifies"):
                warnings.append(f"{doc_id}: resolved, but no QA regression test verifies it")


def render_index(docs, incoming, docs_dir):
    def cell(text):
        return str(text).replace("|", "\\|")

    def linked(target, relation):
        return [s for s, r in incoming[target] if r == relation]

    def targets(doc_id, relation):
        return [t for t in (r.partition("@")[0].strip()
                            for r in as_list(docs[doc_id]["meta"].get(relation))) if t in docs]

    def joined(ids):
        return ", ".join(sorted(set(ids), key=order)) or "—"

    lines = ["# Documentation index", "",
             "<!-- Generated by tools/docgraph.py from front matter. Do not edit by hand. -->",
             "Each row lists its neighbours: `grep <ID> docs/index.md` returns a document "
             "and everything linked to it.", "",
             "## Catalog", "",
             "| ID | Title | Status | Summary | References | Referenced by |",
             "|---|---|---|---|---|---|"]
    for doc_id in sorted(docs, key=order):
        meta = docs[doc_id]["meta"]
        path = docs[doc_id]["path"].relative_to(docs_dir).as_posix()
        refs = "; ".join(f"{r} {', '.join(as_list(meta[r]))}" for r in RELATIONS if as_list(meta.get(r)))
        referenced_by = ", ".join(f"{s} {r}" for s, r in sorted(incoming[doc_id], key=lambda e: order(e[0])))
        lines.append(f"| [{doc_id}]({path}) | {cell(meta.get('title', ''))} | {meta.get('status', '')} "
                     f"| {cell(meta.get('summary', ''))} | {cell(refs)} | {referenced_by} |")
    lines += ["", "## Traceability", "",
              "| Requirement | Architecture | Design | Implementation | QA | Open bugs | Releases |",
              "|---|---|---|---|---|---|---|"]
    for req in sorted((d for d in docs if kind(d) == "REQ"), key=order):
        designs = linked(req, "implements")
        architecture = linked(req, "satisfies") + [a for d in designs for a in targets(d, "conforms_to")]
        implementations = [i for d in designs for i in linked(d, "realizes")]
        open_bugs = [b for b in linked(req, "violates") if docs[b]["meta"].get("status") == "open"]
        columns = [architecture, designs, implementations, linked(req, "verifies"), open_bugs,
                   linked(req, "ships")]
        lines.append(f"| {req} | " + " | ".join(joined(c) for c in columns) + " |")
    lines += ["", "## Code map", "", "| Path | Documented by |", "|---|---|"]
    code_map = defaultdict(list)
    for doc_id in sorted(docs, key=order):
        for key in PATH_KEYS:
            for p in as_list(docs[doc_id]["meta"].get(key)):
                code_map[p].append(doc_id)
    lines += [f"| `{p}` | {', '.join(ids)} |" for p, ids in sorted(code_map.items())]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Build docs/index.md and check the documentation graph.")
    parser.add_argument("--docs", default="docs", help="documentation folder (default: docs)")
    parser.add_argument("--check", action="store_true", help="write nothing; fail on errors or a stale index")
    args = parser.parse_args()
    docs_dir = Path(args.docs)
    if not docs_dir.is_dir():
        sys.exit(f"{docs_dir}/ not found; run from the repository root")
    index_path = docs_dir / "index.md"
    errors, warnings = [], []
    docs = load(docs_dir, index_path, errors, warnings)
    incoming = check(docs, errors, warnings)
    check_coverage(docs, incoming, warnings)
    index = render_index(docs, incoming, docs_dir)
    current = index_path.read_text(encoding="utf-8").replace("\r\n", "\n") if index_path.exists() else ""
    if index != current:
        if args.check:
            errors.append(f"{index_path} is out of date; run tools/docgraph.py")
        else:
            index_path.write_text(index, encoding="utf-8")
            print(f"Updated {index_path}")
    for message in errors:
        print(f"ERROR    {message}")
    for message in warnings:
        print(f"WARNING  {message}")
    relationships = sum(len(sources) for sources in incoming.values())
    counts = [(len(docs), "document"), (relationships, "relationship"),
              (len(errors), "error"), (len(warnings), "warning")]
    print(", ".join(f"{n} {noun}{'' if n == 1 else 's'}" for n, noun in counts))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
