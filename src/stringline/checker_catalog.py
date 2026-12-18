"""Check catalogs and code ownership."""
from collections.abc import Callable
import fnmatch
import os
import posixpath
import re
from pathlib import Path

import yaml

from .checker import (CONTROL_FILES, CheckContext, EXPORTED, HANDLE, OWNER, OWNER_FILES, Reporter, TEAM_SLUG, WORKFLOW,
                      symlink_entries, visible)
from .diagnostics import SafeLoader, as_mapping


OWNER_FILE_LIMIT = 3_000_000
CODEOWNER = re.compile(
    rf"@(?=[a-z0-9_-]{{1,39}}(?:/|$))(?:{HANDLE}/{TEAM_SLUG}|{HANDLE}(?:_[a-z0-9]{{3,8}})?)"
    r"|[^@\s]+@[^@\s]+\.[^@\s]+", re.ASCII | re.IGNORECASE)


def substitutions(node, where):
    """Yield the Backstage $text, $json and $yaml substitutions in node with their field paths."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"$text", "$json", "$yaml"}:
                yield f"{where}.{key}", value
            else:
                yield from substitutions(value, f"{where}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from substitutions(value, f"{where}[{i}]")


def reaches(pattern, here):
    """Whether an anchored CODEOWNERS pattern could apply to the directory here, such as /hubs/data/, or below it: each
    of its segments matches here's as far as both go. A ** segment may stand for any depth, and fnmatch reads [ and \\
    otherwise than Git, so those segments may match; within a segment, ** matches like *, around its literal parts."""
    # Normalize for scope only. The rule is still validated as written.
    if unnormalized(pattern):
        pattern = posixpath.normpath(f"/{pattern.lstrip('/')}")
    for part, name in zip(filter(None, pattern.split("/")), filter(None, here.split("/"))):
        if part == "**" or "[" in part or "\\" in part:
            return True
        if not fnmatch.fnmatchcase(name, part):
            return False
    return True


def reaches_file(pattern, path):
    """Whether an anchored glob matches a concrete file or any directory above it."""
    if "[" in pattern or "\\" in pattern:
        # Keep the conservative check for syntax this matcher does not model.
        return reaches(pattern, path)
    parts = posixpath.normpath(f"/{pattern.lstrip('/')}").strip("/").split("/")
    names = os.fsencode(path.strip("/")).split(b"/")
    if pattern.endswith("/"):
        names = names[:-1]
    offsets = {0}
    for index, part in enumerate(parts):
        if part == "**":
            # A terminal /** matches descendants, not the directory itself.
            first = min(offsets) + int(index > 0 and index == len(parts) - 1)
            offsets = range(first, len(names) + 1)
        else:
            segment = os.fsencode(part)
            offsets = {offset + 1 for offset in offsets
                       if offset < len(names) and fnmatch.fnmatchcase(names[offset], segment)}
        if not offsets:
            return False
    return True


def covers(pattern, path):
    """Whether a CODEOWNERS pattern Stringline reads, * or /-rooted, covers path: everything, path, or a directory above it."""
    return pattern == "*" or path == pattern or path.startswith(pattern if pattern.endswith("/") else f"{pattern}/")


def unnormalized(pattern):
    return any(part in ("", ".", "..") for part in pattern[1:].removesuffix("/").split("/"))


def check_catalog(ctx: CheckContext, prefix: str, repository: Path, layer_files: list[Path],
                  read_owners: Callable[[Path], str] | None) -> None:
    reporter = Reporter(ctx)
    root, read, org = ctx.root, ctx.read, ctx.org
    up = "../" * prefix.count("/")
    # Only the repository's first CODEOWNERS file governs review. A nested estate's fallback is for catalog comparison.
    owner_paths = (Path(f"{up}{name}") for name in OWNER_FILES)
    repository_owners = next((path for path in owner_paths if (root / path).is_file()), None)
    local_owners = Path("CODEOWNERS")
    owners_file = repository_owners or (local_owners if (root / local_owners).is_file() else None)
    anchor = prefix if repository_owners else ""
    controls = {Path(name): f"/{anchor}{name}" for name in CONTROL_FILES if (root / name).is_file()}
    if owners_file:
        controls[owners_file] = f"/{owners_file.as_posix().removeprefix(up)}"
    root_workflow = Path(f"{up}{WORKFLOW}")
    if prefix and (root / root_workflow).is_file():
        controls[root_workflow] = f"/{WORKFLOW}"
    declarations = {path: posixpath.normpath(f"/{prefix}{path.as_posix()}") for path in [*layer_files, *ctx.link_targets.values()]}
    coverage = declarations | controls
    control_sources = [root / path for path in controls]
    control_entries = symlink_entries(control_sources, repository) | {Path(os.path.realpath(path)) for path in control_sources}
    links = symlink_entries((root / path for path in declarations), repository)
    for path in sorted(links | control_entries):
        if path.is_relative_to(repository):
            coverage.setdefault(Path(os.path.relpath(path, root)), f"/{path.relative_to(repository).as_posix()}")
    control_paths = controls.keys() | {Path(os.path.relpath(path, root)) for path in control_entries}
    outside_controls = [name for path, name in coverage.items() if path.parts[0] == ".." and path in control_paths]
    outside_declarations = [name for path, name in coverage.items() if path.parts[0] == ".." and path not in control_paths]
    rules = []
    if owners_file:
        with reporter.reading(owners_file.as_posix()):
            if (root / owners_file).stat().st_size < OWNER_FILE_LIMIT:
                rules = [re.split(r"\s+#", line.strip(), maxsplit=1)[0].split()
                         for line in (read_owners or read)(owners_file).splitlines()
                         if line.strip() and not line.lstrip().startswith("#")]
                # Keep rules that could reach the estate or a covered path elsewhere in the repository.
                rules = [rule for rule in rules if not rule[0].startswith("/") or reaches(rule[0], f"/{anchor}")
                         or any(reaches(rule[0], name) for name in outside_controls)
                         or any(reaches_file(rule[0], name) for name in outside_declarations)]
    for pattern, *_ in rules:
        reporter.require(pattern == "*" or (re.fullmatch(r"/[a-zA-Z0-9._/-]+", pattern) and not unnormalized(pattern)),
                         "SL-OWN-001", owners_file.as_posix(), f"unsupported pattern {pattern}")

    def effective_owners(name):
        return next((owners for pattern, *owners in reversed(rules) if covers(pattern, name)), [])

    # An unconfigured scaffold has no declarations and init cannot choose a reviewer on the user's behalf.
    for path, name in coverage.items():
        owners = effective_owners(name) if repository_owners else []
        if owners and all(CODEOWNER.fullmatch(owner) for owner in owners):
            ctx.codeowners[path] = {owner.casefold() for owner in owners}
        elif org:
            reporter.report("SL-OWN-004", path, "no code owner on the effective CODEOWNERS rule")

    catalog = Path("org/catalog-info.yaml")
    # A new estate has no org catalog yet.
    ctx.catalogs = [*([catalog] if (root / catalog).is_file() else []), *visible(root, "services/*/catalog-info.yaml")]
    for path in ctx.catalogs:
        owners = set()
        with reporter.reading(path):
            for i, doc in enumerate(yaml.load_all(read(path), Loader=SafeLoader), 1):
                with reporter.reading(path, f"doc[{i}]"):
                    doc = as_mapping(doc, "the document")
                    kind = doc["kind"].lower()
                    metadata = as_mapping(doc["metadata"], "metadata")
                    ns, name = (metadata[key] for key in ("namespace", "name"))
                    if kind == "group" and not isinstance(name, str):
                        reporter.report("SL-REF-001", path, "group name must be a string; quote numeric team slugs",
                                        f"doc[{i}].metadata.name")
                        continue
                    reporter.define(path, f"{kind}:{ns}/{name}")
                    spec = as_mapping(doc["spec"], "spec")
                    if kind in EXPORTED:
                        reporter.exported(path, f"doc[{i}].spec", {key: spec.get(key) for key in ("owner", "lifecycle")})
                        reporter.optional_text(path, f"doc[{i}].spec.lifecycle", spec, "lifecycle")
                        ctx.facts[f"{kind}:{ns}/{name}"] = {"owner": spec.get("owner"), "status": spec.get("lifecycle")}
                    if kind in OWNER:
                        if kind == "group":
                            ctx.groups.append(f"group:{ns}/{name}")
                        else:
                            ctx.users.append((f"user:{ns}/{name}", spec.get("memberOf", [])))
                            for j, target in enumerate(spec.get("memberOf", [])):
                                reporter.link(path, f"doc[{i}].spec.memberOf[{j}]", target, "group")
                        reporter.require(ns == "default", "SL-OWN-003", path, f"{kind}s must use the default namespace")
                    else:
                        owner = spec.get("owner")
                        reporter.link(path, f"doc[{i}].spec.owner", owner, OWNER)
                        # CODEOWNERS names a team as @<org>/<group> and a person by login.
                        if isinstance(owner, str) and owner.startswith(("group:default/", "user:default/")):
                            handle = owner.split("/", 1)[1]
                            owners.add(ctx.owner_handle(owner.split(":", 1)[0], handle))
                    if kind in {"component", "api"}:
                        reporter.require(path.parent.name == f"{ns}.{name}", "SL-CAT-001", path, "directory must match namespace.name")
                        reporter.link(path, f"doc[{i}].spec.system", spec.get("system"), "system")
                    else:
                        reporter.require(path == catalog, "SL-CAT-002", path, f"{kind} belongs in the org catalog")
                    if "domain" in spec:
                        reporter.link(path, f"doc[{i}].spec.domain", spec["domain"], "domain")
                    for field, kinds in (("providesApis", "api"), ("consumesApis", "api"), ("dependsOn", ("component", "resource"))):
                        for j, target in enumerate(spec.get(field, [])):
                            reporter.link(path, f"doc[{i}].spec.{field}[{j}]", target, kinds)
                    if kind == "api" and spec.get("type") == "openapi":
                        # vacuum and oasdiff read services/*/openapi.yaml, so the catalog must point there.
                        reporter.require(spec.get("definition") == {"$text": "./openapi.yaml"}, "SL-CAT-003", path,
                                         "an OpenAPI API uses $text: ./openapi.yaml", f"doc[{i}].spec.definition")
                    # Substitutions name files relative to the catalog; a missing one would leave its validator nothing to check.
                    # An absolute path holds only on one machine; resolving catches .. and symlinks that leave the estate.
                    # realpath leaves a symlink loop unresolved, where resolve() raises; it is then no file.
                    for field, target in substitutions(doc, f"doc[{i}]"):
                        file = None if not isinstance(target, str) or Path(target).is_absolute() else path.parent / target
                        if file is None or not Path(os.path.realpath(root / file)).is_relative_to(root):
                            reporter.report("SL-CAT-004", path, f"{target!r} is not a relative path inside the estate", field)
                        else:
                            reporter.require((root / file).is_file(), "SL-CAT-005", path, f"no file at {target}", field)
            # A file that declares only groups and users has no catalog owner to compare.
            if owners:
                reporter.require(set(effective_owners(f"/{anchor}{path}")) == owners,
                                 "SL-OWN-002", path, f"CODEOWNERS expected {' '.join(sorted(owners))}")
