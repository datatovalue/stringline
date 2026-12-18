"""Validate an estate's declarations and build their reverse index."""
from collections import defaultdict
import contextlib
from copy import deepcopy
from dataclasses import dataclass
import fnmatch
from functools import cache
from importlib.resources import files
import json
import math
import os
from pathlib import Path
import posixpath
import re
import subprocess

import yaml
from jsonschema import validators
from referencing import Registry

from . import __version__
from .diagnostics import (Diagnostic, DuplicateKey, EstateLoader, Invalid, SafeLoader, SchemaLoader, Unreadable, as_mapping, place, reason,
                          yaml_problem)
from .event_schema import (FORMATS, LABELS, SHARED_DIR, annotation, asserted, compatibility, envelope, escaped, lowered,
                           pattern_keyword, pointer, resolved, rule, same, schema_errors, schemas_at, segments,
                           shared, stray, validate, written)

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
OWNER_FILE_LIMIT = 3_000_000
CODEOWNER = re.compile(
    rf"@(?=[a-z0-9_-]{{1,39}}(?:/|$))(?:{HANDLE}/{TEAM_SLUG}|{HANDLE}(?:_[a-z0-9]{{3,8}})?)"
    r"|[^@\s]+@[^@\s]+\.[^@\s]+", re.ASCII | re.IGNORECASE)
# A user is a GitHub account; its name is the handle.
REF = re.compile(rf"({KINDS}):({NS})/({SEG}(?:\.{SEG})*)|(user):(default)/({HANDLE})|(group):(default)/({TEAM_SLUG})")
OWNER = ("group", "user")
# The entity may have several segments; the action is the last one before the major.
EVENT_FILE = re.compile(rf"({SEG}(?:\.{SEG})+)\.v([1-9][0-9]*)\.schema\.yaml")
VERBS = set("""created updated deleted placed paid cancelled refunded shipped viewed submitted
started completed failed expired logged_in logged_out synced added removed""".split())
LAYERS = ("org", "context", "contracts", "semantic", "policies", "services", "events", "sinks")
# The catalog kinds the export carries besides datasets; events are exported per major.
EXPORTED = ("component", "dataset", "group")
# A column without a personalData label has not been assessed.
UNASSESSED = "unassessed"
BUILTINS = {"Any", "Boolean", "Date", "DateTime", "Decimal", "Float", "Integer", "String"}


# What a field's source lacks in input.json, which is not null.
ABSENT = object()

# What a diagnostic may quote of a field pair or a payload schema: a name in plain characters or a JSON Pointer of such
# names. A field or a key may hold any text, a URL or a sentence, which is never printed.
PLAIN = "[A-Za-z0-9_$][A-Za-z0-9_.$-]{0,63}"
QUOTED = re.compile(f"{PLAIN}|(?:/{PLAIN}){{1,8}}")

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


def snake_case(name):
    """Convert a PascalCase concept name to snake_case."""
    words = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", words).lower()


def pascal_case(name):
    """Convert the dot-separated snake_case segments of a concept ID to PascalCase."""
    return "".join(word.capitalize() for word in re.split(r"[._]", name))


def identifying_roles(concept, names):
    """The ordered role concept names of each identifier, or None if any is missing or unreadable."""
    roles = {}
    relationships = concept.get("relationships", [])
    if not isinstance(relationships, list):
        return None
    for relationship in relationships:
        name = relationship.get("name") if isinstance(relationship, dict) else None
        if not isinstance(name, str) or name not in names:
            continue
        players = relationship.get("roles")
        if name in roles or not isinstance(players, list) or not players:
            return None
        if not all(isinstance(role, dict) and isinstance(role.get("concept"), str) for role in players):
            return None
        roles[name] = [role["concept"] for role in players]
    return roles if names == roles.keys() else None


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


def mapping_key(mapping):
    """What tells a sink mapping from the others of its profile, also at the merge base: the event major it maps, or the
    dataset it reads and its name; None if YAML read them as anything else."""
    key = ("event", mapping.get("event"), mapping.get("major")) if "event" in mapping else \
        ("dataset", mapping.get("dataset"), mapping.get("name"))
    return key if isinstance(key[1], str) and isinstance(key[2], (str, int)) else None


def plain(text):
    """Whether a diagnostic may print text."""
    return isinstance(text, str) and bool(QUOTED.fullmatch(text))


def quoted(text, otherwise):
    """text in quotes where a diagnostic may print it, else the fixed words otherwise; the diagnostic's path names the
    mapping and the pair."""
    return repr(text) if plain(text) else otherwise


def field_pair(field):
    return [field, field] if isinstance(field, str) else field


def pairs_of(fields):
    """The [first, target] pairs a mapping lists, in no order; what is no pair of names is left out."""
    return {tuple(pair) for pair in map(field_pair, fields) if isinstance(pair, list) and len(pair) == 2
            and all(isinstance(part, str) for part in pair)} if isinstance(fields, list) else set()


def column_schema(column):
    """Translate a validated ODCS column or raise ValueError for an unsupported constraint."""
    logical = column.get("logicalType")
    options = column.get("logicalTypeOptions", {})
    numeric = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")
    keywords = {
        "string": ("minLength", "maxLength", "pattern", "format"),
        "integer": numeric,
        "number": numeric,
        "object": ("minProperties", "maxProperties", "required"),
        "array": ("minItems", "maxItems", "uniqueItems"),
        "boolean": (),
        "map": (),
        "vector": ("dimensions", "elementType", "distanceMetric", "embeddingModel", "embeddingModelVersion", "normalized"),
        "date": ("format",),
    }
    if logical not in keywords or options.keys() - set(keywords[logical]):
        raise ValueError("the column's logical type or type options have no supported JSON representation")
    kind = {"date": "string", "map": "object", "vector": "array"}.get(logical, logical)
    nullable = column.get("required") is not True
    schema = {"type": [kind, "null"] if nullable else kind}
    if logical in ("string", "integer", "number", "object", "array"):
        schema.update(options)
    if logical == "string" and "format" in options and options["format"] not in FORMATS.checkers:
        raise ValueError("the column's string format has no supported JSON representation")
    if logical == "date":
        if options.get("format") != "yyyy-MM-dd":
            raise ValueError("the column's date format has no supported JSON representation")
        schema["format"] = "date"
    if "enum" in column:
        schema["enum"] = [entry["value"] for entry in column["enum"]]
        if nullable and None not in schema["enum"]:
            schema["enum"].append(None)
    if logical == "object" and "properties" in column:
        schema["properties"] = {field.get("physicalName", field["name"]): column_schema(field)
                                for field in column["properties"]}
        if "required" in options:
            names = {field["name"]: field.get("physicalName", field["name"]) for field in column["properties"]}
            schema["required"] = [names.get(name, name) for name in options["required"]]
    if logical == "array" and "items" in column:
        schema["items"] = column_schema(column["items"])
    if logical == "map":
        key, value = column["map"]["key"], column["map"]["value"]
        if key.get("logicalType") != "string":
            raise ValueError("a JSON object can represent only string map keys")
        schema["propertyNames"] = column_schema(key | {"required": True})
        schema["additionalProperties"] = column_schema(value)
    if logical == "vector":
        if options.get("normalized"):
            raise ValueError("JSON Schema cannot check vector normalization")
        element = options.get("elementType", "float32")
        limits = {"int8": (-128, 127), "uint8": (0, 255), "binary": (0, 1)}
        if element in limits:
            minimum, maximum = limits[element]
            schema["items"] = {"type": "integer", "minimum": minimum, "maximum": maximum}
        else:
            maximum = {"float16": 65504, "bfloat16": 3.3895313892515355e38,
                       "float32": 3.4028234663852886e38, "float64": 1.7976931348623157e308}[element]
            schema["items"] = {"type": "number", "minimum": -maximum, "maximum": maximum}
        if "dimensions" in options:
            schema["minItems"] = schema["maxItems"] = options["dimensions"]
    return schema


def event_property_schemas(schema, source):
    *parents, leaf = segments(source)
    return [node["properties"][leaf] for node in schemas_at(schema, parents)
            if isinstance(node, dict) and leaf in node.get("properties", {})]


def copied_payload(copies, source_schemas):
    """A closed object of the copied targets. Fixture checks enforce presence when the source holds a value."""
    properties, complete = {}, True
    for j, (source, target) in enumerate(copies):
        nodes = source_schemas(source, j)
        if nodes:
            properties[target] = nodes[0] if len(nodes) == 1 else {"allOf": nodes}
        else:
            complete = False  # The unreadable source or the missing field is reported separately.
    return {"type": "object", "properties": properties, "additionalProperties": False} if complete else None


def copied(document, names):
    """The value input.json holds at a field's source, a path of property names, or ABSENT."""
    for name in names:
        if not (isinstance(document, dict) and name in document):
            return ABSENT
        document = document[name]
    return document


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


# Cedar tokens: whitespace and // comments (unnamed, skipped), strings with escapes, identifiers, then :: or any character.
CEDAR_TOKEN = re.compile(r'\s+|//[^\n]*|(?P<string>"(?:[^"\\]|\\.)*")|(?P<word>[_a-zA-Z][_a-zA-Z0-9]*)|(?P<op>::|.)', re.S)


# Cedar's string escapes: one character, \x and two hex digits up to 7f, or \u{} and one to six hex digits.
# As in Rust, \u{...} may separate its hex digits with underscores after the first: \u{6_f} is o; up to 6 digits count.
CEDAR_ESCAPE = re.compile(r"\\(?:x([0-7][0-9a-fA-F])|u\{([0-9a-fA-F][0-9a-fA-F_]*)\}|(.))", re.S)
CEDAR_CHARACTERS = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def cedar_string(literal):
    """The value of a Cedar string literal, quotes included, with its escapes decoded as Cedar does."""
    def decode(match):
        digits = match[1] or (match[2] or "").replace("_", "")
        code = None if match[3] or len(digits) > 6 else int(digits, 16)
        if match[3] in CEDAR_CHARACTERS:
            return CEDAR_CHARACTERS[match[3]]
        if code is None or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            raise Invalid(f"invalid escape {match[0]} in {literal}", code="SL-POL-002")
        return chr(code)

    return CEDAR_ESCAPE.sub(decode, literal[1:-1])


def cedar_policies(text):
    """Split Cedar policy text into (annotations, entity literals as (type, id)) per policy.

    Tokens keep a ; or a literal in a comment or a string from ending a policy or counting as a reference.
    """
    policies, tokens = [], []
    for match in CEDAR_TOKEN.finditer(text):
        kind, value = match.lastgroup, match[0]
        if kind is None:
            continue
        if value == '"':
            raise Invalid(f"unterminated string at line {text.count(chr(10), 0, match.start()) + 1}", code="SL-POL-002")
        if (kind, value) == ("op", ";"):
            policies.append(tokens)
            tokens = []
        else:
            tokens.append((kind, value))
    if tokens:
        raise Invalid("text after the last policy; end each policy with ;", code="SL-POL-002")
    return [cedar_policy(tokens) for tokens in policies]


def cedar_policy(tokens):
    annotations, i = {}, 0
    while tokens[i:i + 1] == [("op", "@")] and tokens[i + 1:i + 2] and tokens[i + 1][0] == "word":
        key, i = tokens[i + 1][1], i + 2
        if tokens[i:i + 1] == [("op", "(")] and tokens[i + 1:i + 2] and tokens[i + 1][0] == "string" \
                and tokens[i + 2:i + 3] == [("op", ")")]:
            annotations[key], i = cedar_string(tokens[i + 1][1]), i + 3
        else:
            annotations[key] = None
    literals = []
    for j in range(i + 2, len(tokens)):
        # An entity literal is a type path, Name(::Name)*, then :: and a string.
        if tokens[j][0] == "string" and tokens[j - 1] == ("op", "::") and tokens[j - 2][0] == "word":
            start = j - 2
            while start >= 2 and tokens[start - 1] == ("op", "::") and tokens[start - 2][0] == "word":
                start -= 2
            literals.append(("::".join(value for _, value in tokens[start:j - 1:2]), cedar_string(tokens[j][1])))
    return annotations, literals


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
    definitions, found, edges = defaultdict(list), [], []
    # events maps an event ID to its readable majors, each as (title, the resolved schema or None if it cannot validate
    # payloads).
    events, event_files, contract_rows, groups, users = defaultdict(dict), {}, [], [], []
    # What the export keeps of each ID and of each event major, the dataset each address names, and the mappings of
    # enabled sinks.
    facts, event_facts, addresses, sink_rows = {}, defaultdict(dict), {}, []

    def load(path, loader=EstateLoader):
        return yaml.load(read(path), Loader=loader)

    # True while the checks of a sink with enabled: false run: what would fail it is a warning while it is off. Sync's
    # refusal to read outside the estate stays an error, as sync writes no lock while one is found.
    sink_off = False

    def report(code, file, message, path=None, severity="error", off=None):
        if reviewed and code in {"SL-EVO-002", "SL-EVO-007", "SL-EVO-008", "SL-EVO-009", "SL-EVO-010", "SL-EVO-011"}:
            severity, message = "note", f"{message}; accepted by schema-change-reviewed"
        elif severity == "error" and code != "SL-SYNC-002" and (sink_off if off is None else off):
            severity, message = "warning", f"{message} (a warning while the sink is off, enabled: false)"
        found.append(Diagnostic(code, message, str(file), path, severity))

    def require(condition, code, file, message, path=None):
        if not condition:
            report(code, file, message, path)

    def schema_violations(validator, doc, file, code, sharper=None):
        """Report all failing instance pointers. Return the errors for callers that need to guard traversal."""
        try:
            errors = sorted(validator.iter_errors(doc), key=lambda error: pointer(error.absolute_path))
        except RecursionError:
            report(code, file, "cannot validate a recursive or deeply nested document", "")
            return None
        for error in errors:
            if not sharper or not sharper(error):
                report(code, file, rule(error), pointer(error.absolute_path), off=False)
        return errors

    def named(file, at, value, *, off=None):
        """Whether value is a non-empty string, else report it at at: YAML reads unquoted true, false and 010 as other types."""
        if isinstance(value, (bool, int, float)):
            report("SL-READ-005", file, f"must be a string; quote it (YAML reads {value!r})", at, off=off)
        elif not (isinstance(value, str) and value):
            report("SL-READ-005", file, "must be a non-empty string", at, off=off)
        return isinstance(value, str) and bool(value)

    def exported(file, at, values):
        """Report each of values, named as declared at at, that has no strict JSON form for the export."""
        for key, value in values.items():
            reason = unwritable(value)
            require(reason is None, "SL-READ-005", file, f"{key} has no strict JSON form: {reason}", at)

    def optional_text(file, at, values, key):
        """A text field the export carries is a string or absent, never null; linked repositories compare it as written."""
        # A value with no JSON form is reported once, by exported().
        value = values.get(key)
        require(key not in values or isinstance(value, str) or unwritable(value), "SL-READ-005", file,
                "must be a string", at)

    @contextlib.contextmanager
    def reading(path, where="", *, schema_file=False):
        """Report what stops the checks of one file, or one part of it, against it; then go on with the next."""
        at = where or None
        try:
            yield
        except Invalid as error:
            # An error in a shared schema is its own, also where a sink that is off reads it: it is reported once.
            report(error.code, error.file or path, str(error), error.path if error.path is not None else
                   (None if error.file else at),
                   off=False if error.file and shared(Path(error.file)) else None)
        except yaml.YAMLError as error:
            report("SL-READ-001", path, yaml_problem(error), at, off=False if schema_file or isinstance(error, DuplicateKey) else None)
        except json.JSONDecodeError as error:
            report("SL-READ-002", path, f"invalid JSON: {error}", at)
        except KeyError as error:
            report("SL-READ-003", path, f"missing key {error}", at)
        # A UnicodeDecodeError is a ValueError: catch it before the structural ones.
        except (OSError, UnicodeDecodeError) as error:
            report("SL-READ-004", path, reason(error), at,
                   off=False if schema_file and not isinstance(error, FileNotFoundError) else None)
        except (TypeError, AttributeError, IndexError, ValueError, RecursionError) as error:
            if os.getenv("STRINGLINE_DEBUG") == "1":
                raise
            report("SL-READ-005", path, f"unexpected structure: {error}", at)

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
    # The event majors that were draft at the merge base, as (ID, major).
    drafts = set()

    at_base_read = {}

    def at_base(path):
        """A file at the merge base, read from Git once; a file Git cannot read there reads as missing."""
        if str(path) not in at_base_read:
            try:
                at_base_read[str(path)] = git("show", f"{base}:./{path}", root=root)
            except subprocess.CalledProcessError:
                raise FileNotFoundError(2, "no file at the merge base", str(path)) from None
        return at_base_read[str(path)]

    def base_status(path):
        """x-event.status of the event file at the merge base as written, or None if it has none or cannot be parsed.
        Raises OSError if Git cannot read the file there."""
        try:
            meta = yaml.load(at_base(path), Loader=SchemaLoader).get("x-event")
            return meta.get("status") if isinstance(meta, dict) else None
        except (ValueError, OverflowError, yaml.YAMLError, AttributeError, RecursionError):
            return None

    def merge_base_schema(path, read=at_base, **how):
        """The schema at path as the merge base resolves it; None, with a note, if it is written outside the JSON
        Schema subset there, so that it can be converted in one change."""
        try:
            return resolved(path, read, root, " (merge-base)", on_disk=False, **how)
        except Invalid as error:
            if error.code != "SL-EVT-012":
                raise
            report(error.code, error.file, f"{error}; compatibility is not checked", error.path, "note")
            return None

    def define(path, id_):
        parts = reference(id_)
        require(parts and len(parts[2]) <= 63, "SL-REF-001", path, f"invalid derived ID {id_}")
        definitions[id_].append(str(path))

    def link(path, field, target, kinds):
        """Record a reference to one of kinds (a kind or a tuple of them)."""
        kinds = (kinds,) if isinstance(kinds, str) else kinds
        parts = reference(target)
        if not parts or len(parts[2]) > 63:
            # The value is not printed: a field may hold any text.
            report("SL-REF-002", path, f"invalid reference; expected a <kind>:<namespace>/<name> ID of kind "
                   f"{' or '.join(kinds)}", field)
        elif parts[0] not in kinds:
            report("SL-REF-003", path, f"expected {' or '.join(kinds)}, got {parts[0]} ({target})", field)
        else:
            edges.append((target, str(path), field, sink_off))
            if kinds == OWNER and path not in catalogs:
                reviewer = owner_handle(parts[0], parts[2])
                for file in (path, link_targets.get(path)):
                    if (reviewers := codeowners.get(file)) and reviewer.casefold() not in reviewers:
                        report("SL-OWN-005", file, f"declared owner {reviewer} is not among the code owners", field,
                               severity="warning")

    def payload(schema, data, path, code):
        """Report each way data at path fails schema. A schema that cannot validate payloads is None here; it is
        reported once, where it is read."""
        if schema is None:
            return
        for at, message in validate(schema, data):
            report(code, path, message, at)

    schema_documents = {}

    def schema_document(path):
        if path not in schema_documents:
            schema_documents[path] = written(path, read)
        return schema_documents[path]

    # Shared schemas that report their own errors, so a schema that inlines one need not.
    broken = {}

    def written_errors(path, schema):
        errors = list(schema_errors(schema, declared=True))
        for at, message in errors:
            report("SL-EVT-002", path, message, at or None, off=False)
        return errors

    def unusable(path, schema, raw, reached):
        """Check the resolved schema and avoid repeating errors already reported in a shared definition."""
        errors = list(schema_errors(schema, declared=True)) if schema != raw else []
        shared_errors = {(at[len(where):], message) for file, where, _ in reached
                         for at, message in broken.get(file, ()) if at.startswith(where + "/")}
        for at, message in errors:
            if not any(message == known and at.endswith(suffix) for suffix, known in shared_errors):
                report("SL-EVT-002", path, f"{message} (at {at or '/'} once its $refs are inlined)", off=False)
        return bool(errors)

    payload_schemas = {}
    # Fill this before reading fixtures. A shared file's severity follows all the mappings that name it.
    payload_live = {}
    payload_pattern = re.compile(SINK_PROFILE.schema["properties"]["mappings"]["items"]["properties"]["payload_schema"]["pattern"])

    def payload_schema(name):
        """Check a named payload schema once, even when its fixture pairs cannot be read."""
        nonlocal sink_off
        if name not in payload_schemas:
            payload_schemas[name] = None
            off, sink_off = sink_off, not payload_live[name]
            try:
                path, raw = Path(name), ABSENT
                with reading(name, schema_file=(root / path).is_file()):
                    if inside_estate(root, path):
                        raw = schema_document(path)
                if raw is not ABSENT and not written_errors(path, raw):
                    with reading(name):
                        reached = []
                        schema = resolved(path, read, root, documents=schema_documents, visit=lambda *node: reached.append(node))
                        if not unusable(path, schema, raw, reached):
                            payload_schemas[name] = schema
            finally:
                sink_off = off
        return payload_schemas[name]

    verbs = settings.get("verbs", [])
    if not (isinstance(verbs, list) and all(isinstance(verb, str) and re.fullmatch(SEG, verb) for verb in verbs)):
        report("SL-MAN-004", "stringline.yaml", f"verbs must be a list of snake_case past-tense verbs, e.g. verbs: [clicked] (got {verbs!r})")
        verbs = []
    verbs = VERBS | set(verbs)
    # any keeps the keys a producer really sends, such as $exception_list or google-ads; names stay strings.
    property_names = settings.get("property_names", "snake")
    if property_names not in ("snake", "any"):
        report("SL-MAN-010", "stringline.yaml", "property_names must be snake or any")
        property_names = "snake"
    require(settings.get("external") == {}, "SL-MAN-005", "stringline.yaml", "keep external: {}; an estate cannot reference another estate")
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
    declarations = {path: posixpath.normpath(f"/{prefix}{path.as_posix()}") for path in [*layer_files, *link_targets.values()]}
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
        with reading(owners_file.as_posix()):
            if (root / owners_file).stat().st_size < OWNER_FILE_LIMIT:
                rules = [re.split(r"\s+#", line.strip(), maxsplit=1)[0].split()
                         for line in (read_owners or read)(owners_file).splitlines()
                         if line.strip() and not line.lstrip().startswith("#")]
                # Keep rules that could reach the estate or a covered path elsewhere in the repository.
                rules = [rule for rule in rules if not rule[0].startswith("/") or reaches(rule[0], f"/{anchor}")
                         or any(reaches(rule[0], name) for name in outside_controls)
                         or any(reaches_file(rule[0], name) for name in outside_declarations)]
    for pattern, *_ in rules:
        require(pattern == "*" or (re.fullmatch(r"/[a-zA-Z0-9._/-]+", pattern) and not unnormalized(pattern)),
                "SL-OWN-001", owners_file.as_posix(), f"unsupported pattern {pattern}")

    def effective_owners(name):
        return next((owners for pattern, *owners in reversed(rules) if covers(pattern, name)), [])

    def owner_handle(kind, name):
        return f"@{org}/{name}" if kind == "group" else f"@{name}"

    # An unconfigured scaffold has no declarations and init cannot choose a reviewer on the user's behalf.
    codeowners = {}
    for path, name in coverage.items():
        owners = effective_owners(name) if repository_owners else []
        if owners and all(CODEOWNER.fullmatch(owner) for owner in owners):
            codeowners[path] = {owner.casefold() for owner in owners}
        elif org:
            report("SL-OWN-004", path, "no code owner on the effective CODEOWNERS rule")

    catalog = Path("org/catalog-info.yaml")
    # A new estate has no org catalog yet.
    catalogs = [*([catalog] if (root / catalog).is_file() else []), *visible(root, "services/*/catalog-info.yaml")]
    for path in catalogs:
        owners = set()
        with reading(path):
            for i, doc in enumerate(yaml.load_all(read(path), Loader=SafeLoader), 1):
                with reading(path, f"doc[{i}]"):
                    doc = as_mapping(doc, "the document")
                    kind = doc["kind"].lower()
                    metadata = as_mapping(doc["metadata"], "metadata")
                    ns, name = (metadata[key] for key in ("namespace", "name"))
                    if kind == "group" and not isinstance(name, str):
                        report("SL-REF-001", path, "group name must be a string; quote numeric team slugs",
                               f"doc[{i}].metadata.name")
                        continue
                    define(path, f"{kind}:{ns}/{name}")
                    spec = as_mapping(doc["spec"], "spec")
                    if kind in EXPORTED:
                        exported(path, f"doc[{i}].spec", {key: spec.get(key) for key in ("owner", "lifecycle")})
                        optional_text(path, f"doc[{i}].spec.lifecycle", spec, "lifecycle")
                        facts[f"{kind}:{ns}/{name}"] = {"owner": spec.get("owner"), "status": spec.get("lifecycle")}
                    if kind in OWNER:
                        if kind == "group":
                            groups.append(f"group:{ns}/{name}")
                        else:
                            users.append((f"user:{ns}/{name}", spec.get("memberOf", [])))
                            for j, target in enumerate(spec.get("memberOf", [])):
                                link(path, f"doc[{i}].spec.memberOf[{j}]", target, "group")
                        require(ns == "default", "SL-OWN-003", path, f"{kind}s must use the default namespace")
                    else:
                        owner = spec.get("owner")
                        link(path, f"doc[{i}].spec.owner", owner, OWNER)
                        # CODEOWNERS names a team as @<org>/<group> and a person by login.
                        if isinstance(owner, str) and owner.startswith(("group:default/", "user:default/")):
                            handle = owner.split("/", 1)[1]
                            owners.add(owner_handle(owner.split(":", 1)[0], handle))
                    if kind in {"component", "api"}:
                        require(path.parent.name == f"{ns}.{name}", "SL-CAT-001", path, "directory must match namespace.name")
                        link(path, f"doc[{i}].spec.system", spec.get("system"), "system")
                    else:
                        require(path == catalog, "SL-CAT-002", path, f"{kind} belongs in the org catalog")
                    if "domain" in spec:
                        link(path, f"doc[{i}].spec.domain", spec["domain"], "domain")
                    for field, kinds in (("providesApis", "api"), ("consumesApis", "api"), ("dependsOn", ("component", "resource"))):
                        for j, target in enumerate(spec.get(field, [])):
                            link(path, f"doc[{i}].spec.{field}[{j}]", target, kinds)
                    if kind == "api" and spec.get("type") == "openapi":
                        # vacuum and oasdiff read services/*/openapi.yaml, so the catalog must point there.
                        require(spec.get("definition") == {"$text": "./openapi.yaml"}, "SL-CAT-003", path,
                                "an OpenAPI API uses $text: ./openapi.yaml", f"doc[{i}].spec.definition")
                    # Substitutions name files relative to the catalog; a missing one would leave its validator nothing to check.
                    # An absolute path holds only on one machine; resolving catches .. and symlinks that leave the estate.
                    # realpath leaves a symlink loop unresolved, where resolve() raises; it is then no file.
                    for field, target in substitutions(doc, f"doc[{i}]"):
                        file = None if not isinstance(target, str) or Path(target).is_absolute() else path.parent / target
                        if file is None or not Path(os.path.realpath(root / file)).is_relative_to(root):
                            report("SL-CAT-004", path, f"{target!r} is not a relative path inside the estate", field)
                        else:
                            require((root / file).is_file(), "SL-CAT-005", path, f"no file at {target}", field)
            # A file that declares only groups and users has no catalog owner to compare.
            if owners:
                require(set(effective_owners(f"/{anchor}{path}")) == owners,
                        "SL-OWN-002", path, f"CODEOWNERS expected {' '.join(sorted(owners))}")

    owner_key, stub_key = f"x-{org}-owner", f"x-{org}-concept"
    # glob() silently skips an unreadable directory. An unreadable ontology must not turn its pages back into
    # standalone definitions. A missing semantic/ is normal for an estate that has not adopted this layer.
    semantic = Path("semantic")
    documents = []
    listed_semantic = False

    def inside_estate(root, path):
        if Path(os.path.realpath(root / path)).is_relative_to(root):
            return True
        report("SL-READ-004", path, "resolves outside the estate")
        return False

    with reading(semantic):
        if not ((root / semantic).exists() or (root / semantic).is_symlink()) or inside_estate(root, semantic):
            try:
                documents = sorted(path for entry in (root / semantic).iterdir() if not hidden(path := entry.relative_to(root)))
            except FileNotFoundError:
                if (root / semantic).is_symlink():
                    raise
            listed_semantic = True
    ontologies = {path.name.removesuffix(".ontology.yaml"): path for path in documents
                  if path.name.endswith(".ontology.yaml")}
    concepts, stubs = {}, []
    concept_owners, concept_pages = {}, {}

    derived_concepts = set()

    def check_population(path, ns, doc, prefix=""):
        rows = doc.get("concept_mappings")
        if isinstance(rows, list):
            for i, row in enumerate(rows):
                if isinstance(row, dict) and "object_mappings" in row:
                    name = row.get("concept")
                    if isinstance(name, str) and (ns, name) in derived_concepts:
                        report("SL-ONT-006", path, f"{name} already derives its population through derived_by",
                               f"{prefix}concept_mappings[{i}].object_mappings")

    for ns, path in ontologies.items():
        with reading(path):
            if not re.fullmatch(NS, ns):
                report("SL-ONT-001", path, "name the file semantic/<namespace>.ontology.yaml")
                continue
            if not inside_estate(root, path):
                continue
            doc = as_mapping(load(path), "the document")
            require(doc.get("name") == ns, "SL-ONT-001", path, f"ontology name must match {ns}", "name")
            annotations = as_mapping(doc.get("annotations", {}), "annotations")
            owner = annotations.get(owner_key)
            if owner_key in annotations:
                link(path, f"annotations.{owner_key}", owner, OWNER)
            else:
                report("SL-ONT-002", path, "the ontology needs a default owner", f"annotations.{owner_key}")
            if not isinstance(doc["concepts"], list):
                report("SL-READ-005", path, "expected a list of concepts", "concepts")
                continue
            for i, concept in enumerate(doc["concepts"]):
                at = f"concepts[{i}]"
                with reading(path, at):
                    concept = as_mapping(concept, at)
                    name = concept.get("name")
                    snake = snake_case(name) if isinstance(name, str) and name.isascii() and len(name) <= 63 else ""
                    pascal = pascal_case(snake)
                    valid_id = bool(re.fullmatch(SEG, snake)) and len(snake) <= 63
                    if not valid_id or name != pascal:
                        suggested = snake_case(pascal) if valid_id else ""
                        usable = (bool(re.fullmatch(SEG, suggested)) and len(suggested) <= 63
                                  and pascal_case(suggested) == pascal)
                        hint = f"; use {pascal}" if usable else ""
                        report("SL-ONT-003", path, f"expected PascalCase with a reversible snake_case ID{hint}", f"{at}.name")
                        continue
                    annotations = as_mapping(concept.get("annotations", {}), f"{at}.annotations")
                    if concept.get("derived_by"):
                        derived_concepts.add((ns, name))
                    if owner_key in annotations:
                        link(path, f"{at}.annotations.{owner_key}", annotations[owner_key], OWNER)
                    if stub_key in annotations:
                        target = annotations[stub_key]
                        field = f"{at}.annotations.{stub_key}"
                        link(path, field, target, "concept")
                        parts = reference(target)
                        if parts and parts[0] == "concept" and len(parts[2]) <= 63:
                            expected = pascal_case(parts[2])
                            hint = f"; name it {expected}" if expected != name else ""
                            if parts[1] == ns or expected != name:
                                report("SL-ONT-005", path, f"a stub must name the same concept in another namespace{hint}", field)
                            else:
                                stubs.append((ns, at, concept, target))
                    elif name not in BUILTINS:
                        id_ = f"concept:{ns}/{snake}"
                        define(path, id_)
                        concepts[id_] = concept
                        concept_owners[id_] = annotations.get(owner_key, owner)

            embedded = doc.get("ontology_mappings")
            if isinstance(embedded, list):
                for i, mapping in enumerate(embedded):
                    if isinstance(mapping, dict):
                        check_population(path, ns, mapping, f"ontology_mappings[{i}].")

    # Resolve stubs after reading every ontology, including targets that sort after their stubs.
    bindings = ({(reference(id_)[1], concept["name"]): id_ for id_, concept in concepts.items()}
                | {(ns, stub["name"]): target for ns, _, stub, target in stubs})
    for ns, at, stub, target in stubs:
        path = ontologies[ns]
        target_ns = reference(target)[1]

        def verify_names(names, field):
            for name in names:
                if name in BUILTINS:
                    continue
                expected = bindings.get((target_ns, name))
                if expected is None or bindings.get((ns, name)) != expected:
                    report("SL-ONT-005", path, f"{name} must resolve to the concept used by {target}", f"{at}.{field}")

        source = concepts.get(target)
        parents = stub.get("extends", [])
        expected_parents = source.get("extends", []) if source is not None else None
        if not isinstance(parents, list) or not all(isinstance(name, str) for name in parents):
            report("SL-ONT-005", path, "extends must be a list of concept names", f"{at}.extends")
        elif source is not None and parents != expected_parents:
            report("SL-ONT-005", path, f"{target} declares extends {expected_parents!r}", f"{at}.extends")
        else:
            verify_names(parents, "extends")
        if source is None:
            if "identify_by" in stub:
                report("SL-ONT-005", path, f"cannot verify identify_by without an ontology defining {target}", f"{at}.identify_by")
            continue
        expected_type = source.get("type")
        require(isinstance(stub.get("type"), str) and stub["type"] == expected_type, "SL-ONT-005", path,
                f"{target} declares type {expected_type!r}", f"{at}.type")
        if "identify_by" in stub:
            names = stub["identify_by"]
            if "identify_by" not in source:
                hint = "; the identifier is inherited through extends" if expected_parents else ""
                report("SL-ONT-005", path, f"omit identify_by because {target} declares none{hint}", f"{at}.identify_by")
            elif not isinstance(names, list) or not all(isinstance(name, str) for name in names) or names != source["identify_by"]:
                report("SL-ONT-005", path, f"{target} declares identify_by {source['identify_by']!r}", f"{at}.identify_by")
            else:
                identifiers = set(names)
                roles = identifying_roles(stub, identifiers)
                expected_roles = identifying_roles(source, identifiers)
                if roles is not None and roles == expected_roles:
                    verify_names((name for players in roles.values() for name in players), "relationships")
                else:
                    report("SL-ONT-005", path, f"expected identifying role concepts {expected_roles!r} from {target}",
                           f"{at}.relationships")

    mapping_files = {path.name.removesuffix(".mapping.yaml"): path for path in documents
                     if path.name.endswith(".mapping.yaml")}
    for ns, path in mapping_files.items():
        with reading(path):
            if not re.fullmatch(NS, ns):
                report("SL-ONT-006", path, "name the file semantic/<namespace>.mapping.yaml")
                continue
            if not inside_estate(root, path):
                continue
            doc = as_mapping(load(path), "the document")
            check_population(path, ns, doc)
            require(doc.get("name") == ns, "SL-ONT-006", path, f"mapping name must match {ns}", "name")
            for key, expected in (("ontology_ref", {"name": ns, "iri": f"./{ns}.ontology.yaml"}),
                                  ("semantic_model_ref", {"name": ns, "iri": f"./{ns}.ossie.yaml"})):
                require(doc.get(key) == expected, "SL-ONT-006", path, f"must name {ns} at {expected['iri']}", key)
                sibling = path.with_name(expected["iri"][2:])
                require(sibling in documents and (root / sibling).is_file(), "SL-ONT-006", path,
                        f"missing sibling {sibling}", key)

    for path in visible(root, "context/*/*.md"):
        ns = path.parent.name
        id_ = f"concept:{ns}/{path.stem}"
        if listed_semantic:
            if ns not in ontologies:
                define(path, id_)
            elif id_ in concept_owners:
                concept_pages[id_] = str(path)
            else:
                report("SL-ONT-004", path, f"{ontologies[ns]} does not declare {id_} as a local concept")
        with reading(path):
            parts = re.split(r"^---[ \t]*$", read(path), maxsplit=2, flags=re.MULTILINE)
            has_frontmatter = len(parts) == 3 and not parts[0]
            require(has_frontmatter, "SL-CTX-001", path, "missing OKF frontmatter")
            if has_frontmatter:
                # The frontmatter keeps the newline after the opening ---, so its YAML lines are the file's lines.
                meta = as_mapping(yaml.load(parts[1], Loader=SafeLoader), "the frontmatter")
                page_type = meta.get("type")
                require(isinstance(page_type, str) and page_type.strip(), "SL-CTX-002", path,
                        "OKF frontmatter type must be a non-blank string", "type")
                if (listed_semantic and ns not in ontologies) or owner_key in meta:
                    link(path, owner_key, meta.get(owner_key), OWNER)
                    if id_ in concept_owners and concept_owners[id_] is not None:
                        require(meta[owner_key] == concept_owners[id_], "SL-ONT-004", path,
                                "page owner differs from the ontology concept owner", owner_key)

    def mapping_rows(rows):
        if isinstance(rows, list):
            yield from ((i, row) for i, row in enumerate(rows) if isinstance(row, dict))

    def column_labels(field):
        """The index and value of each personalData entry on this ODCS property."""
        return [(k, item["value"]) for k, item in mapping_rows(field.get("customProperties"))
                if item.get("property") == "personalData" and "value" in item]

    def base_column_labels(path):
        labels = []
        try:
            old = yaml.load(at_base(path), Loader=SchemaLoader)
        except OSError:
            report("SL-READ-004", f"{path} (merge-base)", "Git could not read it at the merge base; run the check again")
            return labels
        except (ValueError, OverflowError, yaml.YAMLError, RecursionError):
            return labels
        tables = old.get("schema") if isinstance(old, dict) else None
        if not (isinstance(tables, list) and len(tables) == 1 and isinstance(tables[0], dict)):
            return labels
        columns = tables[0].get("properties")
        for field in columns if isinstance(columns, list) else []:
            if not isinstance(field, dict) or not isinstance(name := field.get("name"), str):
                continue
            values = column_labels(field)
            assessment = values[0][1] if len(values) == 1 and values[0][1] in LABELS else UNASSESSED
            labels.append((field.get("physicalName", name), field.get("id"), name, assessment))
        return labels

    def unique_column_keys(columns, position):
        indexes = defaultdict(list)
        for index, column in columns.items():
            key = column[position]
            if isinstance(key, str) and key:
                indexes[key].append(index)
        return {key: group[0] for key, group in indexes.items() if len(group) == 1}

    def prior_assessments(fields, previous):
        current = {}
        for index, field in enumerate(fields):
            if isinstance(field, dict) and isinstance(name := field.get("name"), str):
                current[index] = (field.get("physicalName", name), field.get("id"), name)

        old_columns = dict(enumerate(previous))
        matches = defaultdict(set)
        # Match name, property ID and logical name each track the column independently.
        for position in (0, 1, 2):
            old_keys = unique_column_keys(old_columns, position)
            for key, index in unique_column_keys(current, position).items():
                if key in old_keys:
                    matches[index].add(old_keys[key])

        assessments, paired = {}, set()
        for index, hits in matches.items():
            assessments[index] = max((previous[i][3] for i in hits if previous[i][3] in LABELS),
                                     key=LABELS.index, default=UNASSESSED)
            # Only an unambiguous match within the logical name resolves a sibling for the fallback.
            if len(hits) == 1:
                old_index = next(iter(hits))
                if previous[old_index][2] == current[index][2]:
                    paired.add(old_index)
        remaining_labels = defaultdict(list)
        for index, (_, _, name, value) in old_columns.items():
            if index not in paired and value in LABELS:
                remaining_labels[name].append(value)
        strongest = {name: max(values, key=LABELS.index) for name, values in remaining_labels.items()}
        assessments.update({index: strongest[name] for index, (_, _, name) in current.items()
                            if index not in matches and name in strongest})
        return assessments

    def label(path, field, at):
        """The personalData label of the ODCS property field at at, or unassessed. The properties declared inside it,
        as an object's properties or an array's items, are checked too; only a column's own label is exported."""
        labels = column_labels(field)
        for k, _ in labels[1:]:
            report("SL-CON-005", path, "repeats personalData; a property takes one label", f"{at}.customProperties[{k}]")
        for k, value in labels[:1]:
            require(value in LABELS, "SL-CON-005", path, "personalData must be none, indirect or direct",
                    f"{at}.customProperties[{k}].value")
        for m, child in mapping_rows(field.get("properties")):
            label(path, child, f"{at}.properties[{m}]")
        if isinstance(field.get("items"), dict):
            label(path, field["items"], f"{at}.items")
        return labels[0][1] if len(labels) == 1 and labels[0][1] in LABELS else UNASSESSED

    def contract_shape(error, path, doc):
        at = list(error.path)
        if error.validator == "required":
            return not at and error.message == "'id' is a required property"
        if error.validator == "unevaluatedProperties" and isinstance(error.instance, dict):
            # A failing subschema stops ODCS counting even its known keys as evaluated.
            if len(at) == 2 and at[0] == "servers" and error.instance.get("type") == "bigquery":
                names = ("project", "dataset")
            elif len(at) == 4 and at[:3] == ["schema", 0, "properties"]:
                names = ("name", "physicalName")
            else:
                return False
            bad = [name for name in names if name in error.instance and not isinstance(error.instance[name], str)]
            if bad:
                corrected = deepcopy(doc)
                instance = corrected
                for part in at:
                    instance = instance[part]
                for name in bad:
                    instance[name] = "name"
                for remaining in ODCS.iter_errors(corrected):
                    if remaining.validator == error.validator and remaining.path == error.path:
                        report("SL-CON-006", path, rule(remaining), pointer(at))
                return True
        if error.validator != "type":
            return False
        if at in (["domain"], ["name"], ["id"], ["schema"]):
            return True  # SL-CON-001 and SL-CON-002 already require the path identity and exactly one table.
        if len(at) == 5 and at[:3] == ["schema", 0, "properties"] and at[4] in ("name", "physicalName"):
            return not named(path, f"schema[0].properties[{at[3]}].{at[4]}", error.instance)
        if (len(at) == 3 and at[0] == "servers" and at[2] in ("project", "dataset") and
                doc["servers"][at[1]].get("type") == "bigquery"):
            return not named(path, f"servers[{at[1]}].{at[2]}", error.instance)
        return False

    column_sources = {}
    for path in visible(root, "contracts/*/*.odcs.yaml"):
        ns, name = path.parent.name, path.name.removesuffix(".odcs.yaml")
        id_ = f"dataset:{ns}/{name}"
        define(path, id_)
        with reading(path):
            if path not in link_targets and not inside_estate(root, path):
                continue
            doc = load(path, SchemaLoader)
            tables = doc.get("schema") if isinstance(doc, dict) else None
            if isinstance(doc, dict):
                require((doc.get("domain"), doc.get("name"), doc.get("id")) == (ns, name, id_), "SL-CON-001", path,
                        f"ODCS domain, name and id must match {id_}")
                require(isinstance(tables, list) and len(tables) == 1, "SL-CON-002", path,
                        "expected one ODCS schema object")
            errors = schema_violations(ODCS, doc, path, "SL-CON-006", lambda error: contract_shape(error, path, doc))
            if errors is None or not isinstance(doc, dict):
                continue
            custom = list(mapping_rows(doc.get("customProperties")))
            if isinstance(tables, list) and len(tables) == 1 and isinstance(tables[0], dict):
                table, columns, matched, sources = tables[0], [], {}, {}
                previous = base_column_labels(path) if str(path) in contract_history else []
                fields = table.get("properties", [])
                assessments = prior_assessments(fields, previous) if previous and isinstance(fields, list) else {}
                unnamed = not isinstance(fields, list) or not all(isinstance(field, dict) for field in fields)
                for j, field in mapping_rows(fields):
                    at = f"schema[0].properties[{j}]"
                    personal = label(path, field, at)
                    # Sinks and code read a column by its physical name; Cedar keeps the name.
                    column_name = field.get("name")
                    match = field.get("physicalName", column_name)
                    if "name" not in field or not (named(path, f"{at}.name", column_name) and
                                                   named(path, f"{at}.physicalName", match)):
                        unnamed = True
                        continue
                    before = assessments.get(j, UNASSESSED)
                    if lowered(before, personal):
                        report("SL-EVO-010", path, f"lowered personalData ({before} -> {personal}) requires "
                               "schema-change-reviewed", at)
                    elif before in LABELS and personal == UNASSESSED and not column_labels(field):
                        report("SL-EVO-011", path, f"removed personalData ({before}), which requires "
                               "schema-change-reviewed", at)
                    columns.append((field["name"], personal))
                    if match in matched:
                        report("SL-CON-004", path, f"columns {matched[match]['name']!r} and {field['name']!r} share "
                               f"the match name {match!r}", at)
                    column = {"name": field["name"], "logicalType": field.get("logicalType"),
                              "physicalType": field.get("physicalType"),
                              "required": field.get("required", False), "personalData": personal}
                    matched.setdefault(match, column)
                    sources.setdefault(match, field)
                if not errors and not unnamed:
                    column_sources[id_] = sources
                contract_rows.append((id_, columns))
                # BigQuery first: other server types have no address yet.
                physical, located = table.get("physicalName", table.get("name")), set()
                for k, server in mapping_rows(doc.get("servers")):
                    at = f"servers[{k}]"
                    if (server.get("type") == "bigquery" and "project" in server and "dataset" in server and
                            ("name" in table or "physicalName" in table) and all([
                            named(path, f"{at}.project", server["project"]),
                            named(path, f"{at}.dataset", server["dataset"]),
                            named(path, "schema[0].physicalName" if "physicalName" in table else "schema[0].name", physical)])):
                        located.add(f"bigquery:{server['project']}.{server['dataset']}.{physical}")
                for address in sorted(located):
                    other = addresses.setdefault(address, id_)
                    require(other == id_, "SL-CON-003", path, f"address {address} is also declared by {other}")
                owner = next((field.get("value") for _, field in custom if field.get("property") == "owner"), None)
                exported(path, None, {"owner": owner})
                facts[id_] = {"owner": owner, "status": doc.get("status"), "version": doc.get("version"),
                              "address": sorted(located),
                              # Sinks check no columns against a contract whose columns cannot all be read.
                              "columns": None if unnamed else matched}
            # ODCS makes description optional.
            description = doc.get("description")
            authorities = description.get("authoritativeDefinitions") if isinstance(description, dict) else None
            for i, field in mapping_rows(authorities):
                if field.get("type") == "businessDefinition" and "url" in field:
                    link(path, f"description.authoritativeDefinitions[{i}].url", field["url"], "concept")
            for i, field in custom:
                key = field.get("property")
                kind = {"owner": OWNER, "sourceEvent": "event", "sourceDataset": "dataset"}.get(key) if isinstance(key, str) else None
                if kind and "value" in field:
                    link(path, f"customProperties[{i}].value ({key})", field["value"], kind)

    for path in (path for path in documents if path.name.endswith(".ossie.yaml")):
        ns = path.name.removesuffix(".ossie.yaml")
        # Every ID the model derives starts with the file name, so one that is no namespace is the one problem.
        canonical_ns = re.fullmatch(NS, ns)
        if not canonical_ns:
            report("SL-SEM-001", path, f"{ns} is not a namespace ({NS}); name the file semantic/<namespace>.ossie.yaml "
                   "and the model after its namespace")
        with reading(path):
            if not inside_estate(root, path):
                continue
            doc = load(path, SchemaLoader)
            if canonical_ns and isinstance(doc, dict) and "name" in doc:
                require(doc["name"] == ns, "SL-SEM-001", path, f"Ossie model name must match {ns}")
            errors = schema_violations(OSSIE, doc, path, "SL-SEM-002",
                                       lambda error: canonical_ns and error.validator == "type" and list(error.path) == ["name"])
            if errors is None or errors or not canonical_ns:
                continue

            def extensions(node, where):
                """The data of each of node's nonportable extensions that carry this estate's vendor name."""
                for j, extension in enumerate(node.get("nonportable_extensions", [])):
                    if extension.get("vendor_name") == identifier:
                        at = f"{where}.nonportable_extensions[{j}].data"
                        yield at, as_mapping(extension.get("data"), at)

            def metric(where, name, node):
                define(path, f"metric:{ns}/{name}")
                for at, data in extensions(node, where):
                    for field, kind in (("concept", "concept"), ("owner", OWNER)):
                        link(path, f"{at}.{field}", data.get(field), kind)

            for i, dataset in enumerate(doc.get("datasets", [])):
                # A dataset is the model's own unless its extensions name datasets of another namespace; each is checked.
                targets = [(f"{at}.dataset", data["dataset"]) for at, data in extensions(dataset, f"datasets[{i}]")
                           if "dataset" in data]
                for target in targets or [(f"datasets[{i}].name", f"dataset:{ns}/{dataset['name']}")]:
                    link(path, *target, "dataset")
                # Dataset metric names are unique only within their dataset.
                for j, node in enumerate(dataset.get("metrics", [])):
                    metric(f"datasets[{i}].metrics[{j}]", f"{dataset['name']}.{node['name']}", node)
            for i, node in enumerate(doc.get("metrics", [])):
                metric(f"metrics[{i}]", node["name"], node)

    columns = {f"{id_}.{name}" for id_, names in contract_rows for name, _ in names}
    for path in visible(root, "policies/*.cedar"):
        with reading(path):
            for i, (annotations, literals) in enumerate(cedar_policies(read(path))):
                ns, dot, name = (annotations.get("id") or "").partition(".")
                if dot:
                    define(path, f"policy:{ns}/{name}")
                else:
                    report("SL-POL-001", path, f'policy[{i}] needs @id("<namespace>.<name>")')
                for type_, target in literals:
                    at = f"policy[{i}].{type_.rsplit('::', 1)[-1]}"
                    kind = {f"{cedar}::Group": "group", f"{cedar}::User": "user", f"{cedar}::Dataset": "dataset"}.get(type_)
                    if kind:
                        link(path, at, target, kind)
                    # A column is no definition; one of a contract whose columns cannot all be read is not reported again.
                    elif type_ == f"{cedar}::Column" and target not in columns and not any(
                            target.startswith(f"{id_}.") for id_ in definitions
                            if id_.startswith("dataset:") and facts.get(id_, {}).get("columns") is None):
                        report("SL-REF-004", path, f"dangling reference {target}", at)

    # Each shared schema is read whole, so what it may not use is reported even where no event refers to it; one that
    # links out of the shared schemas is not read, as a $ref to it is refused.
    for path in visible(root, "events/_shared.schema.yaml") + visible(root, "events/_shared/*.schema.yaml"):
        landing = stray(path, root)
        if landing:
            report("SL-EVT-012", path, f"a link to {landing} is not supported in Stringline estates; a shared schema is "
                   "a file in events/_shared/")
            continue
        with reading(path):
            raw = schema_document(path)
            if errors := written_errors(path, raw):
                broken[path] = errors
            else:
                resolved(path, read, root, documents=schema_documents)
    # The former Makefile metaschema step also checked loose schemas and sink payloads that no mapping uses.
    for path in visible(root, "events/*.schema.yaml"):
        if not shared(path):
            with reading(path):
                if inside_estate(root, path):
                    written_errors(path, schema_document(path))
    current, folders, majors = set(), set(), defaultdict(set)
    # (file, JSON Pointer, whether the key is a string) of each property name and personal-data label checked: a shared
    # definition is checked once, where it is written.
    names_checked = set()
    # events/_shared/ holds definitions for $ref, not events.
    for path in sorted(p for p in visible(root, "events/*/*.schema.yaml") if p.parent != SHARED_DIR):
        current.add(str(path))
        ns = path.parent.name
        match = EVENT_FILE.fullmatch(path.name)
        require(match, "SL-EVT-001", path, "expected <entity>.<action>.v<major>.schema.yaml")
        if not match:
            with reading(path):
                if inside_estate(root, path):
                    raw = schema_document(path)
                    written_errors(path, raw)
                    schema_violations(EVENT_META, raw, path, "SL-EVT-016")
            continue
        name, major = match[1], int(match[2])
        # The ID comes from the path, so references to an event whose schema cannot be read do not dangle.
        id_ = f"event:{ns}/{name}"
        majors[id_].add(major)
        define(path, id_)
        # Namespaced, so two namespaces may declare the same <entity>.<action>.
        folder = Path("events/fixtures") / ns / f"{name}.v{major}"
        folders.add(folder)
        # What the history checks below need, in case this schema cannot be read or checked.
        schema, errors, usable, state = None, False, None, None
        with reading(path):
            if path not in link_targets and not Path(os.path.realpath(root / path)).is_relative_to(root):
                raise Invalid("resolves outside the estate", code="SL-READ-004")
            raw = schema_document(path)
            problems = written_errors(path, raw)
            errors = bool(problems)
            if not isinstance(raw, dict):
                if errors:
                    at, message = problems[0]
                    raise Invalid(message, str(path), "SL-EVT-002", at or None)
                raise Invalid("an event needs an object with an x-event block", code="SL-EVT-016", path="")
            meta = raw.get("x-event")
            schema_violations(EVENT_META, raw, path, "SL-EVT-016", lambda error:
                              list(error.path) in (["x-event", "status"], ["x-event", "concept"]) or
                              list(error.path) == ["x-event"] and error.validator == "required"
                              and error.message == "'status' is a required property")
            if isinstance(meta, dict):
                state = meta.get("status")
                require(state in ("draft", "active", "retired"), "SL-EVT-013", path,
                        "must be draft, active or retired", "x-event.status")
            # Each schema the event inlines, where it is written: its own and the shared definitions it reaches.
            reached = []
            if not errors:
                schema = resolved(path, read, root, visit=lambda *node: reached.append(node), documents=schema_documents)
                errors = unusable(path, schema, raw, reached)
            else:
                # Naming, references and fixture parsing still give useful diagnostics against an invalid schema.
                schema = raw
                with reading(path):
                    try:
                        if all(at for at, _ in problems):
                            resolved(path, read, root, visit=lambda *node: reached.append(node), documents=schema_documents)
                    except Invalid as error:
                        if not (error.code == "SL-EVT-002" and error.file == str(path) and
                                any(at == error.path for at, _ in problems)):
                            raise
            title = schema.get("title")
            canonical = f"{ns}.{name}"
            require(title == canonical, "SL-EVT-003", path, f"title must be {canonical}")
            require((not isinstance(title, str) or len(title) <= 63) and len(canonical) <= 63 and re.fullmatch(NS, ns), "SL-EVT-004", path,
                    "event name exceeds 63 characters or has an invalid namespace")
            require(ns != "otel", "SL-EVT-005", path, "reserved event namespace otel")
            action = name.split(".")[-1]
            if action not in verbs:
                report("SL-EVT-006", path, f"unknown past-tense verb in {name}; if {action} is one, add it to verbs in stringline.yaml",
                       severity="warning")
            usable = None if errors else schema
            events[id_][major] = title, usable
            event_files[id_, major] = path
            meta = meta if isinstance(meta, dict) else {}
            for field, kind in (("owner", OWNER), ("producer", "component")):
                if isinstance(meta.get(field), str):
                    link(path, f"x-event.{field}", meta[field], kind)
            concept = meta.get("concept")
            if "concept" in meta:
                link(path, "x-event.concept", concept, "concept")
            if isinstance(concept, str) and concept in concepts:
                require(concepts[concept].get("type") == "EntityType", "SL-ONT-007", path,
                        "an event concept must be an EntityType", "x-event.concept")
            event_facts[id_][major] = {"file": str(path), "title": title, "owner": meta.get("owner"),
                                       "producer": meta.get("producer"), "status": meta.get("status")}

            # Event properties are snake_case unless property_names is any; a shared definition only a sink payload
            # uses may keep wire names.
            for file, where, node in reached:
                at = f"{where}/x-personal-data"
                if "x-personal-data" in node and (str(file), at, True) not in names_checked:
                    names_checked.add((str(file), at, True))
                    require(node["x-personal-data"] in LABELS, "SL-EVT-015", file,
                            "x-personal-data must be none, indirect or direct", at)
                properties = node.get("properties", {})
                for prop in properties if isinstance(properties, dict) else ():
                    # A key that is no string is reported at the map, as its text may match a string key's.
                    at = f"{where}/properties" + (f"/{escaped(prop)}" if isinstance(prop, str) else "")
                    if (str(file), at, isinstance(prop, str)) not in names_checked:
                        names_checked.add((str(file), at, isinstance(prop, str)))
                        if not isinstance(prop, str):
                            report("SL-EVT-007", file, "property names must be strings; quote each key (YAML reads "
                                   "unquoted 1, true and null as other types)", at)
                        elif property_names == "snake":
                            require(re.fullmatch(SEG, prop), "SL-EVT-007", file, f"invalid property name {prop}", at)
            for fixture in visible(root, f"{folder}/*.json"):
                with reading(fixture):
                    data = json.loads(read(fixture))
                    if fixture.name.endswith(".cloudevent.json"):
                        data = as_mapping(data, "the CloudEvent")
                        for at, message in envelope(data):
                            report("SL-EVT-014", fixture, message, at)
                        require(data.get("dataschema") == schema.get("$id") and data.get("type") == f"com.{org}.{title}",
                                "SL-EVT-008", fixture, "CloudEvents type or dataschema differs from event")
                        data = data["data"]
                    payload(usable, data, fixture, "SL-EVT-009")
        # A major that was draft at the merge base may change freely, also as it becomes active; one that was not
        # may never become draft again.
        before = None
        if str(path) in history:
            try:
                before = base_status(path)
            except OSError:
                # Git listed it there, so the history checks cannot pass without it.
                report("SL-READ-004", f"{path} (merge-base)", "Git could not read it at the merge base; run the check again")
        if before == "draft":
            drafts.add((id_, major))
        if before in ("active", "retired") and state == "draft":
            report("SL-EVO-006", path, f"was {before} at the merge base and may not become draft; publish a new major",
                   "x-event.status")
        # Outside the schema's own checks, so a schema that cannot be read or checked never hides a removed fixture.
        if str(path) in history and before != "draft":
            # Schemas that cannot validate payloads, here or at the merge base, have no compatibility to compare;
            # the fixtures from the merge base are checked all the same.
            with reading(path):
                old = merge_base_schema(path)
                if old is not None and schema is not None and not errors and not any(schema_errors(old)):
                    for change in compatibility(old, schema):
                        report("SL-EVO-002" if change.review else "SL-EVO-001", path, change.message, change.pointer)
            # A 0.1 base kept a major's fixtures at events/fixtures/<entity>.<action>.v<major>/ and checked them
            # against that major in every namespace; each namespace keeps them as its own history.
            legacy = f"events/fixtures/{name}.v{major}/"
            for original in sorted(p for p in history if p.startswith((f"{folder}/", legacy)) and p.endswith(".json")):
                moved = original.startswith(legacy)
                fixture = folder / original.removeprefix(legacy) if moved else Path(original)
                if not (root / fixture).is_file():
                    report("SL-EVO-004", fixture, "removed historical fixture" +
                           (f" ({original} at the merge base)" if moved else ""))
                previous = git("show", f"{base}:./{original}", text=False, root=root)
                # An unchanged fixture is checked, or reported unreadable, where it is read above; the merge-base
                # version of one that cannot be read is checked all the same.
                try:
                    changed = not (root / fixture).is_file() or (root / fixture).read_bytes() != previous
                except OSError:
                    changed = True
                if changed:
                    with reading(f"{original} (merge-base)"):
                        data = json.loads(previous.decode("utf-8"))
                        payload(usable, data["data"] if original.endswith(".cloudevent.json") else data,
                                original + " (merge-base)", "SL-EVO-005")

    # A fixture no event major reads, such as one at the 0.1 path without a namespace, would pass unchecked.
    for fixture in visible(root, "events/fixtures/**/*.json"):
        require(fixture.parent in folders, "SL-EVT-010", fixture,
                "no event major reads this fixture; use events/fixtures/<namespace>/<entity>.<action>.v<major>/")

    for removed in sorted(history - current):
        match = EVENT_FILE.fullmatch(Path(removed).name)
        if match:
            try:
                draft = base_status(removed) == "draft"
            except OSError:
                draft = False
            require(draft, "SL-EVO-003", removed, "removed event major")
            if draft:
                drafts.add((f"event:{Path(removed).parent.name}/{match[1]}", int(match[2])))

    # Each profile is read once, and what stops it is an error: a sink that cannot be read names no payload schema,
    # so one that is off could otherwise check a schema they share as warnings alone.
    profiles = {}
    for path in visible(root, "sinks/*.yaml"):
        with reading(path):
            if not inside_estate(root, path):
                continue
            profile = load(path, SchemaLoader)
            if not isinstance(profile, dict):
                schema_violations(SINK_PROFILE, profile, path, "SL-SNK-022")
                continue
            profiles[path] = profile
            mappings = profile.get("mappings", [])
            for mapping in mappings if isinstance(mappings, list) else ():
                name = mapping.get("payload_schema") if isinstance(mapping, dict) else None
                if isinstance(name, str) and payload_pattern.fullmatch(name):
                    payload_live[name] = payload_live.get(name, False) or profile.get("enabled") is not False

    def listed(file, at, fields, first):
        """Normalize a sink's fields to [first, target] pairs and report malformed entries."""
        if not (isinstance(fields, list) and fields):
            report("SL-READ-005", file, f"must be a non-empty list of [{first}, target] pairs", at, off=False)
            return []
        fields = list(map(field_pair, fields))
        readable = True
        for j, pair in enumerate(fields):
            if not (isinstance(pair, list) and len(pair) == 2):
                report("SL-READ-005", file, f"must be a [{first}, target] pair", f"{at}[{j}]", off=False)
                readable = False
            elif not all([named(file, f"{at}[{j}][{k}]", part, off=False) for k, part in enumerate(pair)]):
                readable = False
            else:
                # The pair is not printed: a field may hold any text.
                if pair in fields[:j]:
                    report("SL-READ-005", file, f"repeats {at}[{fields.index(pair)}]", f"{at}[{j}]", off=False)
        return fields if readable else []

    # The event majors that sinks copy from, each $ref kept apart from the keywords beside it: merged, a label beside
    # a $ref hides the label of the definition it names.
    apart = {}

    def read_base_payload(path):
        # A missing source and a blob Git failed to read supply different evidence.
        try:
            return at_base(path)
        except OSError as error:
            if isinstance(error, FileNotFoundError) and str(path) not in sink_history and not git(
                    "ls-tree", "--name-only", base, "--", str(path), root=root):
                raise
            raise Invalid("Git could not read it at the merge base; run the check again",
                          f"{path} (merge-base)", "SL-READ-004") from None

    @cache
    def base_column_sources(dataset):
        _, ns, name = reference(dataset)
        file = Path("contracts") / ns / f"{name}.odcs.yaml"
        doc = yaml.load(read_base_payload(file), Loader=SchemaLoader)
        if not ODCS.is_valid(doc) or len(doc.get("schema", [])) != 1:
            return {}
        table, = doc["schema"]
        columns = {}
        for field in table.get("properties", []):
            columns.setdefault(field.get("physicalName", field["name"]), field)
        return columns

    @cache
    def event_review_schema(event, major):
        return resolved(event_files[event, major], read, root, merges=annotation, documents=schema_documents)

    def base_projection(key, pairs):
        kind, source, selector = key
        if kind == "dataset":
            columns = base_column_sources(source)
            return copied_payload(pairs, lambda field, _: [column_schema(columns[field])] if field in columns else [])
        schema = merge_base_schema(event_files[source, selector], read_base_payload, merges=annotation)
        if schema is not None and not any(schema_errors(schema)):
            return copied_payload(pairs, lambda field, _: event_property_schemas(schema, field))
        return None

    needs = "; a payload schema change requires schema-change-reviewed"

    def compare_payloads(old, new, file, prefix=""):
        changes = list(compatibility(old, new))
        # Check quoted names and raw pointer segments before formatting the diagnostic.
        shown = [change for change in changes if all(map(plain, (*change.names, *change.segments)))]
        for change in shown:
            report("SL-EVO-007", file, change.message.removesuffix(" requires schema-change-reviewed")
                   .removesuffix(" require schema-change-reviewed") + needs, (prefix + (change.pointer or "")) or None)
        if len(shown) < len(changes) or not changes and not same(asserted(old), asserted(new)):
            report("SL-EVO-007", file, "changed in more than descriptions and other annotations" + needs, prefix or None)

    def strongest(event, major, names):
        """The strongest x-personal-data label that may apply to the property at names of an event major: its own, that
        of a definition it refers to, and that of any branch of allOf, anyOf or oneOf on the way; none without one."""
        if (event, major) not in apart:
            apart[event, major] = resolved(event_files[event, major], read, root, merges=lambda key: False, documents=schema_documents)
        labels = [node.get("x-personal-data") for node in schemas_at(apart[event, major], names, ("allOf", "anyOf", "oneOf"))
                  if isinstance(node, dict)]
        return max((found for found in labels if found in LABELS), key=LABELS.index, default="none")

    # A link under sinks/ is read here as what it leads to and at the merge base as the link itself, so the two
    # cannot be compared: sink profiles, payload schemas and fixtures are files and folders of their own.
    for path in sorted(p for p in [Path("sinks"), *visible(root, "sinks/**/*")] if (root / p).is_symlink()):
        report("SL-SNK-021", path, "is a symbolic link; put the file or folder itself under sinks/")
    for name in sorted(base_links):
        report("SL-SNK-021", f"{name} (merge-base)", "was a symbolic link at the merge base; what it led to is not "
               "compared", severity="note")

    # The payload schema and the fields each mapping named at the merge base, by sink profile and mapping_key(), and
    # the profiles that were off there; a profile YAML cannot read there names none and was not off.
    base_payloads, base_fields, base_derived, was_off = {}, {}, set(), set()
    base_payload_off = {}
    for name in sorted(p for p in sink_history if Path(p).parent == Path("sinks") and p.endswith(".yaml")):
        try:
            old = yaml.load(at_base(name), Loader=SchemaLoader)
        except OSError:
            report("SL-READ-004", f"{name} (merge-base)", "Git could not read it at the merge base; run the check again")
            continue
        except (ValueError, OverflowError, yaml.YAMLError, RecursionError):
            continue
        if isinstance(old, dict) and old.get("enabled") is False:
            was_off.add(name)
        rows = old.get("mappings") if isinstance(old, dict) else None
        for mapping in rows if isinstance(rows, list) else []:
            key = mapping_key(mapping) if isinstance(mapping, dict) else None
            if isinstance(mapping, dict) and isinstance(mapping.get("payload_schema"), str):
                payload_name = mapping["payload_schema"]
                canonical = os.path.normpath(payload_name)
                base_payload_off[canonical] = base_payload_off.get(canonical, True) and name in was_off
                if key:
                    base_payloads[name, key] = payload_name
            if key and "fields" in mapping:
                base_fields[name, key] = pairs_of(mapping["fields"])
                if "payload_schema" not in mapping:
                    base_derived.add((name, key))
    # The payload schemas to compare with the merge base, each with whether only sinks that are off name it.
    compared = {}
    for path, profile in profiles.items():
        sink_off = False
        with reading(path):
            def sharper(error):
                at = list(error.path)
                key = error.validator
                if at == ["sink"] or not at and error.message == "'sink' is a required property":
                    # The name must match the filename, which may itself need the schema's pattern check.
                    return profile.get("sink") != path.stem
                if at[:1] != ["mappings"] or len(at) < 2:
                    return False
                mapping = profile["mappings"][at[1]]
                if not isinstance(mapping, dict):
                    return False
                if key == "anyOf" and len(at) == 2:
                    report("SL-SNK-022", path, "needs fields or payload_schema", pointer(at), off=False)
                    return True
                if key == "oneOf" and len(at) == 2:
                    return True  # SL-SNK-013 identifies the conflicting inputs.
                reads_event = "event" in mapping
                if reads_event == ("dataset" in mapping):
                    return False
                if len(at) == 3 and at[2] == "name":
                    return True  # named() can explain when YAML turned a name into a number or boolean.
                if not isinstance(mapping.get("name"), str) or not mapping["name"]:
                    return False
                if not reads_event:
                    if not isinstance(mapping["dataset"], str) or not mapping["dataset"]:
                        if len(at) == 2 or at[2] == "fixtures":
                            return False  # The dataset check will stop before it reaches the fixtures.
                    return "fields" in mapping and (
                        len(at) >= 3 and at[2] in ("dataset", "fields", "fixtures") and
                        (at[2] != "fixtures" or key == "minItems") or
                        len(at) == 2 and error.message == "'fixtures' is a required property")
                major = mapping.get("major")
                if (len(at) == 3 and at[2] == "major" or len(at) == 2 and
                        error.message == "'major' is a dependency of 'event'"):
                    return type(major) is not int or major < 1
                if not isinstance(mapping["event"], str) or type(major) not in (int, type(None)):
                    return False
                if len(at) == 2:
                    return error.message == "'fixtures' is a required property"
                return at[2] == "fields" or at[2] == "fixtures" and key == "minItems"

            violations = schema_violations(SINK_PROFILE, profile, path, "SL-SNK-022", sharper)
            if violations is None:
                continue
            # A sink that is off gets every check; enabled: false keeps it out of the export alone.
            sink_off = profile.get("enabled") is False
            if profile.get("sink") != path.stem:
                malformed = any(list(error.path) == ["sink"] or
                                not error.path and error.message == "'sink' is a required property" for error in violations)
                report("SL-SNK-001", path, "sink must match filename", off=False if malformed else None)
            invalid_paths = {tuple(error.path) for error in violations if error.validator in ("pattern", "type")}
            # What a sink changed while it was off was a warning, so turning it on is what a reviewer sees.
            if str(path) in was_off and profile.get("enabled") is True:
                report("SL-EVO-008", path, "was off at the merge base (enabled: false); turning a sink on requires "
                       "schema-change-reviewed", "enabled")
            # The names each mapped event gets; one event may map several majors while they run side by side.
            mapped, keys, rows = {}, set(), []
            checked_pairs = checked_copies = False
            mappings = profile.get("mappings", [])
            if not isinstance(mappings, list):
                continue
            for i, mapping in enumerate(mappings):
                with reading(path, f"mappings[{i}]"):
                    if not isinstance(mapping, dict):
                        continue
                    # The copies to check in fixtures, and whether the source event major was draft at the merge base.
                    copies, draft = [], False
                    derive = "fields" in mapping and "payload_schema" not in mapping
                    if ("event" in mapping) == ("dataset" in mapping):
                        report("SL-SNK-013", path, f"mappings[{i}] needs either event or dataset", off=False)
                        continue
                    if "name" not in mapping or not named(path, f"mappings[{i}].name", mapping["name"], off=False):
                        continue
                    if "dataset" in mapping:
                        if "fields" not in mapping:
                            continue
                        dataset, name, fields = mapping["dataset"], mapping["name"], mapping["fields"]
                        readable = named(path, f"mappings[{i}].dataset", dataset, off=False if not isinstance(dataset, str) else None)
                        if readable:
                            link(path, f"mappings[{i}].dataset", dataset, "dataset")
                        fields = listed(path, f"mappings[{i}].fields", fields, "column")
                        if not fields or not readable:
                            continue
                        require(("dataset", dataset, name) not in keys, "SL-SNK-012", path,
                                f"duplicate mapping {name!r} for {dataset}")
                        keys.add(("dataset", dataset, name))
                        # None when the dataset is not declared or its contract cannot be read; both are reported.
                        known = facts.get(dataset, {}).get("columns")

                        def unknown(column, file, where=None):
                            if known is not None and column not in known:
                                report("SL-SNK-014", file, f"{path.stem} mapping {name!r} reads column {column!r}, "
                                       f"which {dataset} does not declare", where)

                        for j, (column, _) in enumerate(fields):
                            unknown(column, path, f"mappings[{i}].fields[{j}]")
                        if derive:
                            copies = fields
                            sources = column_sources.get(dataset, {})

                            def source_schemas(source, j):
                                if source in sources:
                                    try:
                                        return [column_schema(sources[source])]
                                    except ValueError as error:
                                        report("SL-SNK-023", path, f"{error}; declare payload_schema for this mapping",
                                               f"mappings[{i}].fields[{j}]", off=False)
                                return []

                        rows.append({"sink": path.stem, "name": name, "dataset": dataset,
                                     "implemented_by": mapping.get("implemented_by"), "fields": sorted(fields)})
                    else:
                        event, major = mapping["event"], mapping.get("major")
                        if type(major) is not int or major < 1:
                            bad_major = any(list(error.path) == ["mappings", i, "major"] or
                                            list(error.path) == ["mappings", i] and
                                            error.message == "'major' is a dependency of 'event'" for error in violations)
                            report("SL-SNK-002", path, f"mappings[{i}] needs major, the event major it maps",
                                   off=False if bad_major else None)
                        if not isinstance(event, str) or type(major) not in (int, type(None)):
                            continue
                        link(path, f"mappings[{i}].event", event, "event")
                        if type(major) is int and major >= 1 and event in majors and major not in majors[event]:
                            report("SL-SNK-003", path, f"mappings[{i}] maps {event} v{major}, which no events/ file declares")
                        require(("event", event, major) not in keys, "SL-SNK-004", path, f"duplicate explicit mapping for {event}")
                        keys.add(("event", event, major))
                        mapped.setdefault(event, set()).add(mapping["name"])
                        _, schema = events.get(event, {}).get(major, (None, None))
                        draft = (event, major) in drafts
                        landing = mapping.get("lands_in")
                        if "lands_in" in mapping:
                            link(path, f"mappings[{i}].lands_in", landing, "dataset")
                        # The columns of the dataset the mapping lands in; None when it names none, or one that is
                        # not declared or whose contract cannot be read, which is reported.
                        landed = facts.get(landing, {}).get("columns") if isinstance(landing, str) else None
                        if "fields" in mapping:
                            copies = listed(path, f"mappings[{i}].fields", mapping["fields"], "source")
                            # A pointer that escapes neither ~0 nor ~1 names nothing.
                            for j, (source, _) in enumerate(copies):
                                if source.startswith("/") and re.search("~(?![01])", source):
                                    report("SL-READ-005", path, "a JSON Pointer writes ~ as ~0 and / as ~1",
                                           f"mappings[{i}].fields[{j}][0]")
                                    copies = []
                        for j, (source, target) in enumerate(copies):
                            at = f"mappings[{i}].fields[{j}]"
                            # An event major whose schema cannot be read or checked is reported there.
                            if schema is None:
                                continue
                            if not schemas_at(schema, segments(source)):
                                report("SL-SNK-015", path, f"copies {quoted(source, 'a property')}, which {event} v{major} "
                                       "does not declare", at)
                            if landed is None:
                                continue
                            if target not in landed:
                                report("SL-SNK-018", path, f"{path.stem} lands {quoted(target, 'the target of this pair')} "
                                       f"in {landing}, which declares no such column", at)
                                continue
                            # A personal property may not land in a column labelled lower; one without a label has
                            # not been assessed, which is never safe.
                            carried, column = strongest(event, major, segments(source)), landed[target]["personalData"]
                            if carried != "none" and (column == UNASSESSED or LABELS.index(column) < LABELS.index(carried)):
                                report("SL-SNK-019", path, f"{path.stem} lands {quoted(source, 'the source of this pair')}, "
                                       f"labelled {carried}, in " + (f"column {target!r}" if plain(target) else "its column") +
                                       f" of {landing}, which " + ("is unassessed, without a personalData label"
                                                                   if column == UNASSESSED else f"is labelled {column}"), at)

                        def source_schemas(source, _):
                            return event_property_schemas(schema, source)

                    # Each copied target has one source. Explicit dataset mappings may transform their fields.
                    taken = {}
                    for j, (source, target) in enumerate(copies):
                        if taken.setdefault(target, source) != source:
                            report("SL-SNK-016", path, "copies a second property to "
                                   f"{quoted(target, 'a target another pair has')}", f"mappings[{i}].fields[{j}]")
                    if "implemented_by" in mapping:
                        link(path, f"mappings[{i}].implemented_by", mapping["implemented_by"], "component")
                    output_file = mapping.get("payload_schema")
                    if not isinstance(output_file, str) or output_file not in payload_live:
                        output_file = None
                    # A mapping whose event major was draft at the merge base may change what it sends freely.
                    if sink_history and not draft:
                        key = str(path), mapping_key(mapping)
                        # Pairs added, dropped or pointed elsewhere change what the destination receives; a mapping
                        # that listed no fields at the merge base only starts to say what it copies.
                        if key in base_fields and base_fields[key] != pairs_of(mapping.get("fields")):
                            report("SL-EVO-009", path, "lists other pairs than at the merge base; a change in what a "
                                   "sink copies requires schema-change-reviewed", f"mappings[{i}].fields")
                        if (derive and copies and key in base_payloads) or (output_file and key in base_derived):
                            report("SL-EVO-007", path, "switches between a derived and an authored payload schema; "
                                   "a payload schema change requires schema-change-reviewed", f"mappings[{i}].payload_schema")
                    if sink_history and output_file and not draft:
                        was = base_payloads.get(key)
                        if was not in (None, output_file):
                            report("SL-EVO-007", path, "names another payload schema than at the merge base; a payload "
                                   "schema change requires schema-change-reviewed", f"mappings[{i}].payload_schema")
                        compared[output_file] = compared.get(output_file, True) and sink_off
                    derived = copied_payload(copies, source_schemas) if derive and copies else None
                    if derived is not None and "dataset" in mapping:
                        errors = list(schema_errors(derived))
                        for at, message in errors:
                            report("SL-SNK-023", path, f"{message} at {at or '/'}; declare payload_schema for this mapping",
                                   f"mappings[{i}].fields", off=False)
                        if errors:
                            derived = None
                    if derived is not None and sink_history and not draft and key in base_derived:
                        location = f"/mappings/{i}/fields"
                        try:
                            old = base_projection(key[1], sorted(base_fields[key]))
                        except Invalid as error:
                            if error.code == "SL-READ-004":
                                report(error.code, error.file, str(error), off=False)
                                old = None
                            else:
                                raise
                        except (OSError, ValueError, OverflowError, yaml.YAMLError, RecursionError):
                            old = None
                        if old is None or any(schema_errors(old)):
                            report("SL-EVO-007", path, "cannot derive the payload schema at the merge base" + needs, location)
                        else:
                            if "event" in mapping:
                                authored = event_review_schema(event, major)
                                derived_for_review = copied_payload(copies, lambda field, _: event_property_schemas(authored, field))
                            else:
                                derived_for_review = derived
                            compare_payloads(old, derived_for_review, path, location)
                    pairs = mapping.get("fixtures", [])
                    if isinstance(pairs, list) and not pairs:
                        if "fixtures" in mapping or "fields" not in mapping:
                            report("SL-SNK-005", path, f"mappings[{i}] lacks a fixture pair", off=False)
                    if not isinstance(pairs, list) or not pairs:
                        continue
                    # The sources some fixture pair of this mapping holds.
                    held, read_pair = set(), False
                    for j, pair in enumerate(pairs):
                        if ("mappings", i, "fixtures", j) in invalid_paths:
                            continue
                        input_file, expected_file = (Path(pair) / name for name in ("input.json", "expected.json"))
                        if not ((root / input_file).is_file() and (root / expected_file).is_file()):
                            report("SL-SNK-005", path, f"mappings[{i}] lacks a fixture pair at {pair}")
                            continue
                        documents = {}
                        for file in (input_file, expected_file):
                            with reading(file):
                                documents[file] = json.loads(read(file))
                        if len(documents) < 2:
                            continue
                        checked_pairs = read_pair = True
                        checked_copies = checked_copies or bool(copies)
                        input_, expected = documents[input_file], documents[expected_file]
                        if "dataset" in mapping:
                            # The input is one row of the dataset.
                            with reading(input_file):
                                for column in as_mapping(input_, "the row"):
                                    unknown(column, input_file)
                        else:
                            payload(schema, input_, input_file, "SL-SNK-006")
                        if output_file:
                            payload(payload_schema(output_file), expected, expected_file, "SL-SNK-006")
                        elif derived is not None:
                            payload(derived, expected, expected_file, "SL-SNK-006")
                        # Each listed field whose source input.json holds, null included, arrives as an equal value.
                        for j, (source, target) in enumerate(copies):
                            value = copied(input_, [source] if "dataset" in mapping else segments(source))
                            if value is ABSENT:
                                continue
                            held.add(source)
                            if not (isinstance(expected, dict) and target in expected and same(value, expected[target])):
                                report("SL-SNK-017", expected_file, f"{quoted(target, 'the target')} is not the value "
                                       f"input.json holds at {quoted(source, 'the source')}, which {path}:mappings[{i}]"
                                       f".fields[{j}] copies unchanged")
                        if profile.get("property_transform") == "identity":
                            # JSON equality: true is not 1; 1 equals 1.0, as JSON Schema's type: integer accepts both.
                            require(same(input_, expected), "SL-SNK-007", pair,
                                    "expected.json differs from input.json under property_transform: identity")
                    for j, (source, _) in enumerate(copies):
                        if read_pair and source not in held:
                            report("SL-SNK-020", path, "no fixture pair of this mapping holds "
                                   f"{quoted(source, 'the source of this pair')} in input.json, so the copy is not checked",
                                   f"mappings[{i}].fields[{j}]", "warning")
            if profile.get("mappings") and profile.get("property_transform") != "identity":
                fixture_note = ("fixture pairs are schema-checked and the fields a mapping lists are checked as copies, nothing else"
                                if checked_copies else "fixture pairs are schema-checked only"
                                if checked_pairs else "no fixture pairs were checked")
                report("SL-SNK-008", path, fixture_note +
                    "; Stringline does not run this sink's adapter", severity="note")
            # An omitted events selects every event, except in a profile whose mappings all read datasets.
            reads_datasets = profile.get("mappings") and all(
                isinstance(mapping, dict) and "dataset" in mapping for mapping in profile["mappings"])
            selected = profile.get("events", [] if reads_datasets else "all")
            if selected != "all":
                if not isinstance(selected, list) or not all(isinstance(target, str) for target in selected):
                    continue
                for i, target in enumerate(selected):
                    link(path, f"events[{i}]", target, "event")
            if not isinstance(profile.get("enabled"), bool):
                continue
            if profile["enabled"]:
                sink_rows += rows
            if selected == [] and not mapped:
                continue  # the profile maps no events, so it names none
            mode, constraints = profile.get("name_transform"), profile.get("constraints", {})
            if not isinstance(mode, str) or not isinstance(constraints, dict):
                continue
            seen = {}
            for event in sorted(events if selected == "all" else set(selected) | mapped.keys()):
                if event not in events:
                    continue
                title = events[event][max(events[event])][0]
                if event in mapped:
                    names = sorted(mapped[event])
                elif mode == "explicit":
                    report("SL-SNK-009", path, f"explicit name required for {event}")
                    continue
                elif not isinstance(title, str):
                    continue  # SL-EVT-003 reports the event's title; there is no name to derive
                elif mode == "snake":
                    names = [title.replace(".", "_")]
                elif mode == "title_case":
                    names = [title.split(".", 1)[1].replace(".", " ").replace("_", " ").title()]
                elif mode.startswith("prefix:"):
                    names = [mode.split(":", 1)[1] + title]
                else:
                    names = [title]
                for name in names:
                    # The names are not printed: a name_transform may hold any text.
                    limit = constraints.get("max_name", len(name))
                    if type(limit) not in (int, float):
                        continue
                    require(len(name) <= limit, "SL-SNK-010", path,
                            f"the name {event} maps to has {len(name)} characters, over max_name {limit}")
                    previous = seen.setdefault(name, event)
                    require(not constraints.get("unique_after_mapping", True) or previous == event, "SL-SNK-011", path,
                            f"sink name collision: {previous} and {event} map to the same name")
    def base_payload_schema(name, needs):
        """Read the comparison schema after validating the current one. Only a schema used exclusively by
        disabled sinks at the base can be repaired under review when that comparison is impossible."""
        reviewed_repair = reviewed and base_payload_off[name]
        try:
            old = merge_base_schema(Path(name), read_base_payload, merges=annotation)
            if old is None or not any(schema_errors(old)):
                return old
        except (Invalid, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError, OverflowError) as error:
            if isinstance(error, Invalid) and error.code == "SL-READ-004":
                report(error.code, error.file, str(error), off=False)
                return None
            if not reviewed_repair:
                raise
        if reviewed_repair:
            report("SL-EVO-007", name, "cannot compare the repaired payload schema with its invalid merge-base schema" + needs)
        return None

    # Without the label, every change in a payload schema fails, breaking or not: a payload schema has no majors to
    # move to. Compare a file once if mappings name it in both revisions. A change the comparison does not report,
    # such as a property a closed object gains, is reported once, unless only annotations changed.
    for name, off in sorted(compared.items()):
        sink_off = off
        if name in sink_history and payload_schema(name) is not None and name in base_payload_off:
            with reading(name):
                # Every annotation beside a $ref merges here, so that adding one is no change of form.
                new = resolved(Path(name), read, root, merges=annotation, documents=schema_documents)
                old = base_payload_schema(name, needs)
                if old is None:
                    continue
                compare_payloads(old, new, name)
    sink_off = False
    for name in sorted(payload_live):
        payload_schema(name)
    for path in visible(root, "sinks/schemas/*.schema.yaml"):
        if str(path) not in payload_live:
            with reading(path):
                if inside_estate(root, path):
                    written_errors(path, schema_document(path))
    # A payload schema a mapping named at the merge base may not disappear either; whether each sink that named it
    # is off now.
    gone = defaultdict(list)
    for (sink, key), name in base_payloads.items():
        if name in sink_history and not (root / Path(name)).is_file() and not (key[0] == "event" and key[1:] in drafts):
            gone[name].append(profiles.get(Path(sink), {}).get("enabled") is False)
    for name, off in sorted(gone.items()):
        report("SL-EVO-007", name, "removed payload schema, which a sink mapping named at the merge base; a payload "
               "schema change requires schema-change-reviewed", off=all(off))

    for id_, paths in definitions.items():
        # Major versions of a canonical event are instances of the same identity.
        if len(paths) > 1 and id_ not in majors:
            report("SL-REF-005", paths[0], f"duplicate definition of {id_}, also in {', '.join(paths[1:])}")
    for id_, page in concept_pages.items():
        definitions[id_].append(page)
    incoming = defaultdict(list)
    for target, file, field, off in edges:
        if target not in definitions:
            report("SL-REF-004", file, f"dangling reference {target}", field, off=off)
        incoming[target].append(f"{file}:{field}")
    index = {id_: {"definitions": paths, "referenced_by": sorted(incoming[id_])}
             for id_, paths in sorted(definitions.items())}
    # A shared file that cannot be read is reported once, not once per event that references it.
    return (list(dict.fromkeys(found)), index, (cedar, groups, users, contract_rows),
            export(settings, definitions, facts, event_facts, sink_rows))


def export(settings, definitions, facts, event_facts, sink_rows):
    """What another repo reads of an estate that checks clean; dumps() writes it the same way every time."""
    return {
        "stringline": settings["stringline"],
        "org": settings["org"],
        "definitions": {id_: {"file": paths[0], **facts[id_]} for id_, paths in definitions.items()
                        if id_ in facts and id_.split(":", 1)[0] in EXPORTED} |
                       {id_: {"majors": {str(major): fact for major, fact in majors.items()}}
                        for id_, majors in event_facts.items()},
        "sinks": sorted(sink_rows, key=lambda row: (row["sink"], row["name"], row["dataset"])),
    }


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
