"""Check the serving ceiling and the metric keys an agent reader runs."""
from datetime import date
from difflib import get_close_matches
from pathlib import Path
import re

import yaml

from .checker import CheckContext, Reporter, UNASSESSED, manifest
from .diagnostics import SchemaLoader
from .event_schema import LABELS


# A BigQuery dataset: project (optionally domain-scoped) and dataset.
# A domain such as example.com: labels of letters, digits and inner hyphens.
DOMAIN = r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]*[a-z0-9])?:"
DATASET = re.compile(rf"(?:{DOMAIN})?[a-z][a-z0-9-]{{4,28}}[a-z0-9]\.[A-Za-z0-9_]{{1,1024}}")
SETTINGS = Path("stringline.yaml")
# The table names an agent reader runs a metric against: plain names, no wildcard or metadata table.
PROJECT = re.compile(r"[A-Za-z0-9_]{1,1024}|[a-z][a-z0-9-]{4,28}[a-z0-9]")
NAME = re.compile(r"[A-Za-z0-9_]{1,1024}")
# The types an agent reader filters or splits a metric by, as BigQuery and ODCS name them.
# STRING, INT64, BOOL and DATE with the other names BigQuery takes for them.
DIMENSION_TYPE = re.compile(r"STRING( *\( *[1-9]\d* *\))?|INT64|INT|INTEGER|SMALLINT|BIGINT|TINYINT|BYTEINT|BOOL|BOOLEAN|DATE",
                            re.IGNORECASE | re.ASCII)
# The types of a column that can be no number, and of one that can be no condition.
NO_NUMBER = re.compile(r"(STRING|BYTES)\b.*|BOOL|BOOLEAN", re.IGNORECASE | re.ASCII)
NO_CONDITION = re.compile(r"(STRING|BYTES|NUMERIC|DECIMAL|BIGNUMERIC|BIGDECIMAL)\b.*|INT64|INT|INTEGER|SMALLINT|BIGINT|TINYINT"
                          r"|BYTEINT|FLOAT64|FLOAT|NUMBER|DATE|DATETIME|TIME|TIMESTAMP", re.IGNORECASE | re.ASCII)
DOMAIN_PROJECT = re.compile(rf"{DOMAIN}[a-z][a-z0-9-]{{4,28}}[a-z0-9]", re.IGNORECASE)


def first_difference(ours, theirs, at="the document"):
    """Where a YAML 1.1 reader's value differs from Stringline's YAML 1.2 one, or None. A date the reader reads as a
    date is the same value."""
    if isinstance(theirs, date) and isinstance(ours, str):
        return None
    if isinstance(ours, dict) and isinstance(theirs, dict):
        if list(ours) != list(theirs):
            return at
        return next((found for key in ours if (found := first_difference(ours[key], theirs[key], f"{at}.{key}"
                                                                         if at != "the document" else str(key)))), None)
    if isinstance(ours, list) and isinstance(theirs, list):
        if len(ours) != len(theirs):
            return at
        return next((found for i, (a, b) in enumerate(zip(ours, theirs)) if (found := first_difference(a, b, f"{at}[{i}]"))),
                    None)
    return None if type(ours) is type(theirs) and ours == theirs else at


def serving_settings(settings):
    """(ceiling, datasets) from stringline.yaml's serving, None when absent, or why it is invalid as a string."""
    if not isinstance(settings, dict) or "serving" not in settings:
        return None
    value = settings["serving"]
    if not isinstance(value, dict) or set(value) != {"maxPersonalData", "datasets"}:
        return "needs exactly maxPersonalData and datasets"
    ceiling, datasets = value["maxPersonalData"], value["datasets"]
    if ceiling not in LABELS:
        return "maxPersonalData must be none, indirect or direct"
    if not (isinstance(datasets, list) and datasets and all(isinstance(d, str) and DATASET.fullmatch(d) for d in datasets)
            and len(set(datasets)) == len(datasets)):
        return "datasets must list distinct BigQuery datasets as project.dataset"
    return ceiling, set(datasets)


def strict_bool(value):
    """A YAML Boolean or true/false in any case, as an agent reader takes it; None for anything else."""
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    return value if isinstance(value, bool) else None


def check_serving(ctx: CheckContext, settings: dict) -> None:
    reporter = Reporter(ctx)
    tables = ctx.tables
    serving = serving_settings(settings)
    if isinstance(serving, str):
        reporter.report("SL-MAN-011", SETTINGS, serving, "serving")
        serving = None

    if ctx.base:
        try:
            before, _ = manifest(ctx.at_base(SETTINGS), any_release=True)
        except FileNotFoundError:
            before = None
        old = serving_settings(before)
        if isinstance(old, tuple):
            ceiling, datasets = serving or ("direct", set())
            for dataset in sorted(old[1] - datasets):
                reporter.report("SL-EVO-014", SETTINGS, f"stopped serving {dataset}, which requires schema-change-reviewed",
                                "serving.datasets")
            if datasets and LABELS.index(ceiling) > LABELS.index(old[0]):
                reporter.report("SL-EVO-014", SETTINGS, f"raised maxPersonalData ({old[0]} -> {ceiling}), which requires "
                                "schema-change-reviewed", "serving.maxPersonalData")

    if serving is not None:
        # An agent reader loads every match below these folders, hidden or nested, following a linked layer folder but
        # no linked folder inside it, and fails on a dangling link. The checks read the files in ctx.texts, so each
        # side must hold exactly the other's files.
        for layer, pattern, layout in (("contracts", "*.odcs.yaml", "contracts/*/*.odcs.yaml"),
                                       ("semantic", "*.ossie.yaml", "semantic/*.ossie.yaml")):
            checked = {path for path in ctx.texts if path.match(layout)}
            folder = ctx.root / layer
            loaded = {found.relative_to(ctx.root) for found in folder.rglob(pattern)} if folder.is_dir() else set()
            for path in sorted(loaded - checked):
                reporter.report("SL-SRV-001", path, f"an agent reader loads this file, but Stringline checks only "
                                f"{layout}; move it there or out of {layer}/")
            for path in sorted(checked - loaded):
                reporter.report("SL-SRV-001", path, "an agent reader skips this file, as it reads no linked folder; "
                                "move the file into the estate")
            # A reader parses YAML 1.1, where an unquoted no is false and 010 is eight.
            for path in sorted(checked):
                text = ctx.texts[path]
                try:
                    ours = yaml.load(text, Loader=SchemaLoader)
                except (yaml.YAMLError, ValueError, RecursionError):
                    continue
                try:
                    differs = first_difference(ours, yaml.safe_load(text))
                except RecursionError:
                    reporter.report("SL-SRV-001", path, "an agent reader cannot read this file, which nests too deeply or "
                                    "holds an alias to itself; remove the cycle or flatten it")
                    continue
                except (yaml.YAMLError, ValueError) as error:
                    mark = getattr(error, "problem_mark", None)
                    where = f" at line {mark.line + 1}" if mark else ""
                    reporter.report("SL-SRV-001", path, f"an agent reader cannot parse this file as YAML 1.1{where}; "
                                    "quote the value")
                    continue
                if differs:
                    reporter.report("SL-SRV-001", path, "an agent reader parses this value as YAML 1.1, which reads it "
                                    "differently; quote it", differs)

    if serving is not None:
        for path, at in ctx.reader_unreadable:
            reporter.report("SL-SRV-001", path, "an agent reader reads only the mapping form here; write it as a "
                            "mapping", at)

    # Where a reader finds each table: an Ossie identifier wins, then bigqueryProject and bigqueryDataset. BigQuery
    # project IDs are lowercase, so a reader lowercases the project and keeps the dataset and table as spelled.
    located, spelled = {}, {}
    for id_, table in tables.items():
        project = table["project"].lower() if table["project"] else None
        sources = sorted(".".join(parts) for parts in ctx.ossie_sources.get(id_, ()))
        if not sources and project and table["dataset"] and isinstance(table["table"], str):
            sources = [f"{table['project']}.{table['dataset']}.{table['table']}"]
        if sources:
            spelled[id_] = sources[0]
        for name in sources:
            head, rest = name.rsplit(".", 2)[0], name.rsplit(".", 2)[1:]
            located.setdefault(".".join((head.lower(), *rest)), set()).add(id_)

        columns, path = table["columns"], table["path"]
        partition = table["partition"]
        if partition and partition.lower() not in columns:
            reporter.report("SL-CON-007", path, f"partitionField {partition!r} is not a column of this contract",
                            "customProperties")
        if table["require_partition"] and not partition:
            reporter.report("SL-CON-007", path, "requirePartitionFilter needs partitionField", "customProperties")

        if serving is None:
            continue
        ceiling, datasets = serving
        ossie = {f"{parts[0].lower()}.{parts[1]}" for parts in ctx.ossie_sources.get(id_, ())}
        declared = ossie | table["servers"]
        if project and table["dataset"]:
            declared.add(f"{project}.{table['dataset']}")
        served = sorted(declared & datasets)
        if table["dataset"] and not project:
            served += sorted(d for d in datasets if d.rsplit(".", 1)[1] == table["dataset"])
        if not ossie and not table["dataset"]:
            reporter.report("SL-SRV-001", path, "declare bigqueryProject and bigqueryDataset, or an Ossie source identifier: "
                            "without them a reader places this table in its own default dataset, which may be served",
                            "customProperties")
        if not served:
            continue
        for at, label in table["declared"]:
            if label not in LABELS:
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: personalData must be none, indirect or "
                                "direct", at)
            elif LABELS.index(label) > LABELS.index(ceiling):
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: personalData {label} is above the serving "
                                f"ceiling {ceiling}", at)
        if not table["complete"]:
            reporter.report("SL-SRV-002", path, f"served from {served[0]}, but its columns are not all declared and named, "
                            "so a reader could serve one no label covers")
        # The reader's strict flat profile serves one scalar per cell, so a nested column hides fields no label covers.
        for at in table["aliased"]:
            reporter.report("SL-SRV-002", path, f"served from {served[0]}: an agent reader reads a column by its name, "
                            "so name it as its physicalName and as no other column, case aside", at)
        for at in table["nested"]:
            reporter.report("SL-SRV-002", path, f"served from {served[0]}: holds no single flat scalar type, which an "
                            "agent reader serves only; publish nested data as a flat view", at)
        for at, label in table["labels"]:
            if label == UNASSESSED:
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: needs a personalData label at or below "
                                f"{ceiling}", at)
            elif LABELS.index(label) > LABELS.index(ceiling):
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: personalData {label} is above the serving "
                                f"ceiling {ceiling}", at)

    def find(name):
        """The contracts a reader resolves the three-part table name to: its physical name exactly, the project
        lowercased, then the same name case aside."""
        # A domain-scoped project such as example.com:acme-prod holds dots of its own.
        parts = name.strip().strip("`").rsplit(".", 2)
        if len(parts) != 3 or not all(parts) or (("." in parts[0] or ":" in parts[0]) and not DOMAIN_PROJECT.fullmatch(parts[0])):
            return []
        exact = ".".join((parts[0].lower(), *parts[1:]))
        if exact in located:
            return sorted(located[exact])
        return sorted({id_ for key, ids in located.items() if key.lower() == exact.lower() for id_ in ids})

    if serving is not None:
        # BigQuery table names are case-sensitive, but a reader refuses two tables that differ only in case.
        folded = {}
        for key, ids in located.items():
            folded.setdefault(key.lower(), {}).update(dict.fromkeys(ids, key))
        # A table placed by dataset alone lives in the reader's default project, which may be any project here.
        for id_, table in tables.items():
            if table["dataset"] and not table["project"] and id_ not in spelled and isinstance(table["table"], str):
                key = f"{table['dataset']}.{table['table']}"
                group = folded.setdefault(f"(default project).{key.lower()}", {})
                group[id_] = key
                for other, ids in located.items():
                    if ".".join(other.rsplit(".", 2)[1:]).lower() == key.lower():
                        group.update(dict.fromkeys(ids, other))
        # Two contracts for one table, case aside, make a reader refuse the table or keep only one of them.
        for keys in folded.values():
            for id_ in sorted(keys) if len(keys) > 1 else ():
                others = ", ".join(f"{other} ({keys[other]})" for other in sorted(keys) if other != id_)
                reporter.report("SL-SRV-001", tables[id_]["path"], f"its table {keys[id_]} may be the table of {others}, "
                                "case aside; give each contract its own table")

    # A reader runs an executable metric by its exact name, so no other metric may share its name or ID.
    names = [{str(node.get("name")).lower(), f"metric:{path.name.removesuffix('.ossie.yaml')}/{node.get('name')}".lower()}
             for path, _, node, _ in ctx.metric_nodes]

    dimensioned = set()  # The tables whose dimensions are checked, each once however many metrics read it.
    # The keys a reader takes from every nonportable extension of a top-level metric, whatever its vendor.
    keys = ("source_tables", "executable", "date_field")
    for index, (path, where, node, identifiers) in enumerate(ctx.metric_nodes):
        named, executable, date_field = [], False, None
        extensions = node.get("nonportable_extensions", [])
        present = {key for ext in extensions if isinstance(ext.get("data"), dict) for key in keys if key in ext["data"]}
        for j, extension in enumerate(extensions):
            data = extension.get("data")
            if not isinstance(data, dict):
                continue
            at = f"{where}.nonportable_extensions[{j}].data"
            # A lone lookalike may be the vendor's own key. A reader key beside it makes this an error.
            for key in data:
                if isinstance(key, str) and key not in keys:
                    near = get_close_matches(key.lower(), keys, n=1, cutoff=0.9)
                    if near and near[0] not in present:
                        reporter.report("SL-SEM-006", path, f"a reader ignores {key}; did you mean {near[0]}?",
                                        f"{at}.{key}", severity="error" if present.intersection(data) else "warning")
            if "source_tables" in data:
                listed = data["source_tables"]
                if isinstance(listed, list) and all(isinstance(name, str) and name for name in listed):
                    named += listed
                else:
                    reporter.report("SL-SEM-003", path, "source_tables must list table names", f"{at}.source_tables")
            if "executable" in data:
                executable = strict_bool(data["executable"])
                if executable is None:
                    reporter.report("SL-SEM-003", path, "executable must be true or false", f"{at}.executable")
            if "date_field" in data:
                date_field = data["date_field"]
                if not (isinstance(date_field, str) and date_field):
                    reporter.report("SL-SEM-003", path, "date_field must name a column", f"{at}.date_field")
                    date_field = None
        for name in named:
            if not find(name):
                reporter.report("SL-SEM-003", path, f"source table {name} is no contract's table; name it "
                                "project.dataset.table as its Ossie identifier or bigqueryProject and bigqueryDataset "
                                "place it", f"{where}.nonportable_extensions")
        parsed = None
        if executable:
            description = node.get("description")
            reporter.require(isinstance(description, str) and description.strip(), "SL-SEM-007", path,
                             f"executable metric {node.get('name')} needs a non-blank description", f"{where}.description")
            expression = node.get("expression")
            try:
                # Imported here, so an estate without an executable metric never loads the SQL parser.
                from .metric_sql import parse_metric
                parsed = parse_metric(expression.get("sql") if isinstance(expression, dict) else expression)
                if parsed.zero_divisor:
                    reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')} divides by literal zero",
                                    f"{where}.expression")
            except ValueError as error:
                reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')}: {error}", f"{where}.expression")
        if not (executable or date_field):
            continue
        sources = named or identifiers
        if not sources:
            reporter.report("SL-SEM-003", path, f"date_field {date_field} has no source table to check it against; list "
                            "source_tables or give the model's datasets three-part identifiers", f"{where}.nonportable_extensions")
            continue
        if executable and len(sources) != 1:
            reporter.report("SL-SEM-003", path, f"an executable metric reads exactly one source table, not {len(sources)}",
                            f"{where}.nonportable_extensions")
            continue
        if executable and not date_field:
            reporter.report("SL-SEM-003", path, "an executable metric needs date_field", f"{where}.nonportable_extensions")
            continue
        if executable and any(i != index and other & names[index] for i, other in enumerate(names)):
            reporter.report("SL-SEM-003", path, f"executable metric {node.get('name')} shares its name or ID with another "
                            "metric, case aside; a reader runs it by that name", f"{where}.name")
        for id_ in find(sources[0]) if executable else ():
            # The reader checks the table as its contract spells it, and runs it only inside its allowed datasets.
            project, dataset, table_name = spelled[id_].rsplit(".", 2)
            if not (PROJECT.fullmatch(project) and all(NAME.fullmatch(part) and not part.upper().startswith(
                    ("INFORMATION_SCHEMA", "__TABLES")) for part in (dataset, table_name))):
                reporter.report("SL-SEM-003", path, f"an executable metric reads a plain BigQuery table, not {spelled[id_]}",
                                f"{where}.nonportable_extensions")
            if serving is not None and f"{project.lower()}.{dataset}" not in serving[1]:
                reporter.report("SL-SEM-003", path, f"executable metric source {spelled[id_]} is outside serving.datasets",
                                f"{where}.nonportable_extensions")
            columns, personal = tables[id_]["columns"], tables[id_]["personal"]
            # Where two contracts place one table, a reader picks one; with serving set, SL-SRV-001 reports them.
            if len(find(sources[0])) > 1:
                continue
            read = sorted(parsed.columns) if parsed else []
            for name in read:
                column = columns.get(name)
                if column is None:
                    reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')} reads {name}, which is not a "
                                    f"column of {id_}", f"{where}.expression")
                elif str(column.get("physicalName", column.get("name"))).lower() != name:
                    reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')} reads {name}, whose "
                                    f"physicalName in {id_} is {column.get('physicalName')}; a reader queries the name, so "
                                    "they must match", f"{where}.expression")
                kind = str(column.get("physicalType") or column.get("logicalType")).strip() if column else ""
                for used, wrong, what in ((parsed.numbers, NO_NUMBER, "a number"), (parsed.conditions, NO_CONDITION, "a condition")):
                    if name in used and wrong.fullmatch(kind):
                        reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')} uses {name} as {what}, but "
                                        f"it is {kind} in {id_}", f"{where}.expression")
            # With serving set, SL-SRV-002 already reports each unlabelled column of a served table.
            for name in dict.fromkeys([*read, date_field.lower()]) if serving is None else ():
                if name in columns and personal.get(name) == UNASSESSED:
                    reporter.report("SL-SEM-004", path, f"executable metric {node.get('name')} reads {name}, which has no "
                                    f"personalData label in {id_}; a reader serves no unlabelled column", f"{where}.expression")
            for name, column in columns.items() if id_ not in dimensioned else ():
                if column.get("semanticType") != "dimension":
                    continue
                kind = str(column.get("physicalType") or column.get("logicalType"))
                why = (f"its type is {kind}, not STRING, INT64, BOOL or DATE" if
                       not DIMENSION_TYPE.fullmatch(kind.strip()) else
                       f"its personalData is {personal.get(name)}, not none" if personal.get(name) != LABELS[0] else None)
                if why:
                    reporter.report("SL-SEM-005", tables[id_]["path"], f"dimension {column['name']} cannot filter or split a "
                                    f"metric: {why}", "schema[0].properties", severity="warning")
            dimensioned.add(id_)
        for name in sources:
            if not find(name) and not named:
                reporter.report("SL-SEM-003", path, f"source table {name}, from the model's Ossie identifiers, is no "
                                "contract's table", f"{where}.nonportable_extensions")
            for id_ in find(name):
                table = tables[id_]
                column = table["columns"].get(date_field.lower())
                kind = column.get("physicalType") or column.get("logicalType") if column else None
                if column is None:
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} is not a column of {id_}",
                                    f"{where}.nonportable_extensions")
                elif str(column.get("physicalName", column.get("name"))).lower() != date_field.lower():
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} of {id_} has physicalName "
                                    f"{column.get('physicalName')}; a reader filters on the name, so they must match",
                                    f"{where}.nonportable_extensions")
                elif not (isinstance(kind, str) and kind.strip().upper() == "DATE"):
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} of {id_} is {kind or 'untyped'}, not DATE",
                                    f"{where}.nonportable_extensions")
                elif table["require_partition"] and (table["partition"] or "").lower() != date_field.lower():
                    reporter.report("SL-SEM-003", path, f"{id_} requires a partition filter on "
                                    f"{table['partition'] or 'an undeclared column'}, not date_field {date_field}",
                                    f"{where}.nonportable_extensions")
