"""Check dataset contracts."""
from collections import defaultdict
from copy import deepcopy
import re

import yaml

from .checker import CheckContext, ODCS, OWNER, Reporter, UNASSESSED, visible
from .diagnostics import SchemaLoader
from .event_schema import LABELS, lowered, pointer, rule


# A column whose type holds fields the contract does not declare, so no label covers them.
UNDECLARED = "undeclared"


TOKEN = re.compile(r"\s*(`[^`]*`|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[<>(),])")
PUNCTUATION = set("<>(),")
STRUCT = object()  # A struct whose fields its type does not list.


def bigquery_type(text):
    """A BigQuery column type as ("array", element), ("struct", {lowercased field name: type} or STRUCT) or
    ("scalar", name); None when it cannot be read, so the caller fails closed."""
    tokens, end = [], 0
    while end < len(text) and (match := TOKEN.match(text, end)):
        tokens.append(match.group(1).strip("`"))
        end = match.end()
    if text[end:].strip():
        return None

    def parse(i):
        name = tokens[i].upper() if i < len(tokens) else None
        if name is None or name in PUNCTUATION:
            raise ValueError
        if name == "ARRAY":
            if tokens[i + 1:i + 2] != ["<"]:
                raise ValueError
            element, i = parse(i + 2)
            if tokens[i:i + 1] != [">"]:
                raise ValueError
            return ("array", element), i + 1
        if name in ("STRUCT", "RECORD"):
            if tokens[i + 1:i + 2] != ["<"]:
                return ("struct", STRUCT), i + 1
            fields, i = {}, i + 2
            while True:
                field = tokens[i].lower() if i < len(tokens) else None
                if field is None or field in PUNCTUATION:
                    raise ValueError
                kind, i = parse(i + 1)
                # NOT NULL, OPTIONS(...) and the like say nothing about the fields.
                depth = 0
                while i < len(tokens) and (depth or tokens[i] not in ",>"):
                    depth += {"(": 1, ")": -1}.get(tokens[i], 0)
                    i += 1
                fields[field] = kind
                if tokens[i:i + 1] == [">"]:
                    return ("struct", fields), i + 1
                if tokens[i:i + 1] != [","]:
                    raise ValueError
                i += 1
        i += 1
        if tokens[i:i + 1] == ["("]:  # STRING(10), NUMERIC(10, 2)
            while i < len(tokens) and tokens[i] != ")":
                i += 1
            i += 1
        return ("scalar", name), i

    try:
        kind, i = parse(0)
    except (ValueError, IndexError):
        return None
    return kind if i == len(tokens) else None


def field_kind(field, kind=None):
    """The BigQuery type of an ODCS property: its own physicalType, else the type its parent's type gives it (kind),
    else what its logicalType implies. ("unreadable", None) when its physicalType cannot be read."""
    physical = field.get("physicalType")
    if isinstance(physical, str):
        return bigquery_type(physical) or ("unreadable", None)
    if kind is not None:
        return kind
    logical = field.get("logicalType")
    return ("struct", STRUCT) if logical == "object" else ("array", None) if logical == "array" else ("scalar", None)


def repeated(field, kind):
    """Whether field is a repeated record: an ODCS array whose items declare the record's fields."""
    return kind[0] == "struct" and field.get("logicalType") == "array" and isinstance(field.get("items"), dict)


def key_value(kind):
    """Whether kind is an array of key and value structs, which ODCS declares as a map."""
    return (kind[0] == "array" and kind[1] is not None and kind[1][0] == "struct" and kind[1][1] is not STRUCT
            and set(kind[1][1]) == {"key", "value"})


def hides_fields(field, kind):
    """Whether field, of BigQuery type kind (field_kind), holds fields it does not declare, so no label covers them.
    What it declares inside is checked on its own."""
    shape, inner = kind
    if shape == "unreadable":
        return True
    if shape == "struct" and not repeated(field, kind):
        named = {row[key].lower() for row in field.get("properties") or [] if isinstance(row, dict)
                 for key in ("name", "physicalName") if isinstance(row.get(key), str)}
        return not named if inner is STRUCT else not set(inner) <= named
    if shape == "array" and inner is not None and inner[0] != "scalar":
        return not (isinstance(field.get("items"), dict) or (key_value(kind) and isinstance(field.get("map"), dict)))
    return False


def inner_kinds(field, kind):
    """The BigQuery type kind gives each property, the items and the map key and value declared inside field."""
    shape, inner = kind
    if repeated(field, kind):
        return {}, kind, {}
    fields = inner if shape == "struct" and inner is not STRUCT else {}
    if key_value(kind):
        return {}, inner, inner[1]
    return fields, inner if shape == "array" else None, {}


# The contract custom properties that say where its table lives and how it is partitioned.
TABLE_PROPERTIES = ("bigqueryProject", "bigqueryDataset", "partitionField", "requirePartitionFilter")


def check_contracts(ctx: CheckContext, contract_history: set[str]) -> dict:
    reporter = Reporter(ctx)
    root = ctx.root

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
            old = yaml.load(ctx.at_base(path), Loader=SchemaLoader)
        except OSError:
            reporter.report("SL-READ-004", f"{path} (merge-base)", "Git could not read it at the merge base; run the check again")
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

    def label(path, field, at, every=None, kind=None):
        """The personalData label of the ODCS property field at at, or unassessed. The properties declared inside it,
        as an object's properties, an array's items or a map's key and value, are checked too; only a column's own
        label is exported. every collects (at, label) for the property and each one inside it, and (at, UNDECLARED)
        for one whose BigQuery type holds fields it does not declare. kind is the type its parent's type gives it."""
        labels = column_labels(field)
        for k, _ in labels[1:]:
            reporter.report("SL-CON-005", path, "repeats personalData; a property takes one label", f"{at}.customProperties[{k}]")
        for k, value in labels[:1]:
            reporter.require(value in LABELS, "SL-CON-005", path, "personalData must be none, indirect or direct",
                             f"{at}.customProperties[{k}].value")
        own = labels[0][1] if len(labels) == 1 and labels[0][1] in LABELS else UNASSESSED
        kind = field_kind(field, kind)
        if every is not None:
            every.append((at, own))
            if hides_fields(field, kind):
                every.append((at, UNDECLARED))
        fields, item, entries = inner_kinds(field, kind)
        for m, child in mapping_rows(field.get("properties")):
            name = child.get("physicalName", child.get("name"))
            label(path, child, f"{at}.properties[{m}]", every, fields.get(name.lower()) if isinstance(name, str) else None)
        if isinstance(field.get("items"), dict):
            label(path, field["items"], f"{at}.items", every, item)
        if isinstance(field.get("map"), dict):
            for part in ("key", "value"):
                if isinstance(field["map"].get(part), dict):
                    label(path, field["map"][part], f"{at}.map.{part}", every, entries.get(part))
        return own

    def explicit_labels(node, at):
        """(owner, row, label) for every personalData custom property in node, wherever ODCS allows one."""
        if isinstance(node, dict):
            for key, value in node.items():
                here = f"{at}.{key}" if at else str(key)
                if key == "customProperties":
                    for k, row in mapping_rows(value):
                        if row.get("property") == "personalData" and "value" in row:
                            yield at, f"{here}[{k}]", row["value"]
                yield from explicit_labels(value, here)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                yield from explicit_labels(item, f"{at}[{i}]")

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
                        reporter.report("SL-CON-006", path, rule(remaining), pointer(at))
                return True
        if error.validator != "type":
            return False
        if at in (["domain"], ["name"], ["id"], ["schema"]):
            return True  # SL-CON-001 and SL-CON-002 already require the path identity and exactly one table.
        if len(at) == 5 and at[:3] == ["schema", 0, "properties"] and at[4] in ("name", "physicalName"):
            return not reporter.named(path, f"schema[0].properties[{at[3]}].{at[4]}", error.instance)
        if (len(at) == 3 and at[0] == "servers" and at[2] in ("project", "dataset") and
                doc["servers"][at[1]].get("type") == "bigquery"):
            return not reporter.named(path, f"servers[{at[1]}].{at[2]}", error.instance)
        return False

    def table_properties(path, custom):
        """The contract's BigQuery and partition custom properties, as an agent reader reads them."""
        found = {}
        for i, field in custom:
            key = field.get("property")
            if key not in TABLE_PROPERTIES:
                continue
            at = f"customProperties[{i}].value"
            if key in found:
                reporter.report("SL-CON-007", path, f"repeats {key}; a reader takes the first", at)
                continue
            value = field.get("value")
            if key == "requirePartitionFilter":
                if isinstance(value, str) and value.lower() in ("true", "false"):
                    value = value.lower() == "true"
                if not isinstance(value, bool):
                    # Reported once here; the checks that read it treat it as unset.
                    reporter.report("SL-CON-007", path, "requirePartitionFilter must be true or false", at)
                    value = False
            elif not (isinstance(value, str) and value):
                reporter.report("SL-CON-007", path, f"{key} must be a non-empty string", at)
                value = None
            found[key] = value
        return {"project": found.get("bigqueryProject"), "dataset": found.get("bigqueryDataset"),
                "partition": found.get("partitionField"), "require_partition": found.get("requirePartitionFilter", False)}

    addresses, column_sources = {}, {}
    for path in visible(root, "contracts/*/*.odcs.yaml"):
        ns, name = path.parent.name, path.name.removesuffix(".odcs.yaml")
        id_ = f"dataset:{ns}/{name}"
        reporter.define(path, id_)
        with reporter.reading(path):
            if path not in ctx.link_targets and not reporter.inside_estate(path):
                continue
            doc = ctx.load(path, SchemaLoader)
            tables = doc.get("schema") if isinstance(doc, dict) else None
            if isinstance(doc, dict):
                reporter.require((doc.get("domain"), doc.get("name"), doc.get("id")) == (ns, name, id_), "SL-CON-001", path,
                                 f"ODCS domain, name and id must match {id_}")
                reporter.require(isinstance(tables, list) and len(tables) == 1, "SL-CON-002", path,
                                 "expected one ODCS schema object")
            errors = reporter.schema_violations(ODCS, doc, path, "SL-CON-006", lambda error: contract_shape(error, path, doc))
            if errors is None or not isinstance(doc, dict):
                continue
            custom = list(mapping_rows(doc.get("customProperties")))
            if isinstance(tables, list) and len(tables) == 1 and isinstance(tables[0], dict):
                table, columns, matched, sources, every = tables[0], [], {}, {}, []
                previous = base_column_labels(path) if str(path) in contract_history else []
                fields = table.get("properties", [])
                assessments = prior_assessments(fields, previous) if previous and isinstance(fields, list) else {}
                unnamed = not isinstance(fields, list) or not all(isinstance(field, dict) for field in fields)
                for j, field in mapping_rows(fields):
                    at = f"schema[0].properties[{j}]"
                    personal = label(path, field, at, every)
                    # Sinks and code read a column by its physical name; Cedar keeps the name.
                    column_name = field.get("name")
                    match = field.get("physicalName", column_name)
                    if "name" not in field or not (reporter.named(path, f"{at}.name", column_name) and
                                                   reporter.named(path, f"{at}.physicalName", match)):
                        unnamed = True
                        continue
                    before = assessments.get(j, UNASSESSED)
                    if lowered(before, personal):
                        reporter.report("SL-EVO-010", path, f"lowered personalData ({before} -> {personal}) requires "
                                        "schema-change-reviewed", at)
                    elif before in LABELS and personal == UNASSESSED and not column_labels(field):
                        reporter.report("SL-EVO-011", path, f"removed personalData ({before}), which requires "
                                        "schema-change-reviewed", at)
                    columns.append((field["name"], personal))
                    if match in matched:
                        reporter.report("SL-CON-004", path, f"columns {matched[match]['name']!r} and {field['name']!r} share "
                                        f"the match name {match!r}", at)
                    column = {"name": field["name"], "logicalType": field.get("logicalType"),
                              "physicalType": field.get("physicalType"),
                              "required": field.get("required", False), "personalData": personal}
                    matched.setdefault(match, column)
                    sources.setdefault(match, field)
                if not errors and not unnamed:
                    column_sources[id_] = sources
                ctx.contract_rows.append((id_, columns))
                # BigQuery first: other server types have no address yet.
                physical, located, datasets = table.get("physicalName", table.get("name")), set(), set()
                for k, server in mapping_rows(doc.get("servers")):
                    at = f"servers[{k}]"
                    if server.get("type") == "bigquery" and all(isinstance(server.get(key), str) for key in ("project", "dataset")):
                        datasets.add(f"{server['project'].lower()}.{server['dataset']}")
                    if (server.get("type") == "bigquery" and "project" in server and "dataset" in server and
                            ("name" in table or "physicalName" in table) and all([
                            reporter.named(path, f"{at}.project", server["project"]),
                            reporter.named(path, f"{at}.dataset", server["dataset"]),
                            reporter.named(path, "schema[0].physicalName" if "physicalName" in table else "schema[0].name", physical)])):
                        located.add(f"bigquery:{server['project']}.{server['dataset']}.{physical}")
                for address in sorted(located):
                    other = addresses.setdefault(address, id_)
                    reporter.require(other == id_, "SL-CON-003", path, f"address {address} is also declared by {other}")
                owner = next((field.get("value") for _, field in custom if field.get("property") == "owner"), None)
                reporter.exported(path, None, {"owner": owner})
                # A reader reads labels only on columns, so one anywhere else in the contract must not claim more.
                columns_at = {at for at, _ in every}
                declared = [(at, value) for parent, at, value in explicit_labels(doc, "") if parent not in columns_at]
                name = table.get("physicalName") or table.get("name") or doc.get("name")
                ctx.tables[id_] = {"path": path, "table": name if isinstance(name, str) else None, "labels": every,
                                   "declared": declared,
                                   "complete": not unnamed and isinstance(fields, list) and bool(fields),
                                   "servers": datasets,
                                   "columns": {name.lower(): column for name, column in
                                               ((f.get("name"), f) for _, f in mapping_rows(fields)) if isinstance(name, str)},
                                   **table_properties(path, custom)}
                ctx.facts[id_] = {"owner": owner, "status": doc.get("status"), "version": doc.get("version"),
                              "address": sorted(located),
                              # Sinks check no columns against a contract whose columns cannot all be read.
                              "columns": None if unnamed else matched}
            # ODCS makes description optional.
            description = doc.get("description")
            authorities = description.get("authoritativeDefinitions") if isinstance(description, dict) else None
            for i, field in mapping_rows(authorities):
                if field.get("type") == "businessDefinition" and "url" in field:
                    reporter.link(path, f"description.authoritativeDefinitions[{i}].url", field["url"], "concept")
            for i, field in custom:
                key = field.get("property")
                kind = {"owner": OWNER, "sourceEvent": "event", "sourceDataset": "dataset"}.get(key) if isinstance(key, str) else None
                if kind and "value" in field:
                    reporter.link(path, f"customProperties[{i}].value ({key})", field["value"], kind)
    return column_sources
