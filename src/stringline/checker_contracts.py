"""Check dataset contracts."""
from collections import defaultdict
from copy import deepcopy
import re

import yaml

from .checker import CheckContext, ODCS, OWNER, Reporter, UNASSESSED, visible
from .diagnostics import SchemaLoader
from .event_schema import LABELS, lowered, pointer, rule


# A BigQuery scalar type written in full, as the reader's strict flat profile reads one: NUMERIC(p[, s]) and
# STRING(n) take parameters; anything after the type, JSON, RANGE, STRUCT and ARRAY are no flat scalar.
FLAT_TYPE = re.compile(r"BOOL|BOOLEAN|INT64|INT|INTEGER|SMALLINT|TINYINT|BYTEINT|BIGINT|FLOAT64|FLOAT|DATE|DATETIME|TIME"
                       r"|TIMESTAMP|GEOGRAPHY|INTERVAL|(NUMERIC|DECIMAL|BIGNUMERIC|BIGDECIMAL)(?: *\( *([0-9]{1,2}) *"
                       r"(?:, *([0-9]{1,2}) *)?\))?|(?:STRING|BYTES)(?: *\( *([1-9][0-9]{0,18}) *\))?")


def flat(field):
    """Whether an ODCS column holds one flat scalar per cell: a flat type in physicalType, or in logicalType when it
    has none, with parameters BigQuery allows, and nothing declared inside it."""
    kind = field.get("physicalType") or field.get("logicalType")
    match = FLAT_TYPE.fullmatch(kind.strip().upper()) if isinstance(kind, str) and kind.isascii() else None
    if match is None or any(key in field for key in ("properties", "items", "map")):
        return False
    decimal, precision, scale, length = match.groups()
    if precision is not None:
        precision, scale = int(precision), int(scale or "0")
        max_scale, max_digits = (9, 29) if decimal in ("NUMERIC", "DECIMAL") else (38, 38)
        if not (scale <= max_scale and max(1, scale) <= precision <= scale + max_digits):
            return False
    return length is None or int(length) <= (1 << 63) - 1


def aliased(fields):
    """The columns an agent reader, which reads a column by its name, would read as another: a physicalName that is not
    the name case aside, or a name another column also has case aside."""
    found, seen = [], set()
    for j, field in enumerate(fields if isinstance(fields, list) else []):
        name = field.get("name") if isinstance(field, dict) else None
        if not isinstance(name, str):
            continue
        physical = field.get("physicalName", name)
        if not isinstance(physical, str) or physical.lower() != name.lower() or name.lower() in seen:
            found.append(f"schema[0].properties[{j}]")
        seen.add(name.lower())
    return found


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

    def label(path, field, at, every=None):
        """The personalData label of the ODCS property field at at, or unassessed. The properties declared inside it,
        as an object's properties, an array's items or a map's key and value, are checked too; only a column's own
        label is exported. every collects (at, label) for the property and each one inside it."""
        labels = column_labels(field)
        for k, _ in labels[1:]:
            reporter.report("SL-CON-005", path, "repeats personalData; a property takes one label", f"{at}.customProperties[{k}]")
        for k, value in labels[:1]:
            reporter.require(value in LABELS, "SL-CON-005", path, "personalData must be none, indirect or direct",
                             f"{at}.customProperties[{k}].value")
        own = labels[0][1] if len(labels) == 1 and labels[0][1] in LABELS else UNASSESSED
        if every is not None:
            every.append((at, own))
        for m, child in mapping_rows(field.get("properties")):
            label(path, child, f"{at}.properties[{m}]", every)
        if isinstance(field.get("items"), dict):
            label(path, field["items"], f"{at}.items", every)
        if isinstance(field.get("map"), dict):
            for part in ("key", "value"):
                if isinstance(field["map"].get(part), dict):
                    label(path, field["map"][part], f"{at}.map.{part}", every)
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
                                   "personal": {name.lower(): personal for name, personal in columns},
                                   "nested": [f"schema[0].properties[{j}]" for j, field in mapping_rows(fields)
                                              if not flat(field)],
                                   "aliased": aliased(fields),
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
