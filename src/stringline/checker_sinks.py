"""Check sink profiles, mappings and payloads."""
from collections import defaultdict
from functools import cache
import json
import os
import re
from pathlib import Path

import yaml

from . import checker
from .checker import CheckContext, ODCS, Reporter, SINK_PROFILE, UNASSESSED, reference, visible
from .diagnostics import Invalid, SchemaLoader, as_mapping
from .event_schema import (FORMATS, LABELS, annotation, asserted, compatibility, pointer, resolved, same,
                           schemas_at, segments)


# What a field's source lacks in input.json, which is not null.
ABSENT = object()

# What a diagnostic may quote of a field pair or a payload schema: a name in plain characters or a JSON Pointer of such
# names. A field or a key may hold any text, a URL or a sentence, which is never printed.
PLAIN = "[A-Za-z0-9_$][A-Za-z0-9_.$-]{0,63}"
QUOTED = re.compile(f"{PLAIN}|(?:/{PLAIN}){{1,8}}")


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


def check_sinks(ctx: CheckContext, sink_history: set[str], base_links: set[str],
                column_sources: dict, majors: dict[str, set[int]]) -> None:
    reporter = Reporter(ctx)
    root, read, base, reviewed = ctx.root, ctx.read, ctx.base, ctx.reviewed
    payload_schemas = {}
    # Fill this before reading fixtures. A shared file's severity follows all the mappings that name it.
    payload_live = {}
    payload_pattern = re.compile(SINK_PROFILE.schema["properties"]["mappings"]["items"]["properties"]["payload_schema"]["pattern"])

    def payload_schema(name):
        """Check a named payload schema once, even when its fixture pairs cannot be read."""
        if name not in payload_schemas:
            payload_schemas[name] = None
            schema_reporter = Reporter(ctx, off=not payload_live[name])
            path, raw = Path(name), ABSENT
            with schema_reporter.reading(name, schema_file=(root / path).is_file()):
                if schema_reporter.inside_estate(path):
                    raw = ctx.schema_document(path)
            if raw is not ABSENT and not schema_reporter.written_errors(path, raw):
                with schema_reporter.reading(name):
                    reached = []
                    schema = resolved(path, read, root, documents=ctx.schema_documents, visit=lambda *node: reached.append(node))
                    if not schema_reporter.unusable(path, schema, raw, reached):
                        payload_schemas[name] = schema
        return payload_schemas[name]

    # Each profile is read once, and what stops it is an error: a sink that cannot be read names no payload schema,
    # so one that is off could otherwise check a schema they share as warnings alone.
    profiles = {}
    for path in visible(root, "sinks/*.yaml"):
        with reporter.reading(path):
            if not reporter.inside_estate(path):
                continue
            profile = ctx.load(path, SchemaLoader)
            if not isinstance(profile, dict):
                reporter.schema_violations(SINK_PROFILE, profile, path, "SL-SNK-022")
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
            reporter.report("SL-READ-005", file, f"must be a non-empty list of [{first}, target] pairs", at, off=False)
            return []
        fields = list(map(field_pair, fields))
        readable = True
        for j, pair in enumerate(fields):
            if not (isinstance(pair, list) and len(pair) == 2):
                reporter.report("SL-READ-005", file, f"must be a [{first}, target] pair", f"{at}[{j}]", off=False)
                readable = False
            elif not all([reporter.named(file, f"{at}[{j}][{k}]", part, off=False) for k, part in enumerate(pair)]):
                readable = False
            else:
                # The pair is not printed: a field may hold any text.
                if pair in fields[:j]:
                    reporter.report("SL-READ-005", file, f"repeats {at}[{fields.index(pair)}]", f"{at}[{j}]", off=False)
        return fields if readable else []

    # The event majors that sinks copy from, each $ref kept apart from the keywords beside it: merged, a label beside
    # a $ref hides the label of the definition it names.
    apart = {}

    def read_base_payload(path):
        # A missing source and a blob Git failed to read supply different evidence.
        try:
            return ctx.at_base(path)
        except OSError as error:
            if isinstance(error, FileNotFoundError) and str(path) not in sink_history and not checker.git(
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
        return resolved(ctx.event_files[event, major], read, root, merges=annotation, documents=ctx.schema_documents)

    def base_projection(reporter, key, pairs):
        kind, source, selector = key
        if kind == "dataset":
            columns = base_column_sources(source)
            return copied_payload(pairs, lambda field, _: [column_schema(columns[field])] if field in columns else [])
        schema = reporter.merge_base_schema(ctx.event_files[source, selector], read_base_payload, merges=annotation)
        if schema is not None and not any(checker.schema_errors(schema)):
            return copied_payload(pairs, lambda field, _: event_property_schemas(schema, field))
        return None

    needs = "; a payload schema change requires schema-change-reviewed"

    def compare_payloads(reporter, old, new, file, prefix=""):
        changes = list(compatibility(old, new))
        # Check quoted names and raw pointer segments before formatting the diagnostic.
        shown = [change for change in changes if all(map(plain, (*change.names, *change.segments)))]
        for change in shown:
            reporter.report("SL-EVO-007", file, change.message.removesuffix(" requires schema-change-reviewed")
                            .removesuffix(" require schema-change-reviewed") + needs, (prefix + (change.pointer or "")) or None)
        if len(shown) < len(changes) or not changes and not same(asserted(old), asserted(new)):
            reporter.report("SL-EVO-007", file, "changed in more than descriptions and other annotations" + needs, prefix or None)

    def strongest(event, major, names):
        """The strongest x-personal-data label that may apply to the property at names of an event major: its own, that
        of a definition it refers to, and that of any branch of allOf, anyOf or oneOf on the way; none without one."""
        if (event, major) not in apart:
            apart[event, major] = resolved(ctx.event_files[event, major], read, root, merges=lambda key: False, documents=ctx.schema_documents)
        labels = [node.get("x-personal-data") for node in schemas_at(apart[event, major], names, ("allOf", "anyOf", "oneOf"))
                  if isinstance(node, dict)]
        return max((found for found in labels if found in LABELS), key=LABELS.index, default="none")

    # A link under sinks/ is read here as what it leads to and at the merge base as the link itself, so the two
    # cannot be compared: sink profiles, payload schemas and fixtures are files and folders of their own.
    for path in sorted(p for p in [Path("sinks"), *visible(root, "sinks/**/*")] if (root / p).is_symlink()):
        reporter.report("SL-SNK-021", path, "is a symbolic link; put the file or folder itself under sinks/")
    for name in sorted(base_links):
        reporter.report("SL-SNK-021", f"{name} (merge-base)", "was a symbolic link at the merge base; what it led to is not "
                        "compared", severity="note")

    # The payload schema and the fields each mapping named at the merge base, by sink profile and mapping_key(), and
    # the profiles that were off there; a profile YAML cannot read there names none and was not off.
    base_payloads, base_fields, base_derived, was_off = {}, {}, set(), set()
    base_payload_off = {}
    for name in sorted(p for p in sink_history if Path(p).parent == Path("sinks") and p.endswith(".yaml")):
        try:
            old = yaml.load(ctx.at_base(name), Loader=SchemaLoader)
        except OSError:
            reporter.report("SL-READ-004", f"{name} (merge-base)", "Git could not read it at the merge base; run the check again")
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
        violations = None
        with reporter.reading(path):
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
                    reporter.report("SL-SNK-022", path, "needs fields or payload_schema", pointer(at), off=False)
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

            violations = reporter.schema_violations(SINK_PROFILE, profile, path, "SL-SNK-022", sharper)
        if violations is None:
            continue
        sink = Reporter(ctx, off=profile.get("enabled") is False)
        with sink.reading(path):
            # A sink that is off gets every check; enabled: false keeps it out of the export alone.
            if profile.get("sink") != path.stem:
                malformed = any(list(error.path) == ["sink"] or
                                not error.path and error.message == "'sink' is a required property" for error in violations)
                sink.report("SL-SNK-001", path, "sink must match filename", off=False if malformed else None)
            invalid_paths = {tuple(error.path) for error in violations if error.validator in ("pattern", "type")}
            # What a sink changed while it was off was a warning, so turning it on is what a reviewer sees.
            if str(path) in was_off and profile.get("enabled") is True:
                sink.report("SL-EVO-008", path, "was off at the merge base (enabled: false); turning a sink on requires "
                            "schema-change-reviewed", "enabled")
            # The names each mapped event gets; one event may map several majors while they run side by side.
            mapped, keys, rows = {}, set(), []
            checked_pairs = checked_copies = False
            mappings = profile.get("mappings", [])
            if not isinstance(mappings, list):
                continue
            for i, mapping in enumerate(mappings):
                with sink.reading(path, f"mappings[{i}]"):
                    if not isinstance(mapping, dict):
                        continue
                    # The copies to check in fixtures, and whether the source event major was draft at the merge base.
                    copies, draft = [], False
                    derive = "fields" in mapping and "payload_schema" not in mapping
                    if ("event" in mapping) == ("dataset" in mapping):
                        sink.report("SL-SNK-013", path, f"mappings[{i}] needs either event or dataset", off=False)
                        continue
                    if "name" not in mapping or not sink.named(path, f"mappings[{i}].name", mapping["name"], off=False):
                        continue
                    if "dataset" in mapping:
                        if "fields" not in mapping:
                            continue
                        dataset, name, fields = mapping["dataset"], mapping["name"], mapping["fields"]
                        readable = sink.named(path, f"mappings[{i}].dataset", dataset, off=False if not isinstance(dataset, str) else None)
                        if readable:
                            sink.link(path, f"mappings[{i}].dataset", dataset, "dataset")
                        fields = listed(path, f"mappings[{i}].fields", fields, "column")
                        if not fields or not readable:
                            continue
                        sink.require(("dataset", dataset, name) not in keys, "SL-SNK-012", path,
                                     f"duplicate mapping {name!r} for {dataset}")
                        keys.add(("dataset", dataset, name))
                        # None when the dataset is not declared or its contract cannot be read; both are reported.
                        known = ctx.facts.get(dataset, {}).get("columns")

                        def unknown(column, file, where=None):
                            if known is not None and column not in known:
                                sink.report("SL-SNK-014", file, f"{path.stem} mapping {name!r} reads column {column!r}, "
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
                                        sink.report("SL-SNK-023", path, f"{error}; declare payload_schema for this mapping",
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
                            sink.report("SL-SNK-002", path, f"mappings[{i}] needs major, the event major it maps",
                                        off=False if bad_major else None)
                        if not isinstance(event, str) or type(major) not in (int, type(None)):
                            continue
                        sink.link(path, f"mappings[{i}].event", event, "event")
                        if type(major) is int and major >= 1 and event in majors and major not in majors[event]:
                            sink.report("SL-SNK-003", path, f"mappings[{i}] maps {event} v{major}, which no events/ file declares")
                        sink.require(("event", event, major) not in keys, "SL-SNK-004", path, f"duplicate explicit mapping for {event}")
                        keys.add(("event", event, major))
                        mapped.setdefault(event, set()).add(mapping["name"])
                        _, schema = ctx.events.get(event, {}).get(major, (None, None))
                        draft = (event, major) in ctx.drafts
                        landing = mapping.get("lands_in")
                        if "lands_in" in mapping:
                            sink.link(path, f"mappings[{i}].lands_in", landing, "dataset")
                        # The columns of the dataset the mapping lands in; None when it names none, or one that is
                        # not declared or whose contract cannot be read, which is reported.
                        landed = ctx.facts.get(landing, {}).get("columns") if isinstance(landing, str) else None
                        if "fields" in mapping:
                            copies = listed(path, f"mappings[{i}].fields", mapping["fields"], "source")
                            # A pointer that escapes neither ~0 nor ~1 names nothing.
                            for j, (source, _) in enumerate(copies):
                                if source.startswith("/") and re.search("~(?![01])", source):
                                    sink.report("SL-READ-005", path, "a JSON Pointer writes ~ as ~0 and / as ~1",
                                                f"mappings[{i}].fields[{j}][0]")
                                    copies = []
                        for j, (source, target) in enumerate(copies):
                            at = f"mappings[{i}].fields[{j}]"
                            # An event major whose schema cannot be read or checked is reported there.
                            if schema is None:
                                continue
                            if not schemas_at(schema, segments(source)):
                                sink.report("SL-SNK-015", path, f"copies {quoted(source, 'a property')}, which {event} v{major} "
                                            "does not declare", at)
                            if landed is None:
                                continue
                            if target not in landed:
                                sink.report("SL-SNK-018", path, f"{path.stem} lands {quoted(target, 'the target of this pair')} "
                                            f"in {landing}, which declares no such column", at)
                                continue
                            # A personal property may not land in a column labelled lower; one without a label has
                            # not been assessed, which is never safe.
                            carried, column = strongest(event, major, segments(source)), landed[target]["personalData"]
                            if carried != "none" and (column == UNASSESSED or LABELS.index(column) < LABELS.index(carried)):
                                sink.report("SL-SNK-019", path, f"{path.stem} lands {quoted(source, 'the source of this pair')}, "
                                            f"labelled {carried}, in " + (f"column {target!r}" if plain(target) else "its column") +
                                            f" of {landing}, which " + ("is unassessed, without a personalData label"
                                                                   if column == UNASSESSED else f"is labelled {column}"), at)

                        def source_schemas(source, _):
                            return event_property_schemas(schema, source)

                    # Each copied target has one source. Explicit dataset mappings may transform their fields.
                    taken = {}
                    for j, (source, target) in enumerate(copies):
                        if taken.setdefault(target, source) != source:
                            sink.report("SL-SNK-016", path, "copies a second property to "
                                        f"{quoted(target, 'a target another pair has')}", f"mappings[{i}].fields[{j}]")
                    if "implemented_by" in mapping:
                        sink.link(path, f"mappings[{i}].implemented_by", mapping["implemented_by"], "component")
                    output_file = mapping.get("payload_schema")
                    if not isinstance(output_file, str) or output_file not in payload_live:
                        output_file = None
                    # A mapping whose event major was draft at the merge base may change what it sends freely.
                    if sink_history and not draft:
                        key = str(path), mapping_key(mapping)
                        # Pairs added, dropped or pointed elsewhere change what the destination receives; a mapping
                        # that listed no fields at the merge base only starts to say what it copies.
                        if key in base_fields and base_fields[key] != pairs_of(mapping.get("fields")):
                            sink.report("SL-EVO-009", path, "lists other pairs than at the merge base; a change in what a "
                                        "sink copies requires schema-change-reviewed", f"mappings[{i}].fields")
                        if (derive and copies and key in base_payloads) or (output_file and key in base_derived):
                            sink.report("SL-EVO-007", path, "switches between a derived and an authored payload schema; "
                                        "a payload schema change requires schema-change-reviewed", f"mappings[{i}].payload_schema")
                    if sink_history and output_file and not draft:
                        was = base_payloads.get(key)
                        if was not in (None, output_file):
                            sink.report("SL-EVO-007", path, "names another payload schema than at the merge base; a payload "
                                        "schema change requires schema-change-reviewed", f"mappings[{i}].payload_schema")
                        compared[output_file] = compared.get(output_file, True) and sink.off
                    derived = copied_payload(copies, source_schemas) if derive and copies else None
                    if derived is not None and "dataset" in mapping:
                        errors = list(checker.schema_errors(derived))
                        for at, message in errors:
                            sink.report("SL-SNK-023", path, f"{message} at {at or '/'}; declare payload_schema for this mapping",
                                        f"mappings[{i}].fields", off=False)
                        if errors:
                            derived = None
                    if derived is not None and sink_history and not draft and key in base_derived:
                        location = f"/mappings/{i}/fields"
                        try:
                            old = base_projection(sink, key[1], sorted(base_fields[key]))
                        except Invalid as error:
                            if error.code == "SL-READ-004":
                                sink.report(error.code, error.file, str(error), off=False)
                                old = None
                            else:
                                raise
                        except (OSError, ValueError, OverflowError, yaml.YAMLError, RecursionError):
                            old = None
                        if old is None or any(checker.schema_errors(old)):
                            sink.report("SL-EVO-007", path, "cannot derive the payload schema at the merge base" + needs, location)
                        else:
                            if "event" in mapping:
                                authored = event_review_schema(event, major)
                                derived_for_review = copied_payload(copies, lambda field, _: event_property_schemas(authored, field))
                            else:
                                derived_for_review = derived
                            compare_payloads(sink, old, derived_for_review, path, location)
                    pairs = mapping.get("fixtures", [])
                    if isinstance(pairs, list) and not pairs:
                        if "fixtures" in mapping or "fields" not in mapping:
                            sink.report("SL-SNK-005", path, f"mappings[{i}] lacks a fixture pair", off=False)
                    if not isinstance(pairs, list) or not pairs:
                        continue
                    # The sources some fixture pair of this mapping holds.
                    held, read_pair = set(), False
                    for j, pair in enumerate(pairs):
                        if ("mappings", i, "fixtures", j) in invalid_paths:
                            continue
                        input_file, expected_file = (Path(pair) / name for name in ("input.json", "expected.json"))
                        if not ((root / input_file).is_file() and (root / expected_file).is_file()):
                            sink.report("SL-SNK-005", path, f"mappings[{i}] lacks a fixture pair at {pair}")
                            continue
                        documents = {}
                        for file in (input_file, expected_file):
                            with sink.reading(file):
                                documents[file] = json.loads(read(file))
                        if len(documents) < 2:
                            continue
                        checked_pairs = read_pair = True
                        checked_copies = checked_copies or bool(copies)
                        input_, expected = documents[input_file], documents[expected_file]
                        if "dataset" in mapping:
                            # The input is one row of the dataset.
                            with sink.reading(input_file):
                                for column in as_mapping(input_, "the row"):
                                    unknown(column, input_file)
                        else:
                            sink.payload(schema, input_, input_file, "SL-SNK-006")
                        if output_file:
                            sink.payload(payload_schema(output_file), expected, expected_file, "SL-SNK-006")
                        elif derived is not None:
                            sink.payload(derived, expected, expected_file, "SL-SNK-006")
                        # Each listed field whose source input.json holds, null included, arrives as an equal value.
                        for j, (source, target) in enumerate(copies):
                            value = copied(input_, [source] if "dataset" in mapping else segments(source))
                            if value is ABSENT:
                                continue
                            held.add(source)
                            if not (isinstance(expected, dict) and target in expected and same(value, expected[target])):
                                sink.report("SL-SNK-017", expected_file, f"{quoted(target, 'the target')} is not the value "
                                            f"input.json holds at {quoted(source, 'the source')}, which {path}:mappings[{i}]"
                                            f".fields[{j}] copies unchanged")
                        if profile.get("property_transform") == "identity":
                            # JSON equality: true is not 1; 1 equals 1.0, as JSON Schema's type: integer accepts both.
                            sink.require(same(input_, expected), "SL-SNK-007", pair,
                                         "expected.json differs from input.json under property_transform: identity")
                    for j, (source, _) in enumerate(copies):
                        if read_pair and source not in held:
                            sink.report("SL-SNK-020", path, "no fixture pair of this mapping holds "
                                        f"{quoted(source, 'the source of this pair')} in input.json, so the copy is not checked",
                                        f"mappings[{i}].fields[{j}]", "warning")
            if profile.get("mappings") and profile.get("property_transform") != "identity":
                fixture_note = ("fixture pairs are schema-checked and the fields a mapping lists are checked as copies, nothing else"
                                if checked_copies else "fixture pairs are schema-checked only"
                                if checked_pairs else "no fixture pairs were checked")
                sink.report("SL-SNK-008", path, fixture_note +
                    "; Stringline does not run this sink's adapter", severity="note")
            # An omitted events selects every event, except in a profile whose mappings all read datasets.
            reads_datasets = profile.get("mappings") and all(
                isinstance(mapping, dict) and "dataset" in mapping for mapping in profile["mappings"])
            selected = profile.get("events", [] if reads_datasets else "all")
            if selected != "all":
                if not isinstance(selected, list) or not all(isinstance(target, str) for target in selected):
                    continue
                for i, target in enumerate(selected):
                    sink.link(path, f"events[{i}]", target, "event")
            if not isinstance(profile.get("enabled"), bool):
                continue
            if profile["enabled"]:
                ctx.sink_rows += rows
            if selected == [] and not mapped:
                continue  # the profile maps no events, so it names none
            mode, constraints = profile.get("name_transform"), profile.get("constraints", {})
            if not isinstance(mode, str) or not isinstance(constraints, dict):
                continue
            seen = {}
            for event in sorted(ctx.events if selected == "all" else set(selected) | mapped.keys()):
                if event not in ctx.events:
                    continue
                title = ctx.events[event][max(ctx.events[event])][0]
                if event in mapped:
                    names = sorted(mapped[event])
                elif mode == "explicit":
                    sink.report("SL-SNK-009", path, f"explicit name required for {event}")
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
                    sink.require(len(name) <= limit, "SL-SNK-010", path,
                                 f"the name {event} maps to has {len(name)} characters, over max_name {limit}")
                    previous = seen.setdefault(name, event)
                    sink.require(not constraints.get("unique_after_mapping", True) or previous == event, "SL-SNK-011", path,
                                 f"sink name collision: {previous} and {event} map to the same name")

    def base_payload_schema(reporter, name, needs):
        """Read the comparison schema after validating the current one. Only a schema used exclusively by
        disabled sinks at the base can be repaired under review when that comparison is impossible."""
        reviewed_repair = reviewed and base_payload_off[name]
        try:
            old = reporter.merge_base_schema(Path(name), read_base_payload, merges=annotation)
            if old is None or not any(checker.schema_errors(old)):
                return old
        except (Invalid, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError, OverflowError) as error:
            if isinstance(error, Invalid) and error.code == "SL-READ-004":
                reporter.report(error.code, error.file, str(error), off=False)
                return None
            if not reviewed_repair:
                raise
        if reviewed_repair:
            reporter.report("SL-EVO-007", name, "cannot compare the repaired payload schema with its invalid merge-base schema" + needs)
        return None

    # Without the label, every change in a payload schema fails, breaking or not: a payload schema has no majors to
    # move to. Compare a file once if mappings name it in both revisions. A change the comparison does not report,
    # such as a property a closed object gains, is reported once, unless only annotations changed.
    for name, off in sorted(compared.items()):
        comparison = Reporter(ctx, off=off)
        if name in sink_history and payload_schema(name) is not None and name in base_payload_off:
            with comparison.reading(name):
                # Every annotation beside a $ref merges here, so that adding one is no change of form.
                new = resolved(Path(name), read, root, merges=annotation, documents=ctx.schema_documents)
                old = base_payload_schema(comparison, name, needs)
                if old is None:
                    continue
                compare_payloads(comparison, old, new, name)
    for name in sorted(payload_live):
        payload_schema(name)
    for path in visible(root, "sinks/schemas/*.schema.yaml"):
        if str(path) not in payload_live:
            with reporter.reading(path):
                if reporter.inside_estate(path):
                    reporter.written_errors(path, ctx.schema_document(path))
    # A payload schema a mapping named at the merge base may not disappear either; whether each sink that named it
    # is off now.
    gone = defaultdict(list)
    for (sink, key), name in base_payloads.items():
        if name in sink_history and not (root / Path(name)).is_file() and not (key[0] == "event" and key[1:] in ctx.drafts):
            gone[name].append(profiles.get(Path(sink), {}).get("enabled") is False)
    for name, off in sorted(gone.items()):
        reporter.report("SL-EVO-007", name, "removed payload schema, which a sink mapping named at the merge base; a payload "
                        "schema change requires schema-change-reviewed", off=all(off))
