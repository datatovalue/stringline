"""Validate an estate's declarations and build their reverse index."""
from collections import defaultdict
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
from importlib.resources import files
import json
import math
import os
from pathlib import Path
import re
import subprocess

import yaml
from jsonschema import validators
from referencing import Registry

from . import __version__
from .diagnostics import (Diagnostic, DuplicateKey, EstateLoader, Invalid, SafeLoader, Unreadable, place, reason,
                          yaml_problem)
from .event_schema import (SHARED_DIR, pattern_keyword, pointer, resolved, rule, schema_errors, shared, validate,
                           written)


PIN = ".".join(__version__.split(".")[:2])

NS = r"[a-z][a-z0-9]{0,30}"
SEG = r"[a-z][a-z0-9_]*"
KINDS = "component|api|system|domain|group|resource|concept|event|dataset|metric|policy"
# A GitHub organization or user handle, lowercased; GitHub allows at most 39 characters.
HANDLE = r"[a-z0-9](?:-?[a-z0-9])*"
TEAM_SLUG = r"(?=[_-]*[a-z0-9])[a-z0-9_]+(?:-+[a-z0-9_]+)*"
# The CODEOWNERS files GitHub looks for, in its order, in a repository's root.
OWNER_FILES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
WORKFLOW = ".github/workflows/stringline.yml"
CONTROL_FILES = ("Makefile", "estate.mk", "stringline.yaml", WORKFLOW, "AGENTS.md", "requirements-stringline.txt")
# A user is a GitHub account; its name is the handle.
REF = re.compile(rf"({KINDS}):({NS})/({SEG}(?:\.{SEG})*)|(user):(default)/({HANDLE})|(group):(default)/({TEAM_SLUG})")
OWNER = ("group", "user")
VERBS = set("""created updated deleted placed paid cancelled refunded shipped viewed submitted
started completed failed expired logged_in logged_out synced added removed""".split())
LAYERS = ("org", "context", "contracts", "semantic", "policies", "services", "events", "sinks")
# The catalog kinds the export carries besides datasets; events are exported per major.
EXPORTED = ("component", "dataset", "group")
# A column without a personalData label has not been assessed.
UNASSESSED = "unassessed"

DATA = files("stringline") / "data"


def packaged_validator(name):
    text = (DATA / name).read_text()
    schema = json.loads(text) if name.endswith(".json") else yaml.safe_load(text)
    dialect = validators.validator_for(schema)
    validator = validators.extend(dialect, {"pattern": pattern_keyword})
    return validator(schema, format_checker=dialect.FORMAT_CHECKER, registry=Registry())


EVENT_META = packaged_validator("meta/x-event.meta.schema.yaml")
SINK_PROFILE = packaged_validator("meta/sink.meta.schema.yaml")
ODCS = packaged_validator("vendor/odcs-v3.2.0.json")
OSSIE = packaged_validator("vendor/ossie/core-spec/ossie-schema.json")


def reference(target):
    """The (kind, namespace, name) of a typed ID, or None."""
    match = REF.fullmatch(target) if isinstance(target, str) else None
    parts = match and tuple(part for part in match.groups() if part is not None)
    if parts and parts[0] in OWNER and len(parts[2]) > (39 if parts[0] == "user" else 63):
        return None
    return parts


def token(handle):
    """The identifier Cedar namespaces and Ossie vendor names use for a GitHub handle."""
    return re.sub(r"^(?=[0-9])", "_", handle.replace("-", "_"))


def git(*args, root, text=True):
    # The C locale keeps Git's messages in English for has_history().
    return subprocess.check_output(["git", "-C", root, *args], cwd=root, text=text, stderr=subprocess.PIPE,
                                   env=os.environ | {"LC_ALL": "C"})


def mappings(node):
    """Yield each mapping node in a composed YAML tree once; aliases can share or nest nodes."""
    stack, seen = [node], set()
    while stack:
        node = stack.pop()
        if isinstance(node, yaml.CollectionNode) and id(node) not in seen:
            seen.add(id(node))
            if isinstance(node, yaml.MappingNode):
                yield node
                stack.extend(child for pair in node.value for child in pair)
            else:
                stack.extend(node.value)


class ManifestLoader(SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        # Two spellings of one value, such as yes and true or 1 and 0x1, are one key; YAML keeps the last value.
        if len(mapping) < len(node.value):
            seen = set()
            for key, _ in node.value:
                value = self.construct_object(key, deep)
                if value in seen:
                    raise Unreadable(None, None, "one key spelled two ways", key.start_mark)
                seen.add(value)
        return mapping


def unwritable(value):
    """Why value has no strict JSON form, or None: JSON keys are strings and its numbers are finite."""
    if isinstance(value, dict):
        for key, item in value.items():
            reason = unwritable(item) if isinstance(key, str) else f"key {key!r} is not a string"
            if reason:
                return reason
    elif isinstance(value, list):
        return next(filter(None, map(unwritable, value)), None)
    elif isinstance(value, float) and not math.isfinite(value):
        return f"{value} is not a finite number"
    elif not (value is None or isinstance(value, (str, int, float))):
        return f"{value!r} is not JSON"
    return None


def manifest(text, any_release=False):
    """Parse stringline.yaml once; return it, or why this release cannot check the estate, as (manifest, diagnostic).

    any_release accepts a pin of another release, as sync does for the estate it derives a lock from.
    """
    def problem(code, message):
        return None, Diagnostic(code, message, "stringline.yaml")

    loader = None
    try:
        # The loader rejects characters YAML does not allow as it reads the text.
        loader = ManifestLoader(text)
        node = loader.get_single_node()
        # YAML would silently keep one of two values, e.g. of two pins, also through a merge key on any mapping.
        if any(key.tag == "tag:yaml.org,2002:merge" for mapping in mappings(node) for key, _ in mapping.value):
            return problem("SL-MAN-001", "merge keys (<<) are not supported")
        repeated = []
        for mapping in mappings(node):
            seen = set()
            for key, _ in mapping.value:
                if isinstance(key, yaml.ScalarNode):
                    if key.value in seen:
                        repeated.append(key)
                    seen.add(key.value)
        if repeated:
            raise Unreadable(None, None, "duplicate key", min(repeated, key=lambda key: key.start_mark.index).start_mark)
        data = None if node is None else loader.construct_document(node)
    except yaml.reader.ReaderError as error:
        return problem("SL-MAN-001", yaml_problem(error))
    except yaml.YAMLError as error:
        # PyYAML's own words may quote the text, a tag or a value: only the place and the loader's own rules print.
        return problem("SL-MAN-001", f"invalid YAML{place(error)}" + (f": {error.problem}" if isinstance(error, Unreadable) else ""))
    except (ValueError, OverflowError):
        # The scanner's own, such as an escape past U+10FFFF, before any mark: where it stopped reading.
        mark = loader.get_mark() if loader is not None else None
        return problem("SL-MAN-001", "invalid YAML" + (f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""))
    except RecursionError:
        return problem("SL-MAN-001", "invalid YAML: nested too deeply")
    finally:
        if loader is not None:
            loader.dispose()
    pin = data.get("stringline") if isinstance(data, dict) else None
    if pin is None:
        return problem("SL-MAN-002", f'missing stringline: "{PIN}"; pin the Stringline release this estate is checked with')
    if not isinstance(pin, str):
        return problem("SL-MAN-002", f'quote the stringline pin, e.g. stringline: "{PIN}"')
    if not re.fullmatch(r"[0-9]+\.[0-9]+", pin):
        return problem("SL-MAN-002", f'Expected stringline: "{PIN}" (major.minor).')
    if pin != PIN and not any_release:
        return None, Diagnostic("SL-MAN-002", f'stringline.yaml pins Stringline "{pin}", but this is Stringline {__version__}; '
                                "run the pinned release or run `stringline init --update` in its own PR",
                                "stringline.yaml", where="")
    if "org" in data and "estate" in data:
        return problem("SL-MAN-007", "set org in an estate or estate in a linked repository, not both")
    return data, None


@dataclass(frozen=True)
class Estate:
    """The resolved estate directory. Readers receive estate-relative names."""
    root: Path

    def read(self, path):
        return (self.root / path).read_text()


def read_manifest(read, any_release=False):
    """stringline.yaml in the estate, as manifest() returns it."""
    try:
        return manifest(read(Path("stringline.yaml")), any_release)
    except (OSError, UnicodeError) as error:
        return None, Diagnostic("SL-MAN-001", reason(error), "stringline.yaml")


def hidden(path):
    """Estate checks skip dotfiles and dot-directories."""
    return any(part.startswith(".") for part in Path(path).parts)


def visible(root, pattern):
    paths = (entry.relative_to(root) for entry in root.glob(pattern))
    return sorted(path for path in paths if not hidden(path))


def visible_layer_files(root, layer, repository):
    """Include files through directory links without following a cycle or leaving the repository."""
    if not Path(os.path.realpath(root / layer)).is_relative_to(repository):
        return []
    files = []
    for folder, dirs, names in os.walk(root / layer, followlinks=True):
        parent = Path(folder).relative_to(root)
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in dirs[:]:
            path = parent / name
            if (root / path).is_symlink():
                target = Path(os.path.realpath(root / path))
                if not target.is_relative_to(repository) or any(target == Path(os.path.realpath(root / p)) for p in path.parents):
                    dirs.remove(name)
        files.extend(parent / name for name in names if not name.startswith(".") and (root / parent / name).is_file())
    return sorted(files)


def symlink_entries(paths, repository):
    """Find repository link entries used by paths, including links in other links' targets."""
    entries = set()
    pending = list(paths)
    while pending:
        path = pending.pop()
        for component in (path, *path.parents):
            if not component.is_symlink():
                continue
            entry = Path(os.path.realpath(component.parent)) / component.name
            if entry in entries or not entry.is_relative_to(repository):
                continue
            entries.add(entry)
            with contextlib.suppress(OSError):
                pending.append(entry.parent / entry.readlink())
    return entries


@dataclass
class CheckContext:
    """Readers, caches and declarations shared by the layers of one estate check."""
    root: Path
    read: Callable[[Path], str]
    base: str | None
    reviewed: bool
    org: str
    link_targets: dict[Path, Path]
    found: list[Diagnostic] = field(default_factory=list)
    definitions: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    edges: list[tuple[str, str, str, bool]] = field(default_factory=list)
    catalogs: list[Path] = field(default_factory=list)
    codeowners: dict[Path, set[str]] = field(default_factory=dict)
    groups: list[str] = field(default_factory=list)
    users: list = field(default_factory=list)
    contract_rows: list = field(default_factory=list)
    facts: dict[str, dict] = field(default_factory=dict)
    sink_rows: list = field(default_factory=list)
    # Each event major holds its title and the resolved schema, or None if it cannot validate payloads.
    events: dict[str, dict[int, tuple]] = field(default_factory=lambda: defaultdict(dict))
    event_files: dict[tuple[str, int], Path] = field(default_factory=dict)
    event_facts: dict[str, dict[int, dict]] = field(default_factory=lambda: defaultdict(dict))
    drafts: set[tuple[str, int]] = field(default_factory=set)
    at_base_read: dict[str, str] = field(default_factory=dict)
    schema_documents: dict[Path, object] = field(default_factory=dict)
    broken: dict[Path, list] = field(default_factory=dict)
    # Where each contract's table lives and what the serving and metric checks read from it.
    tables: dict[str, dict] = field(default_factory=dict)
    # The Ossie source identifier of each dataset ID, as an agent reader keys it: dataset:<model>/<dataset>.
    ossie_sources: dict[str, set] = field(default_factory=lambda: defaultdict(set))
    # Each top-level Ossie metric: its file, location, node and the identifiers of its model's datasets.
    metric_nodes: list = field(default_factory=list)
    # Ossie forms an agent reader cannot read, though Ossie allows them: (path, field).
    reader_unreadable: list = field(default_factory=list)
    # The text of each file load() read, so a later check sees the bytes the others checked and an export keeps.
    texts: dict[Path, str] = field(default_factory=dict)

    def load(self, path, loader=EstateLoader):
        self.texts[Path(path)] = text = self.read(path)
        return yaml.load(text, Loader=loader)

    def at_base(self, path):
        """A file at the merge base, read from Git once; a file Git cannot read there reads as missing."""
        if str(path) not in self.at_base_read:
            try:
                self.at_base_read[str(path)] = git("show", f"{self.base}:./{path}", root=self.root)
            except subprocess.CalledProcessError:
                raise FileNotFoundError(2, "no file at the merge base", str(path)) from None
        return self.at_base_read[str(path)]

    def schema_document(self, path):
        if path not in self.schema_documents:
            self.schema_documents[path] = written(path, self.read)
        return self.schema_documents[path]

    def owner_handle(self, kind, name):
        return f"@{self.org}/{name}" if kind == "group" else f"@{name}"


@dataclass(frozen=True)
class Reporter:
    """Report against one check, with a default severity policy for the current sink."""
    ctx: CheckContext
    off: bool = False

    def report(self, code, file, message, path=None, severity="error", off=None):
        if self.ctx.reviewed and code in {"SL-EVO-002", "SL-EVO-007", "SL-EVO-008",
                                        "SL-EVO-009", "SL-EVO-010", "SL-EVO-011", "SL-EVO-014"}:
            severity, message = "note", f"{message}; accepted by schema-change-reviewed"
        elif severity == "error" and code != "SL-SYNC-002" and (self.off if off is None else off):
            severity, message = "warning", f"{message} (a warning while the sink is off, enabled: false)"
        self.ctx.found.append(Diagnostic(code, message, str(file), path, severity))

    def require(self, condition, code, file, message, path=None):
        if not condition:
            self.report(code, file, message, path)

    def schema_violations(self, validator, doc, file, code, sharper=None):
        """Report all failing instance pointers. Return the errors for callers that need to guard traversal."""
        try:
            errors = sorted(validator.iter_errors(doc), key=lambda error: pointer(error.absolute_path))
        except RecursionError:
            self.report(code, file, "cannot validate a recursive or deeply nested document", "")
            return None
        for error in errors:
            if not sharper or not sharper(error):
                self.report(code, file, rule(error), pointer(error.absolute_path), off=False)
        return errors

    def named(self, file, at, value, *, off=None):
        """Whether value is a non-empty string, else report it at at: YAML reads unquoted true, false and 010 as other types."""
        if isinstance(value, (bool, int, float)):
            self.report("SL-READ-005", file, f"must be a string; quote it (YAML reads {value!r})", at, off=off)
        elif not (isinstance(value, str) and value):
            self.report("SL-READ-005", file, "must be a non-empty string", at, off=off)
        return isinstance(value, str) and bool(value)

    def exported(self, file, at, values):
        """Report each of values, named as declared at at, that has no strict JSON form for the export."""
        for key, value in values.items():
            reason = unwritable(value)
            self.require(reason is None, "SL-READ-005", file, f"{key} has no strict JSON form: {reason}", at)

    def optional_text(self, file, at, values, key):
        """A text field the export carries is a string or absent, never null; linked repositories compare it as written."""
        # A value with no JSON form is reported once, by exported().
        value = values.get(key)
        self.require(key not in values or isinstance(value, str) or unwritable(value), "SL-READ-005", file,
                     "must be a string", at)

    @contextlib.contextmanager
    def reading(self, path, where="", *, schema_file=False):
        """Report what stops the checks of one file, or one part of it, against it; then go on with the next."""
        at = where or None
        try:
            yield
        except Invalid as error:
            # An error in a shared schema is its own, also where a sink that is off reads it: it is reported once.
            self.report(error.code, error.file or path, str(error), error.path if error.path is not None else
                        (None if error.file else at),
                        off=False if error.file and shared(Path(error.file)) else None)
        except yaml.YAMLError as error:
            self.report("SL-READ-001", path, yaml_problem(error), at, off=False if schema_file or isinstance(error, DuplicateKey) else None)
        except json.JSONDecodeError as error:
            self.report("SL-READ-002", path, f"invalid JSON: {error}", at)
        except KeyError as error:
            self.report("SL-READ-003", path, f"missing key {error}", at)
        # A UnicodeDecodeError is a ValueError: catch it before the structural ones.
        except (OSError, UnicodeDecodeError) as error:
            self.report("SL-READ-004", path, reason(error), at,
                        off=False if schema_file and not isinstance(error, FileNotFoundError) else None)
        except (TypeError, AttributeError, IndexError, ValueError, RecursionError) as error:
            if os.getenv("STRINGLINE_DEBUG") == "1":
                raise
            self.report("SL-READ-005", path, f"unexpected structure: {error}", at)

    def define(self, path, id_):
        parts = reference(id_)
        self.require(parts and len(parts[2]) <= 63, "SL-REF-001", path, f"invalid derived ID {id_}")
        self.ctx.definitions[id_].append(str(path))

    def link(self, path, field, target, kinds):
        """Record a reference to one of kinds (a kind or a tuple of them)."""
        kinds = (kinds,) if isinstance(kinds, str) else kinds
        parts = reference(target)
        if not parts or len(parts[2]) > 63:
            # The value is not printed: a field may hold any text.
            self.report("SL-REF-002", path, f"invalid reference; expected a <kind>:<namespace>/<name> ID of kind "
                        f"{' or '.join(kinds)}", field)
        elif parts[0] not in kinds:
            self.report("SL-REF-003", path, f"expected {' or '.join(kinds)}, got {parts[0]} ({target})", field)
        else:
            self.ctx.edges.append((target, str(path), field, self.off))
            if kinds == OWNER and path not in self.ctx.catalogs:
                reviewer = self.ctx.owner_handle(parts[0], parts[2])
                for file in (path, self.ctx.link_targets.get(path)):
                    if (reviewers := self.ctx.codeowners.get(file)) and reviewer.casefold() not in reviewers:
                        self.report("SL-OWN-005", file, f"declared owner {reviewer} is not among the code owners", field,
                                    severity="warning")

    def payload(self, schema, data, path, code):
        """Report each way data at path fails schema. A schema that cannot validate payloads is None here; it is
        reported once, where it is read."""
        if schema is None:
            return
        for at, message in validate(schema, data):
            self.report(code, path, message, at)

    def written_errors(self, path, schema):
        errors = list(schema_errors(schema, declared=True))
        for at, message in errors:
            self.report("SL-EVT-002", path, message, at or None, off=False)
        return errors

    def unusable(self, path, schema, raw, reached):
        """Check the resolved schema and avoid repeating errors already reported in a shared definition."""
        errors = list(schema_errors(schema, declared=True)) if schema != raw else []
        shared_errors = {(at[len(where):], message) for file, where, _ in reached
                         for at, message in self.ctx.broken.get(file, ()) if at.startswith(where + "/")}
        for at, message in errors:
            if not any(message == known and at.endswith(suffix) for suffix, known in shared_errors):
                self.report("SL-EVT-002", path, f"{message} (at {at or '/'} once its $refs are inlined)", off=False)
        return bool(errors)

    def inside_estate(self, path):
        root = self.ctx.root
        if Path(os.path.realpath(root / path)).is_relative_to(root):
            return True
        self.report("SL-READ-004", path, "resolves outside the estate")
        return False

    def merge_base_schema(self, path, read=None, **how):
        """The schema at path as the merge base resolves it; None, with a note, if it is written outside the JSON
        Schema subset there, so that it can be converted in one change."""
        if read is None:
            read = self.ctx.at_base
        try:
            return resolved(path, read, self.ctx.root, " (merge-base)", on_disk=False, **how)
        except Invalid as error:
            if error.code != "SL-EVT-012":
                raise
            self.report(error.code, error.file, f"{error}; compatibility is not checked", error.path, "note")
            return None


def check(estate, base, read=None, reviewed=False, any_release=False, parsed=None, prefix=None,
          read_owners=None):
    """Check the estate at its root; base None means no Git history to diff.

    parsed is read_manifest()'s result when the caller has read stringline.yaml already; else check reads it.
    prefix is the estate's directory in its repository, as data/; None asks Git.
    read_owners reads the repository's owner file, which may stand above the estate; None means read.

    Returns the diagnostics, the reverse index, the arguments for cedar_entities and the export.
    """
    root = estate.root
    if read is None:
        read = estate.read
    settings, problem = parsed or read_manifest(read, any_release)
    if problem:
        return [problem], {}, None, None
    if "estate" in settings:
        return [Diagnostic("SL-LINK-001", "this repository links to an estate (estate:) and declares nothing",
                           "stringline.yaml")], {}, None, None
    if prefix is None:
        try:
            # The estate's directory in its repository, as data/; "" at its root or outside Git.
            prefix = git("rev-parse", "--show-prefix", root=root).strip()
        except (OSError, subprocess.CalledProcessError):
            prefix = ""
    up = "../" * prefix.count("/")
    repository = Path(os.path.realpath(root / up))
    org = settings.get("org")
    # init writes org: "", which must be set before the first file in any layer.
    layer_files = [path for layer in LAYERS for path in visible_layer_files(root, layer, repository)]
    # Sinks already reject every link, so their targets cannot serve as estate declarations.
    link_targets = {path: relative for path in layer_files
                    if path.parts[0] != "sinks" and (target := Path(os.path.realpath(root / path))).is_relative_to(repository)
                    and (relative := Path(os.path.relpath(target, root))) != path}
    if (org == "" and layer_files) or (org != "" and not (isinstance(org, str) and len(org) <= 39 and re.fullmatch(HANDLE, org))):
        return [Diagnostic("SL-MAN-003", f"org must be the GitHub organization handle, lowercase, matching {HANDLE} "
                           f"and at most 39 characters, e.g. org: acme (got {org!r})", "stringline.yaml")], {}, None, None
    identifier = token(org)
    cedar = identifier.capitalize()
    history = {p for p in git("ls-tree", "-r", "--name-only", base, "--", "events", root=root).splitlines()
               if not hidden(p) and Path(p).parent != SHARED_DIR} if base else set()
    # Set symbolic links apart: Git holds the link, not what it led to, so it is never read.
    sink_history, base_links = set(), set()
    contract_history = set()
    if base:
        contract_history.update(git("ls-tree", "-r", "--name-only", base, "--", "contracts", root=root).splitlines())
        for line in git("ls-tree", "-r", base, "--", "sinks", root=root).splitlines():
            entry, _, p = line.partition("\t")
            if not hidden(p):
                (base_links if entry.startswith("120000 ") else sink_history).add(p)
    ctx = CheckContext(root, read, base, reviewed, org, link_targets)
    reporter = Reporter(ctx)
    verbs = settings.get("verbs", [])
    if not (isinstance(verbs, list) and all(isinstance(verb, str) and re.fullmatch(SEG, verb) for verb in verbs)):
        reporter.report("SL-MAN-004", "stringline.yaml", f"verbs must be a list of snake_case past-tense verbs, e.g. verbs: [clicked] (got {verbs!r})")
        verbs = []
    verbs = VERBS | set(verbs)
    # any keeps the keys a producer really sends, such as $exception_list or google-ads; names stay strings.
    property_names = settings.get("property_names", "snake")
    if property_names not in ("snake", "any"):
        reporter.report("SL-MAN-010", "stringline.yaml", "property_names must be snake or any")
        property_names = "snake"
    reporter.require(settings.get("external") == {}, "SL-MAN-005", "stringline.yaml", "keep external: {}; an estate cannot reference another estate")

    # The layers import the shared core above. Their call order is the diagnostic order.
    from .checker_catalog import check_catalog
    from .checker_contracts import check_contracts
    from .checker_events import check_events
    from .checker_index import build_index
    from .checker_policies import check_policies
    from .checker_semantic import check_ontology, check_semantic
    from .checker_serving import check_serving
    from .checker_sinks import check_sinks

    check_catalog(ctx, prefix, repository, layer_files, read_owners)
    documents, concepts, concept_pages = check_ontology(ctx)
    column_sources = check_contracts(ctx, contract_history)
    check_semantic(ctx, documents, identifier)
    check_serving(ctx, settings)
    check_policies(ctx, cedar)
    majors = check_events(ctx, history, verbs, property_names, concepts)
    check_sinks(ctx, sink_history, base_links, column_sources, majors)
    return build_index(ctx, settings, cedar, majors, concept_pages)


def dumps(value):
    """The one JSON form of an export: sorted keys at every depth, two-space indent, a final newline."""
    return json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n"


def cedar_entities(namespace, groups, users, contracts):
    def entity(kind, id_, attrs=None, parents=()):
        return {"uid": {"type": f"{namespace}::{kind}", "id": id_}, "attrs": attrs or {}, "parents": list(parents)}

    yield from (entity("Group", group) for group in groups)
    yield from (entity("User", user, parents=[entity("Group", group)["uid"] for group in member_of])
                for user, member_of in users)
    for id_, columns in contracts:
        dataset = entity("Dataset", id_)
        yield dataset
        for name, personal in columns:
            yield entity("Column", f"{id_}.{name}", {"personalData": personal}, [dataset["uid"]])
