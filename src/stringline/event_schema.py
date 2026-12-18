"""Resolve event schemas, validate payloads against them and compare two versions of a schema."""
import copy
from dataclasses import dataclass
from importlib.resources import files
import json
import os
from pathlib import Path
import posixpath
import re

from jsonschema import Draft7Validator, Draft202012Validator, ValidationError, validators
# jsonschema takes its reference registry from referencing, one of its own dependencies.
from referencing import Registry
import regress
import yaml

from .diagnostics import SchemaLoader, Invalid, reason, yaml_problem

MAPS = ("properties", "patternProperties", "dependentSchemas", "$defs", "dependencies")
SINGLES = ("items", "additionalProperties", "contains", "propertyNames", "not",
           "if", "then", "else", "unevaluatedProperties", "unevaluatedItems", "contentSchema")
ARRAYS = ("allOf", "anyOf", "oneOf", "prefixItems")
MINIMUMS = ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties", "minContains")
MAXIMUMS = ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties", "maxContains")


LABELS = ("none", "indirect", "direct")


def lowered(before, after):
    """Whether two assessed personal-data labels record a downgrade."""
    return before in LABELS and after in LABELS and LABELS.index(after) < LABELS.index(before)


SHARED, SHARED_DIR = Path("events/_shared.schema.yaml"), Path("events/_shared")
# The other ways JSON Schema names or finds a schema; see "JSON Schema subset" in docs/reference.md.
UNSUPPORTED = ("$dynamicRef", "$dynamicAnchor", "$anchor", "$recursiveRef", "definitions")
PLAIN = "[A-Za-z0-9_.-]+"
# A relative path in plain segments, then #/$defs/<name>, or either alone; no escapes, query or absolute path.
REF = re.compile(f"((?:{PLAIN}/)*{PLAIN})?(?:#/\\$defs/({PLAIN}))?")


def shared(target):
    """Whether a schema may reference target besides its own file: not a hidden file, which no check reads."""
    return target == SHARED or (target.parent == SHARED_DIR and target.name.endswith(".schema.yaml")
                                and not target.name.startswith("."))


def stray(path, root):
    """Where path leads through links when that is no shared schema in the estate at root: its path there, or "a file
    outside the estate"; None for a shared schema, and for a missing file or a link loop, which reading reports."""
    try:
        real = Path(os.path.realpath(path, strict=True))
    except OSError:
        return None
    inside = real.relative_to(root) if real.is_relative_to(root) else None
    return None if inside and shared(inside) else inside or "a file outside the estate"


def inert(key):
    """Whether a keyword beside a $ref asserts nothing, so that resolved() merges the two into one schema: an x-
    keyword, such as x-personal-data, or one of four annotations. Exports and the event comparison rest on this set."""
    return str(key).startswith("x-") or key in ("description", "title", "$comment", "examples")


def resolved(path, read, label="", on_disk=True, visit=None, merges=inert, documents=None):
    """Inline the references in the schema at path; label marks the files of another revision in errors, and visit,
    if given, is called with (file, JSON Pointer, schema as written) for each schema object that applies to path's
    instances. Definitions under a shared file's $defs apply only where a reference selects them, so a reference to
    the whole file checks them but does not visit them. merges tells which keywords beside a $ref merge into the
    schema it names, the keyword beside it winning; beside any other keyword the two stand apart, in an allOf.
    documents can hold the parsed files already read by the caller, including the root schema.

    Each file is checked as written, from its own root, so every diagnostic points into its source. A $ref is
    #/$defs/<name> in its own file, or a shared schema by relative path, whole or at #/$defs/<name>; on disk, the
    file that path reaches through links must be a shared schema in the estate too. Any other reference, $id or
    $schema below the root and the keywords in UNSUPPORTED are SL-EVT-012 at their JSON Pointer.
    """
    root = Path(os.path.realpath("."))
    documents = {} if documents is None else documents

    def load(file, source=None, ref=None, at=None):
        """Parse file; a file that a reference names and that cannot be read is reported against the reference."""
        if file in documents:
            return documents[file]
        try:
            text = read(file)
        except (OSError, UnicodeDecodeError) as error:
            if source is None:
                raise
            problem = ("no file" if isinstance(error, FileNotFoundError) else reason(error)
                       if isinstance(error, UnicodeError) else f"cannot read ({reason(error)})")
            raise Invalid(f"$ref {ref}: {problem} at {file}", f"{source}{label}", "SL-EVT-011", at) from None
        try:
            # A schema is JSON, which has no date type.
            documents[file] = yaml.load(text, Loader=SchemaLoader)
            return documents[file]
        except yaml.YAMLError as error:
            raise Invalid(yaml_problem(error), f"{file}{label}", "SL-READ-001") from None

    def follow(schema, file, where, seen, visiting=True):
        """Resolve schema, which stands at the JSON Pointer where in file; visiting is False below an unselected
        shared definition."""
        if isinstance(schema, bool):
            return schema
        if not isinstance(schema, dict):
            raise Invalid("a schema must be a mapping or a boolean", f"{file}{label}", "SL-EVT-002", where or None)
        if visit and visiting:
            visit(file, where, schema)

        def unsupported(form, keyword):
            return Invalid(f"{form} is not supported in Stringline estates; use $defs in this file or events/_shared/",
                           f"{file}{label}", "SL-EVT-012", f"{where}/{keyword}")

        for keyword in UNSUPPORTED:
            if keyword in schema:
                raise unsupported(keyword, keyword)
        for keyword in ("$id", "$schema"):
            if keyword in schema and where:
                raise unsupported(f"{keyword} below the root", keyword)
        raw, at = schema.get("$ref"), f"{where}/$ref"
        if "$ref" in schema:
            match = REF.fullmatch(raw) if isinstance(raw, str) else None
            relative, name = match.groups() if match else (None, None)
            target = Path(posixpath.normpath(file.parent / relative)) if relative else file
            if not (relative or name) or relative and not shared(target):
                raise unsupported(f"$ref {raw}", "$ref")
            landing = relative and on_disk and stray(target, root)
            if landing:
                raise unsupported(f"$ref {raw} through a link to {landing}", "$ref")
        # This schema's own positions first, so each pointer names the source as written.
        output = {key: value for key, value in schema.items() if key != "$ref"}
        # Sorted, so a schema with several problems reports the same one on every run.
        for key in sorted(output.keys() & set(MAPS)):
            if not isinstance(output[key], dict):
                raise Invalid(f"{key} must be a mapping", f"{file}{label}", "SL-EVT-002", f"{where}/{key}")
            # dependencies also maps a property to the names it requires, which are data.
            inside = visiting and not (key == "$defs" and file != path)
            output[key] = {n: v if key == "dependencies" and isinstance(v, list) else
                           follow(v, file, f"{where}/{key}/{escaped(n)}", seen, inside) for n, v in output[key].items()}
        for key in sorted(output.keys() & set(SINGLES)):
            output[key] = follow(output[key], file, f"{where}/{key}", seen, visiting)
        for key in sorted(output.keys() & set(ARRAYS)):
            if not isinstance(output[key], list):
                raise Invalid(f"{key} must be an array", f"{file}{label}", "SL-EVT-002", f"{where}/{key}")
            output[key] = [follow(v, file, f"{where}/{key}/{i}", seen, visiting) for i, v in enumerate(output[key])]
        if "$ref" not in schema:
            return output

        def bad(problem):
            return Invalid(f"$ref {raw}: {problem}", f"{file}{label}", "SL-EVT-011", at)

        key = target, name
        if key in seen:
            raise bad("cyclic schema reference")
        node = load(target, file, raw, at)
        if name:
            try:
                node = node["$defs"][name]
            except (KeyError, TypeError):
                raise bad(f"{target} has nothing at /$defs/{name}") from None
        # The referenced schema is checked where it stands in its own file.
        node = follow(node, target, f"/$defs/{name}" if name else "", seen | {key}, visiting)
        if not name and isinstance(node, dict):
            # They describe the shared file, not the place it is inlined; a nested $schema would switch validators.
            node = {k: v for k, v in node.items() if k not in ("$id", "$schema")}
        if isinstance(node, bool) or not all(merges(key) for key in output):
            output["allOf"] = [node, *output.get("allOf", [])]
        else:
            output = node | output
        return output

    return follow(load(path), path, "", set())


def written(path, read):
    """The schema at path as written, before following references.

    Checked against the metaschema, a $ref is a string, so its errors point into this file alone.
    """
    return yaml.load(read(path), Loader=SchemaLoader)


def escaped(key):
    """key as one JSON Pointer segment."""
    return str(key).replace("~", "~0").replace("/", "~1")


def pointer(path):
    """The JSON Pointer for a sequence of object keys and array indexes."""
    return "".join(f"/{escaped(part)}" for part in path)


def segments(source):
    """The property names a field source walks: those of a JSON Pointer if it starts with /, else the one it names."""
    return [part.replace("~1", "/").replace("~0", "~") for part in source[1:].split("/")] if source.startswith("/") else [source]


def branches(schema, through):
    """schema and, at any depth, the schemas its through keywords list: those that describe the same instance."""
    yield schema
    if isinstance(schema, dict):
        for keyword in through:
            for branch in schema.get(keyword, []):
                yield from branches(branch, through)


def schemas_at(schema, names, through=("allOf",)):
    """The schemas a resolved schema gives the property at names, a path of property names; [] if it declares none.
    A property counts where properties declares it, also inside the through keywords: allOf is where resolved() puts
    a $ref that stands beside other keywords."""
    nodes = list(branches(schema, through))
    for name in names:
        nodes = [found for node in nodes if isinstance(node, dict) and name in node.get("properties", {})
                 for found in branches(node["properties"][name], through)]
    return nodes


def cleaned(schema, root=True):
    """A resolved schema without the root x-event and without examples where a schema stands; values stay as written."""
    if not isinstance(schema, dict):
        return schema
    output = {key: value for key, value in schema.items() if key != "examples" and not (root and key == "x-event")}
    for key in output.keys() & set(MAPS):
        output[key] = {n: v if key == "dependencies" and isinstance(v, list) else cleaned(v, False)
                       for n, v in output[key].items()}
    for key in output.keys() & set(SINGLES):
        output[key] = cleaned(output[key], False)
    for key in output.keys() & set(ARRAYS):
        output[key] = [cleaned(v, False) for v in output[key]]
    return output


ANNOTATIONS = {"$id", "$schema", "$defs", "$comment", "title", "description", "examples",
               "default", "deprecated", "readOnly", "writeOnly"}


def annotation(key):
    """Whether a keyword is an annotation, including x- keywords."""
    return key in ANNOTATIONS or str(key).startswith("x-")


def asserted(schema):
    """A resolved schema without annotations on each schema compatibility() walks.
    A keyword it compares whole stays whole, and so does a boolean schema: true is not {} as written."""
    if not isinstance(schema, dict):
        return schema
    output = {key: value for key, value in schema.items() if not annotation(key)}
    if "properties" in output:
        output["properties"] = {name: asserted(value) for name, value in output["properties"].items()}
    for key in output.keys() & {"items", "additionalProperties"}:
        output[key] = asserted(output[key])
    return output


def enum_key(value):
    """A hashable key for JSON equality: booleans differ from numbers, and 1 equals 1.0."""
    if isinstance(value, dict):
        return (dict, frozenset((key, enum_key(item)) for key, item in value.items()))
    if isinstance(value, list):
        return (list, tuple(enum_key(item) for item in value))
    if isinstance(value, bool):
        return (bool, value)
    return value


def ordered(keys):
    """keys sorted. YAML reads an unquoted key such as on or 1 as another type, which SL-EVT-007 reports; where such
    keys do not compare with the others, strings come first, then the rest by their text."""
    try:
        return sorted(keys)
    except TypeError:
        return sorted(keys, key=lambda key: (not isinstance(key, str), str(key)))


@dataclass(frozen=True)
class SchemaChange:
    """A diagnostic with unescaped pointer segments and the names or keywords quoted in its message."""

    segments: tuple[str, ...]
    message: str
    review: bool
    names: tuple[str, ...]

    @property
    def pointer(self):
        return "".join(f"/{escaped(part)}" for part in self.segments) or None


def compatibility(old, new, at=(), *, loosening=True):
    """Yield changes that break payloads valid under old or need review.

    loosening=False leaves out changes that only accept more or lower x-personal-data and keeps those that may
    reject a value.
    """
    def change(message, *names, review=False):
        if review:
            message += " requires schema-change-reviewed"
        return SchemaChange(at, message, review, tuple(map(str, names)))

    def review(message, *names):
        if loosening:
            yield change(message, *names, review=True)

    before = old.get("x-personal-data", "none") if isinstance(old, dict) else "none"
    after = new.get("x-personal-data", "none") if isinstance(new, dict) else "none"
    if lowered(before, after):
        yield from review(f"lowered x-personal-data ({before} -> {after})", "x-personal-data")

    if old is False:
        if new is not False:
            yield from review("loosened from false")
        return
    if new is True:
        if old is not True and any(not annotation(key) for key in old):
            yield from review("loosened to true")
        return
    if new is False:
        yield change("tightened to false")
        return
    if old is True:
        old = {}
    before, after = old.get("type"), new.get("type")
    if after is not None and before != after:
        types = [set(value if isinstance(value, list) else [value]) for value in (before, after)]
        # A number type also admits integers.
        admitted = types[1] | ({"integer"} if "number" in types[1] else set())
        if before is None or not types[0] <= admitted:
            yield change("changed or narrowed type", "type")
        elif types[0] != types[1]:
            yield from review(f"widened type ({json.dumps(before)} -> {json.dumps(after)})", "type")
    elif after is None and before is not None:
        yield from review("removed type", "type")
    prior, current = old.get("properties", {}), new.get("properties", {})
    required = sorted(set(new.get("required", [])) - set(old.get("required", [])))
    if required:
        yield change(f"new required properties: {', '.join(required)}", *required)
    # A removed property is reported as such below.
    optional = sorted(set(old.get("required", [])) - set(new.get("required", [])) - (prior.keys() - current.keys()))
    if optional:
        yield from review(f"no longer required: {', '.join(optional)}", *optional)
    before, after = old.get("enum"), new.get("enum")
    if after is not None:
        a, b = [{enum_key(v) for v in values or []} for values in (before, after)]
        if before is None or a - b:
            yield change("removed enum values or introduced enum", "enum")
        if before is not None and b - a and loosening:
            yield SchemaChange(at, "added enum values require schema-change-reviewed", True, ("enum",))
    elif before is not None:
        yield from review("removed enum", "enum")
    for key in MINIMUMS + MAXIMUMS:
        # A bound in neither schema changes only with contains, which is compared below.
        if key not in old and key not in new:
            continue
        before, after = bound(old, key), bound(new, key)
        if (key in MINIMUMS and after > before) or (key in MAXIMUMS and after < before):
            yield change(f"tightened {key} ({before} -> {after})", key)
        elif after != before:
            yield from review(f"removed {key}" if key not in new else f"loosened {key} ({before} -> {after})", key)
    for name in ordered(prior.keys() - current.keys()):
        yield change(f"removed property {name}", name)
    for name in ordered(current.keys() - prior.keys()):
        if old.get("additionalProperties", True) is not False:
            yield change(f"property {name} added to an open object", name, review=True)
        elif pattern_rejects(old, new, name):
            # No pattern is quoted: a sink diagnostic may print no text but a plain name.
            yield change(f"property {name} added to a closed object whose patternProperties admitted it",
                         name, "patternProperties", review=True)
    for name in ordered(prior.keys() & current.keys()):
        yield from compatibility(prior[name], current[name], (*at, "properties", str(name)), loosening=loosening)
    for key in ("items", "additionalProperties"):
        if key in old and key not in new and narrows(key, new):
            yield change(f"removed {key}; compatibility is not established", key)
        elif key in old or key in new:
            yield from compatibility(old.get(key, True), new.get(key, True), (*at, key), loosening=loosening)
    checked = set(MINIMUMS + MAXIMUMS) | {"type", "required", "enum", "properties", "items", "additionalProperties"}
    for keyword in ordered((old.keys() | new.keys()) - checked - ANNOTATIONS):
        if str(keyword).startswith("x-"):
            continue
        if keyword not in new and not narrows(keyword, new):
            # format, pattern, const and the other assertions only accept more once removed.
            yield from review(f"removed {keyword}", keyword)
        elif keyword not in new:
            yield change(f"removed {keyword}; compatibility is not established", keyword)
        elif keyword not in old or not same(old[keyword], new[keyword]):
            yield change(f"changed {keyword}; compatibility is not established", keyword)


def pattern_rejects(old, new, name):
    """Whether the property name that new adds to old, a closed object, may reject a value of the key that old's
    patternProperties admitted. They match keys as jsonschema does, so only a string. No payload held the key where no
    pattern matched or one was false. Each pattern that matched applied, so one from which compatibility() finds no
    change suffices. Where new keeps every such pattern as it was, they still apply beside the property: a change that
    only accepts more, or lowers x-personal-data, takes nothing away there."""
    matched = {pattern: admitted for pattern, admitted in old.get("patternProperties", {}).items()
               if isinstance(name, str) and re.search(pattern, name)}
    now = new.get("patternProperties", {})
    kept = all(pattern in now and same(now[pattern], admitted) for pattern, admitted in matched.items())
    for admitted in matched.values():
        changes = list(compatibility(admitted, new["properties"][name], loosening=not kept))
        if admitted is False or not changes:
            return False
    return bool(matched)


def bound(schema, key):
    """The value of a minimum or maximum keyword in schema, with its default when omitted."""
    # Beside contains, an omitted minContains is 1.
    default = 1 if key == "minContains" and "contains" in schema else float("-inf") if key in MINIMUMS else float("inf")
    return schema.get(key, default)


def same(a, b):
    """JSON equality as JSON Schema's const applies it: a boolean is no number and 1 equals 1.0, at any depth."""
    return Draft202012Validator({"const": a}).is_valid(b)


def narrows(keyword, schema):
    """Whether removing keyword can make another keyword of schema apply to more of a payload."""
    siblings = {"prefixItems": ("items",), "patternProperties": ("additionalProperties",)}.get(keyword, ())
    return any(key in schema for key in (*siblings, "unevaluatedItems", "unevaluatedProperties"))


# String patterns are ECMAScript regular expressions, as in check-jsonschema: Python's \w matches é, ECMAScript's does not.
# Object keys keep jsonschema's Python matching, so patternProperties, additionalProperties and
# unevaluatedProperties agree on which keys a pattern matches.
def ecmascript(pattern):
    return regress.Regex(pattern, flags="u")


def pattern_keyword(validator, pattern, instance, schema):
    if validator.is_type(instance, "string") and not ecmascript(pattern).find(instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def regex_errors(schema, where=""):
    """Yield (schema pointer, message) for the patterns in schema that do not compile: strings as ECMAScript, keys as
    Python."""
    if not isinstance(schema, dict):
        return
    if isinstance(schema.get("pattern"), str):
        try:
            ecmascript(schema["pattern"])
        except regress.RegressError as error:
            yield f"{where}/pattern", f"invalid regular expression {schema['pattern']!r}: {error}"
    for keyword in MAPS:
        entries = schema.get(keyword)
        if not isinstance(entries, dict):
            continue
        for name, child in entries.items():
            at = f"{where}/{keyword}/{escaped(name)}"
            if keyword == "patternProperties":
                if not isinstance(name, str):
                    yield f"{where}/patternProperties", "pattern names must be strings; quote YAML scalars"
                else:
                    try:
                        re.compile(name)
                    except (re.error, OverflowError) as error:
                        yield at, f"invalid regular expression {name!r}: {error}"
            yield from regex_errors(child, at)
    for keyword in SINGLES:
        yield from regex_errors(schema.get(keyword), f"{where}/{keyword}")
    for keyword in ARRAYS:
        values = schema.get(keyword)
        if isinstance(values, list):
            for i, child in enumerate(values):
                yield from regex_errors(child, f"{where}/{keyword}/{i}")


def schema_errors(schema, *, declared=False):
    """Yield all metaschema and pattern errors, ordered by JSON Pointer."""
    problems = []
    dialect = Draft202012Validator
    if declared and isinstance(schema, dict) and isinstance(schema.get("$schema"), str):
        dialect = validators.validator_for(schema, default=None)
        if dialect is None:
            yield "/$schema", "unknown JSON Schema metaschema"
            return
    # Stringline's resolver and compatibility checks use the 2020-12 subset. Check that shape as well when the schema
    # declares another draft, before handing it to the resolver.
    try:
        for version in dict.fromkeys((dialect, Draft202012Validator)):
            meta = validators.validator_for(version.META_SCHEMA)
            for error in meta(version.META_SCHEMA, registry=Registry()).iter_errors(schema):
                at = pointer(error.absolute_path)
                message = ("a schema must be a mapping or a boolean" if not at and not isinstance(schema, (dict, bool))
                           else f"invalid schema: {error.message}")
                problems.append((at, message))
        problems.extend(regex_errors(schema))
    except RecursionError:
        problems.append(("", "cannot validate a recursive or deeply nested schema"))
    yield from sorted(set(problems))


def regex_format(instance):
    if isinstance(instance, str):
        ecmascript(instance)
    return True


Validator = validators.extend(Draft202012Validator, {"pattern": pattern_keyword})
FORMATS = copy.deepcopy(Draft202012Validator.FORMAT_CHECKER)
FORMATS.checks("regex", raises=regress.RegressError)(regex_format)


def rule(error):
    """The rule a payload breaks, in words of the schema alone: a payload may hold personal data, so no value is printed.

    Property names are printed, as they are in JSON paths.
    """
    keyword, value = error.validator, error.validator_value
    if keyword in ("required", "dependentRequired") or keyword in ("additionalProperties", "unevaluatedProperties") \
            and value is False:
        return error.message
    if keyword is None:  # the schema false
        return "fails the schema false"
    if keyword in MAPS + SINGLES + ARRAYS:
        return f"fails {keyword}"
    return f"fails {keyword}: {json.dumps(value, ensure_ascii=False, default=str)}"


CLOUDEVENT = Draft7Validator(json.loads((files("stringline") / "data/vendor/cloudevents.json").read_text()),
                             format_checker=Draft7Validator.FORMAT_CHECKER)


def envelope(event):
    """(JSON path, rule) for each way a CloudEvent breaks the vendored CloudEvents schema; no value is printed."""
    problems = [(error.json_path, f"fails not: {error.validator_value['description']}" if error.validator == "not"
             else rule(error)) for error in CLOUDEVENT.iter_errors(event)]
    # The upstream schema accepts any nonempty version string; this estate pins CloudEvents 1.0.
    version = event.get("specversion")
    if isinstance(version, str) and version and version != "1.0":
        problems.append(("$.specversion", 'requires CloudEvents specversion "1.0"'))
    return problems


def validate(schema, payload):
    """(JSON path, rule) for each way payload fails schema, which resolved() has left without references."""
    # An empty registry leaves jsonschema its metaschemas and fetches nothing.
    return [(error.json_path, rule(error))
            for error in Validator(schema, format_checker=FORMATS, registry=Registry()).iter_errors(payload)]
