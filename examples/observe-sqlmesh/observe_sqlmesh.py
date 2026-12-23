"""Keep a SQLMesh project and a Stringline estate in step.

Run it from the estate root, in the SQLMesh project's own environment:

    python observe_sqlmesh.py [--check] [--served-only] [--domain NS] path/to/sqlmesh/project

Without --check it writes observed/sqlmesh.json and creates a contract for each model that has none. With --check it
writes nothing. Either way it fails on any difference between a model and its contract: columns, types, descriptions,
required columns, primary key and partition filter. It fails on a served contract no model builds, and on a served column unless its lineage shows that it
reads only source columns labelled none or indirect. A lineageWaiver with a reason accepts the rest. --served-only
compares only the served models with their contracts: no lineage and no snapshot. See
examples/observe-sqlmesh/README.md in Stringline.
"""
import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from ruamel.yaml import YAML
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlmesh import Context
from sqlmesh.core.constants import DEFAULT_SCHEMA
from sqlmesh.core.config import Config, DuckDBConnectionConfig
from sqlmesh.core.config.loader import load_configs
from sqlmesh.core.dialect import MacroDef, normalize_model_name
from sqlmesh.core.lineage import lineage
from sqlmesh.core.macros import RuntimeStage

SNAPSHOT = Path("observed/sqlmesh.json")
DIALECT = "bigquery"
LABELS = ("none", "indirect", "direct")
NAMESPACE, NAME = re.compile(r"[a-z][a-z0-9]{0,30}"), re.compile(r"[a-z][a-z0-9_]{0,62}")
PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
YAML11_WORDS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null"}
# The kinds whose table holds what their query selects and nothing else, managed SCD columns aside.
KINDS = {"VIEW", "FULL", "EMBEDDED", "INCREMENTAL_BY_TIME_RANGE", "INCREMENTAL_BY_UNIQUE_KEY",
         "INCREMENTAL_BY_PARTITION", "INCREMENTAL_UNMANAGED", "SCD_TYPE_2_BY_TIME", "SCD_TYPE_2_BY_COLUMN"}
# The functions of no argument that return nothing a table holds: the date and time, random numbers and IDs, pi, and
# an empty array, struct or JSON object.
NOTHING = (exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTime, exp.CurrentTimestamp, exp.Rand, exp.Uuid, exp.Pi,
           exp.Array, exp.Struct, exp.JSONObject)
# Lineage reads a query rendered for 1970 while loading. One that renders differently for these runs, literals aside,
# selects by run date, stage or whether its table exists yet.
RUNS = [dict(zip(("start", "end", "execution_time", "runtime_stage", "snapshot_table_exists"), run)) for run in (
    ("2000-01-01", "2000-01-01", "2000-01-01", RuntimeStage.EVALUATING, False),
    ("2100-01-01", "2100-01-31", "2100-02-01", RuntimeStage.EVALUATING, True),
    ("2100-01-01", "2100-01-01", "2100-01-01", RuntimeStage.CREATING, False))]
REWRITE = "rewrite the SQL so lineage can follow it"


def scalar(value):
    """A YAML flow scalar that YAML 1.1 and 1.2 readers both read as this string."""
    plain = PLAIN.fullmatch(value) and value.lower() not in YAML11_WORDS
    return value if plain else json.dumps(value, ensure_ascii=False)


def load(project, gateway, cache):
    """The project's models, loaded with every gateway's warehouse replaced by an empty in-memory one."""
    configs = load_configs(None, Config, [project])
    for path, config in configs.items():
        gateways = config.gateways if isinstance(config.gateways, dict) else {"": config.gateways}
        offline = {}
        for name, settings in gateways.items():
            connection = settings.connection or config.default_connection
            catalog = connection.get_catalog() if connection else None
            if not catalog:
                sys.exit(f"{path}: gateway {name or '(default)'} names no default project; give its connection one")
            # As SQLMesh's own unit tests do: an in-memory DuckDB whose catalog is the warehouse's default project.
            offline[name] = settings.model_copy(update={
                "connection": DuckDBConnectionConfig(catalogs={catalog: ":memory:"}), "state_connection": None,
                "test_connection": None})
        configs[path] = config.model_copy(update={
            "gateways": offline if isinstance(config.gateways, dict) else offline[""], "cache_dir": cache})
    return Context(paths=project, config=configs, gateway=gateway)


def view(model):
    """Where SQLMesh puts a model's view in production; a name without a dataset goes in the dataset `default`."""
    table = model.fully_qualified_table
    return f"{table.catalog or model.default_catalog}.{table.db or DEFAULT_SCHEMA}.{table.name}"


def names(node):
    """The lowercased columns in a grain, unique key or audit argument, with None for each part that is no plain
    column, such as a nested field or a function."""
    if isinstance(node, exp.Paren):
        return names(node.this)
    if isinstance(node, (exp.Tuple, exp.Array)):
        return [name for part in node.expressions for name in names(part)]
    return [node.name.lower() if isinstance(node, exp.Identifier) or isinstance(node, exp.Column) and not node.table else None]


def not_null(model):
    """The lowercased columns under a not_null audit that runs, stops the run and has no condition."""
    found = set()
    for audit, args in model.audits_with_args:
        if (audit.name in ("not_null", "not_null_non_blocking") and "columns" in args and not audit.skip
                and args.get("blocking", exp.convert(audit.blocking)) == exp.true()
                and args.get("condition", exp.true()) == exp.true()):
            found.update(names(args["columns"]))
    return found - {None}


def grains(model):
    """The sets of lowercased columns that identify a row: each grain, or else the whole unique key the model merges
    on. The unique key of an SCD model identifies none, as its history repeats it."""
    merged = model.unique_key if model.kind.name == "INCREMENTAL_BY_UNIQUE_KEY" else []
    found = map(names, model.grains or [exp.Tuple(expressions=merged)])
    return [set(columns) for columns in found if columns and None not in columns]


def observe(context):
    """Each materialized model by its view, and the snapshot of their columns, descriptions, grain and partition."""
    models, entries = {}, []
    for model in context.models.values():
        if model.kind.is_symbolic:
            continue
        name = view(model)
        partitions = {column.name for part in model.partitioned_by for column in part.find_all(exp.Column)}
        models[name], required = model, not_null(model)
        entries.append({
            "view": name,
            "description": model.description,
            "grain": [grain.sql(dialect=DIALECT) for grain in model.grains],
            "partition": ",".join(sorted(partitions)) or None,
            "columnsDeclared": model.columns_to_types_ is not None,
            "columns": [{"name": column, "type": kind.sql(dialect=DIALECT),
                         "description": model.column_descriptions.get(column),
                         "required": column.lower() in required}
                        for column, kind in (model.columns_to_types or {}).items()],
        })
    entries.sort(key=lambda entry: entry["view"])
    snapshot = {"generatedBy": "observe_sqlmesh.py from the pinned SQLMesh project; regenerate it, do not edit",
                "models": entries}
    return models, entries, json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def shape(model, entry):
    """Why SQLMesh's columns for a model cannot be trusted, or None: unknown columns or types, or declared columns
    that rename the query's by position."""
    unknown = [column["name"] for column in entry["columns"] if "UNKNOWN" in column["type"]]
    if unknown or not entry["columns"]:
        return (f"SQLMesh cannot tell {'the type of ' + ', '.join(unknown) if unknown else 'its columns'}; declare "
                "them with columns (...) in its MODEL block, or its sources' columns in external_models.yaml")
    declared = [name.lower() for name in model.columns_to_types_ or {} if name not in model.managed_columns]
    selected = [name.lower() for name in model.render_query_or_raise().named_selects] if model.is_sql else declared
    if selected != declared and declared:
        return (f"its MODEL block declares columns ({', '.join(declared)}) but its query selects "
                f"({', '.join(selected)}); SQLMesh names the query's columns by position, so declare the same names "
                "in the same order")


def read_yaml(path):
    return YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))


def values(node, key):
    """The values of each custom property `key` on an ODCS node."""
    rows = node.get("customProperties") if isinstance(node, dict) else None
    return [row.get("value") for row in rows or [] if isinstance(row, dict) and row.get("property") == key]


def label(field):
    """A column's personalData, or direct or unassessed if a property nested in it is: an object's properties, an
    array's items, or a map's key and value."""
    found = values(field, "personalData")
    every = [found[0] if len(found) == 1 and found[0] in LABELS else "unassessed"]
    items, entries = field.get("items"), field.get("map")
    for nested in [*(field.get("properties") or []), *([items] if isinstance(items, dict) else []),
                   *(entries[part] for part in ("key", "value") if isinstance(entries, dict) and part in entries)]:
        every.append(label(nested) if isinstance(nested, dict) else "unassessed")
    return next((worst for worst in ("direct", "unassessed") if worst in every), every[0])


def type_of(text):
    """A BigQuery type as BigQuery SQL, so INTEGER and INT64 compare equal."""
    try:
        return exp.DataType.build(str(text), dialect=DIALECT).sql(dialect=DIALECT)
    except (SqlglotError, ValueError):
        return str(text).strip().upper()


def key(name, parts):
    """A dataset (2 parts) or table (3) as a reader keys it: BigQuery project IDs are lowercase, the rest keeps case."""
    head, *rest = str(name).rsplit(".", parts - 1)
    return ".".join([head.lower(), *rest])


def index(estate):
    """The contracts by dataset.table case aside, each with the place a reader finds its table at (None for a
    dataset without a project). As in Stringline: an Ossie identifier places a table, else bigqueryProject and
    bigqueryDataset; servers and bigqueryDataset count for serving either way."""
    datasets = ((read_yaml(estate / "stringline.yaml") or {}).get("serving") or {}).get("datasets", [])
    served = {key(dataset, 2) for dataset in datasets}
    ossie = {}
    for path in sorted(estate.glob("semantic/*.ossie.yaml")):
        for dataset in (read_yaml(path) or {}).get("datasets") or []:
            source = dataset.get("source")
            parts = source.get("identifier") if isinstance(source, dict) else None
            if isinstance(parts, list) and len(parts) == 3:
                name = f"{path.name.removesuffix('.ossie.yaml')}/{dataset.get('name')}"
                ossie.setdefault(name, set()).add(".".join(map(str, parts)))
    tables = {}
    for path in sorted(estate.glob("contracts/*/*.odcs.yaml")):
        doc = read_yaml(path)
        table = doc["schema"][0]
        name = str(table.get("physicalName") or table.get("name") or doc.get("name"))
        (project,), (dataset,) = (values(doc, prop)[:1] or [None] for prop in ("bigqueryProject", "bigqueryDataset"))
        places = ossie.get(f"{path.parent.name}/{path.name.removesuffix('.odcs.yaml')}") or (
            {f"{project}.{dataset}.{name}"} if project and dataset else set())
        homes = {key(place.rsplit(".", 1)[0], 2) for place in places} | {
            key(f"{s['project']}.{s['dataset']}", 2) for s in doc.get("servers") or []
            if isinstance(s, dict) and s.get("type") == "bigquery" and s.get("project") and s.get("dataset")}
        if project and dataset:
            homes.add(key(f"{project}.{dataset}", 2))
        columns, twice = {}, set()
        for field in table.get("properties") or []:
            if isinstance(field, dict):
                match = str(field.get("physicalName") or field.get("name")).lower()
                if match in columns:
                    twice.add(match)
                columns.setdefault(match, field)
        contract = {"path": path.relative_to(estate), "doc": doc, "columns": columns, "twice": twice,
                    "served": bool(homes & served) or bool(dataset and not project and any(
                        d.rsplit(".", 1)[1] == dataset for d in served))}
        for place in places or ([None] if dataset else []):
            short = ".".join(place.rsplit(".", 2)[1:]) if place else f"{dataset}.{name}"
            tables.setdefault(short.lower(), []).append((contract, place))
    return tables, served


def read_estate(estate):
    """The contracts by table, and the served datasets."""
    try:
        return index(estate)
    except Exception as error:  # Nothing is checked or created against a partly read estate.
        sys.exit(f"cannot read the estate's stringline.yaml, contracts or Ossie models; nothing was checked: {error!r}")


def find(tables, name):
    """The contracts placed at exactly this project.dataset.table, and what to fix in those that place it only case
    aside or give its dataset without a project."""
    found, fixes = [], []
    for contract, place in tables.get(".".join(name.rsplit(".", 2)[1:]).lower(), []):
        if place and key(place, 3) == key(name, 3):
            found.append(contract)
        elif place is None:
            fixes.append(f"{contract['path']} gives bigqueryDataset without bigqueryProject; add bigqueryProject "
                         f"{name.rsplit('.', 2)[0]}")
        elif place.lower() == name.lower():
            fixes.append(f"{contract['path']} places its table at {place}; spell its dataset and table as {name}")
    return found, "; ".join(fixes)


def column_line(column, key=()):
    fields = [f"name: {scalar(column['name'])}", f"physicalType: {scalar(column['type'])}"]
    fields += ["primaryKey: true"] if column["name"].lower() in key else []
    fields += ["required: true"] if column["required"] else []
    if column["description"]:
        fields.append(f"description: {scalar(column['description'])}")
    return "      - {" + ", ".join(fields) + "}"


def partition_lines(column):
    return [f"  - {{property: partitionField, value: {scalar(column)}}}",
            "  - {property: requirePartitionFilter, value: true}"]


def new_contract(entry, model, domain, owner):
    project, dataset, table = entry["view"].rsplit(".", 2)
    lines = [f"# Created by observe_sqlmesh.py from {entry['view']}. Review it, then label each column's personalData.",
             "apiVersion: v3.2.0", "kind: DataContract", f"id: {scalar(f'dataset:{domain}/{table}')}",
             f"domain: {scalar(domain)}", f"name: {scalar(table)}", "version: 0.1.0", "status: draft"]
    if entry["description"]:
        lines += ["description:", f"  purpose: {scalar(entry['description'])}"]
    lines += ["customProperties:", f"  - {{property: owner, value: {scalar(f'group:default/{owner}')}}}",
              f"  - {{property: bigqueryProject, value: {scalar(project)}}}",
              f"  - {{property: bigqueryDataset, value: {scalar(dataset)}}}"]
    if entry["partition"]:
        lines += partition_lines(entry["partition"])
    lines += ["schema:", f"  - name: {scalar(table)}", f"    physicalName: {scalar(table)}", "    physicalType: view",
              "    properties:", *(column_line(column, next(iter(grains(model)), ())) for column in entry["columns"])]
    return "\n".join(lines) + "\n"


def unlinked(estate, path):
    """Whether path lies in the estate folder it names, through no link, so a write stays in the estate."""
    return path.parent.resolve() == estate / path.parent.relative_to(estate) and not path.is_symlink()


def create(entry, model, estate, args, problems, notes):
    """Create the missing contract of a model, never overwriting a file."""
    table = entry["view"].rsplit(".", 1)[1]
    if not (args.domain and NAMESPACE.fullmatch(args.domain) and NAME.fullmatch(table)):
        problems.append(f"{entry['view']}: no contract names this view; pass --domain to create one, or write it by "
                        "hand if its table name is no Stringline name")
        return
    path = estate / "contracts" / args.domain / f"{table}.odcs.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if not unlinked(estate, path):
            raise FileExistsError
        with path.open("x", encoding="utf-8") as output:
            output.write(new_contract(entry, model, args.domain, args.owner or args.domain))
        notes.append(f"{path.relative_to(estate)}: created from {entry['view']}; label each column's personalData")
    except FileExistsError:
        problems.append(f"{path.relative_to(estate)}: exists or is a link, so {entry['view']} has no contract; give "
                        "the existing contract bigqueryProject and bigqueryDataset, or write one by hand")


def differs(ours, theirs):
    """Whether a model's description is not the contract's, line breaks and spacing aside. A model without one says
    nothing to compare."""
    return bool(ours) and " ".join(str(ours).split()) != " ".join(str(theirs or "").split())


def compare_text(entry, model, contract, problems):
    """Descriptions, required columns and primary key of a model against its contract."""
    at, name = contract["path"], entry["view"]
    about = contract["doc"].get("description")
    if differs(entry["description"], about.get("purpose") if isinstance(about, dict) else None):
        problems.append(f"{at}: its description is not the one of {name}; under description, set\n"
                        f"  purpose: {scalar(' '.join(entry['description'].split()))}")
    for column in entry["columns"]:
        field = contract["columns"].get(column["name"].lower())
        if field is None:
            continue
        if differs(column["description"], field.get("description")):
            problems.append(f"{at}: column {column['name']}: its description is not the one in {name}; set\n"
                            f"  description: {scalar(' '.join(column['description'].split()))}")
        if column["required"] and field.get("required") is not True:
            problems.append(f"{at}: column {column['name']}: {name} audits it as not_null; set required: true")
        elif field.get("required") is True and not column["required"]:
            problems.append(f"{at}: column {column['name']}: it is required, but {name} has no not_null audit for it; "
                            "add the audit, or remove required")
    declared = {column for column, field in contract["columns"].items() if field.get("primaryKey") is True}
    keys = grains(model)
    if keys and declared not in keys:
        problems.append(f"{at}: its primary key is {', '.join(sorted(declared)) or 'missing'}, but the grain of {name} is "
                        f"{' or '.join(', '.join(sorted(key)) for key in keys)}; set primaryKey: true on exactly those "
                        "columns")
    elif declared and not keys:
        problems.append(f"{at}: its primary key is {', '.join(sorted(declared))}, but {name} declares no grain of "
                        "columns; add the grain, or remove primaryKey")


def compare(entry, model, contract, problems):
    """Columns, types and partition properties of a model against its contract."""
    at, columns = contract["path"], {c["name"].lower(): c for c in entry["columns"]}
    problems += [f"{at}: names column {name} more than once, case aside; keep one" for name in sorted(contract["twice"])]
    missing = [c for name, c in columns.items() if name not in contract["columns"]]
    if missing:
        problems.append(f"{at}: lacks columns of {entry['view']}; add them under schema[0].properties and label their "
                        "personalData:\n" + "\n".join(column_line(c, next(iter(grains(model)), ())) for c in missing))
    for name, field in contract["columns"].items():
        if name not in columns:
            problems.append(f"{at}: declares column {name}, which {entry['view']} does not have; remove it")
            continue
        declared, actual = field.get("physicalType") or field.get("logicalType"), columns[name]["type"]
        if declared is None or type_of(declared) != type_of(actual):
            problems.append(f"{at}: column {name} is {actual} in {entry['view']} but {declared or 'untyped'} here; "
                            f"set its physicalType to {actual}")
    partition = entry["partition"]
    if partition:
        field = values(contract["doc"], "partitionField")[:1]
        required = values(contract["doc"], "requirePartitionFilter")[:1]
        if "," in partition:
            problems.append(f"{at}: {entry['view']} is partitioned by more than one column ({partition}); "
                            "partitionField takes one, so partition the model by one column")
        elif not (field and str(field[0]).lower() == partition.lower()
                  and required and str(required[0]).lower() == "true"):
            problems.append(f"{at}: {entry['view']} is partitioned by {partition}, which its view does not show; "
                            "declare under customProperties:\n" + "\n".join(partition_lines(partition)))


def normalized(query):
    """The query's SQL with every literal blanked, so a date filter renders the same for every run."""
    return query.transform(lambda node: exp.Literal.string("") if isinstance(node, exp.Literal) else node).sql(DIALECT)


def unsupported(model):
    """Why lineage of this model's query may not show what its table holds, as a (reason, fix) pair, or None."""
    for kind, statements in (("a pre-statement", model.pre_statements), ("a post-statement", model.post_statements),
                             ("an on_virtual_update statement", model.on_virtual_update)):
        for statement in statements:
            # Defining a macro, variable or temporary function, or granting access, writes no table.
            if not (isinstance(statement, (MacroDef, exp.Declare, exp.Set, exp.Grant)) or isinstance(
                    statement, exp.Create) and statement.kind == "FUNCTION" and statement.find(exp.TemporaryProperty)):
                return (f"has {kind} that may change its table: "
                        f"{statement.sql(dialect=DIALECT)[:80]}", "drop that statement or move its work into the query")
    if model.kind.name in ("SEED", "EXTERNAL") or not model.is_sql:
        return None
    fix = "change that model so lineage can follow it"
    if model.kind.name not in KINDS:
        return f"is a {model.kind.name} model", fix
    if getattr(model.kind, "when_matched", None):
        return "merges rows with a custom when_matched", fix
    query = model.render_query_or_raise()
    if any(operation.args.get("by_name") for operation in query.find_all(exp.SetOperation)):
        return "has a set operation BY NAME, which lineage matches by position", fix
    # SQLMesh expands * only from sources whose columns it knows; lineage counts an unexpanded one as one column.
    if any(not isinstance(star.parent, exp.Count) for star in query.find_all(exp.Star)):
        return ("selects * from a source whose columns SQLMesh does not know",
                "declare the source's columns in external_models.yaml")
    if any(normalized(model.render_query_or_raise(**run)) != normalized(query) for run in RUNS):
        return "renders another query for another run date, stage or table state", fix
    return None


def opaque(expression, name):
    """(finding, fix) pairs for what lineage cannot follow in an expression into the columns it reads: a whole row, a
    named window, an UNNEST of a query, whose tables lineage can mistake for those around it, a function sqlglot does
    not know as a built-in (a routine in a dataset is one), and a function of no argument, such as SESSION_USER()."""
    found = set()
    for part in expression.walk():
        if isinstance(part, exp.TableColumn):
            found.add((f"reads the whole row {part.sql(dialect=DIALECT)} in {name}", "select its columns by name"))
        elif isinstance(part, exp.Window) and part.args.get("alias"):
            found.add((f"uses the named window {part.args['alias'].name} in {name}", "write the window inline"))
        elif isinstance(part, exp.Unnest) and part.find(exp.Query):
            found.add((f"reads an UNNEST of a query in {name}, which lineage cannot follow reliably",
                       "move that query into a CTE and join it"))
        elif isinstance(part, exp.Anonymous):
            call = part.parent if isinstance(part.parent, exp.Dot) and part.arg_key == "expression" else part
            found.add((f"calls {call.sql(dialect=DIALECT)[:120]} in {name}, a function lineage cannot see into",
                       "inline it"))
        elif (isinstance(part, exp.Func) and next(part.iter_expressions(), None) is None
              and not isinstance(part, NOTHING) and not isinstance(part.parent, exp.Window)):
            found.add((f"reads {part.sql(dialect=DIALECT)} in {name}, which lineage cannot trace to a table column",
                       REWRITE))
    return found


def trace(context, model, column, memo):
    """The (table, column) pairs a model column reads through every SQL model, and (finding, fix) pairs for all
    that lineage cannot show. A column is clean only where lineage shows what it reads, or that it reads nothing."""
    slot, name = (model.fqn, column.lower()), view(model)
    if slot in memo:
        return memo[slot]
    sources, unresolved = set(), set()
    if model.fqn not in memo:
        memo[model.fqn] = unsupported(model)
    if memo[model.fqn]:
        reason, fix = memo[model.fqn]
        unresolved.add((f"comes from {name}, which {reason}", fix))
    elif model.kind.name in ("SEED", "EXTERNAL"):
        sources.add((name, column))
    elif not model.is_sql:
        unresolved.add((f"comes from {name}, a Python model whose code lineage cannot read", "rewrite it in SQL"))
    elif column in model.managed_columns:
        unresolved.add((f"comes from {name}.{column}, which SQLMesh fills in itself", None))
    else:
        for node in lineage(exp.column(column, quoted=True), model, trim_selects=False).walk():
            # Lineage stops at an UNNEST or PIVOT and follows only the columns in it, so read those as well.
            hidden = opaque(node.expression, name).union(*(opaque(part, name) for part in (
                [node.source] if isinstance(node.source, exp.UDTF) else node.source.find_all(exp.Pivot))))
            unresolved |= hidden
            if node.downstream or hidden:
                continue
            table = node.expression
            if not isinstance(table, exp.Table):
                # A leaf reads nothing unless it holds a column lineage could not place, or is a name from nowhere.
                if (isinstance(table, exp.Identifier) and not isinstance(node.source, exp.UDTF)
                        or table.find(exp.Column, exp.Placeholder, exp.Query)):
                    read = (exp.to_column(node.name).name if isinstance(table, (exp.Placeholder, exp.Identifier))
                            else table.unalias().sql(dialect=DIALECT))
                    unresolved.add((f"reads {read[:120]} in {name}, which lineage cannot trace to a table column",
                                    REWRITE))
                continue
            parent = context.get_model(normalize_model_name(table, default_catalog=context.default_catalog,
                                                            dialect=model.dialect))
            source = exp.to_column(node.name).name
            if parent is not None and parent.fqn == model.fqn:
                unresolved.add((f"reads earlier rows of {name} itself", None))
            elif parent is not None:
                found, missing = trace(context, parent, source, memo)
                sources |= found
                unresolved |= missing
            else:
                sources.add((f"{table.catalog or context.default_catalog}.{table.db}.{table.name}", source))
    memo[slot] = sources, unresolved
    return memo[slot]


def check_lineage(context, model, entry, contract, tables, memo, problems, notes):
    """Fail a served column unless lineage shows it reads only none or indirect source columns, or it carries a
    lineageWaiver with a reason."""
    at = contract["path"]
    for column in entry["columns"]:
        name = column["name"]
        try:
            sources, findings = trace(context, model, name, memo)
            findings = sorted(findings, key=lambda finding: finding[0])
        except Exception as error:  # An untraced column fails unless waived.
            sources, findings = set(), [(f"cannot be traced ({str(error)[:200]})", REWRITE)]
        for table, source in sorted(sources):
            owners, hint = find(tables, table)
            field = owners[0]["columns"].get(source.lower()) if len(owners) == 1 else None
            if len(owners) != 1:
                findings.append((f"traces to {table}.{source}, which {'more than one' if owners else 'no'} contract "
                                 "places", "keep one" if owners else hint or f"write a contract for {table} with "
                                 "personalData labels"))
            elif source.lower() in owners[0]["twice"]:
                findings.append((f"traces to {table}.{source}, which {owners[0]['path']} names more than once, case "
                                 "aside", "keep one"))
            elif field is None:
                findings.append((f"traces to {table}.{source}, which {owners[0]['path']} does not declare",
                                 "declare it with a personalData label"))
            elif label(field) in ("direct", "unassessed"):
                findings.append((f"traces to {table}.{source}, labelled {label(field)} in {owners[0]['path']}", None))
        waivers = values(contract["columns"].get(name.lower()), "lineageWaiver")
        if waivers and not (isinstance(waivers[0], str) and waivers[0].strip()):
            problems.append(f"{at}: column {name}: lineageWaiver needs a reason; say what was reviewed, by whom, "
                            "and when")
        elif waivers and not findings:
            problems.append(f"{at}: column {name} has a lineageWaiver, but lineage shows it reads only none or "
                            "indirect columns; remove the waiver")
        elif waivers:
            notes += [f"{at}: column {name} {finding}; waived: {waivers[0].strip()}" for finding, _ in findings]
        else:
            problems += [f"{at}: served column {name} {finding}; {fix + ', ' if fix else ''}add a reviewed "
                         "lineageWaiver, or stop serving it" for finding, fix in findings]


def check_gone(context, models, tables, problems):
    """Fail a served contract whose table no model builds, in a dataset this project builds: a reader would offer a table
    that is gone. An external model counts, as something else builds it there."""
    built = {name.lower() for name in models} | {
        view(model).lower() for model in context.models.values() if model.kind.is_external}
    datasets = {name.rsplit(".", 1)[0].lower() for name in models}
    for contract, place in sorted((row for rows in tables.values() for row in rows), key=lambda row: str(row[0]["path"])):
        if (contract["served"] and place and place.rsplit(".", 1)[0].lower() in datasets and place.lower() not in built):
            problems.append(f"{contract['path']}: serves {place}, but no model builds it; remove the contract and its Ossie "
                            "dataset, point them at the model's new name, or declare the table in external_models.yaml if "
                            "something else builds it")


def run(context, estate, args):
    problems, notes = [], []
    models, entries, snapshot = observe(context)
    target = estate / SNAPSHOT
    if args.served_only:
        tables, served = read_estate(estate)
        if not served:
            sys.exit("--served-only needs serving.datasets in the estate's stringline.yaml")
        # A contract's BigQuery server can serve a view of another dataset.
        entries = [entry for entry in entries if key(entry["view"].rsplit(".", 1)[0], 2) in served
                   or any(contract["served"] for contract in find(tables, entry["view"])[0])]
        if not entries:
            sys.exit(f"no model of this project is served from serving.datasets ({', '.join(sorted(served))})")
    elif args.check:
        if not target.is_file() or target.read_text(encoding="utf-8") != snapshot:
            problems.append(f"{SNAPSHOT}: differs from the SQLMesh project; run without --check and review the diff")
    else:
        target.parent.mkdir(exist_ok=True)
        if not unlinked(estate, target):
            sys.exit(f"{SNAPSHOT}: is or lies behind a link; replace it with a file in the estate")
        target.write_text(snapshot, encoding="utf-8")
    known = []
    for entry in entries:
        try:
            found = shape(models[entry["view"]], entry)
        except Exception as error:  # A query SQLMesh cannot render fails here, not in lineage.
            found = f"SQLMesh cannot render its query ({str(error)[:200]}); fix the model"
        problems += [f"{entry['view']}: {found}"] if found else []
        known += [] if found else [entry]
    tables, _ = read_estate(estate)
    created = set()
    for entry in known:
        contracts, hint = find(tables, entry["view"])
        if contracts:
            continue
        if args.check or hint:
            problems.append(f"{entry['view']}: no contract names this view; {hint or 'run without --check to create one'}")
        else:
            before = len(problems)
            create(entry, models[entry["view"]], estate, args, problems, notes)
            created |= {entry["view"]} if len(problems) == before else set()
    tables, _ = read_estate(estate)
    check_gone(context, models, tables, problems)
    memo, compared = {}, 0
    for entry in known:
        contracts, _ = find(tables, entry["view"])
        if not contracts and entry["view"] in created:
            problems.append(f"{entry['view']}: the contract created for it is placed elsewhere by an Ossie identifier; "
                            f"make that identifier [{', '.join(entry['view'].rsplit('.', 2))}]")
        if len(contracts) > 1:
            problems.append(f"{entry['view']}: named by more than one contract: "
                            + ", ".join(str(contract["path"]) for contract in contracts) + "; keep one")
        if len(contracts) != 1:
            continue
        compared += 1
        compare(entry, models[entry["view"]], contracts[0], problems)
        compare_text(entry, models[entry["view"]], contracts[0], problems)
        if contracts[0]["served"]:
            if not entry["columnsDeclared"]:
                problems.append(f"{entry['view']}: a served model must declare columns (...) in its MODEL block")
            if not args.served_only:
                check_lineage(context, models[entry["view"]], entry, contracts[0], tables, memo, problems, notes)
    if args.served_only:
        notes.append(f"served models compared: {compared} of {len(entries)}; --served-only does not trace their columns "
                     "to the sources, so nothing here checks a personalData label")
    for note in notes:
        print(f"note: {note}")
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("project", type=Path, help="the SQLMesh project, checked out at the commit the estate pins")
    parser.add_argument("--check", action="store_true", help="write nothing; fail on any difference")
    parser.add_argument("--served-only", action="store_true", help="compare only the served models with their "
                        "contracts; no lineage, no snapshot")
    parser.add_argument("--estate", type=Path, default=Path.cwd(), help="the Stringline estate (default: here)")
    parser.add_argument("--gateway", help="the SQLMesh gateway whose default project names the views")
    parser.add_argument("--domain", help="the namespace of contracts this creates, as in contracts/<domain>/")
    parser.add_argument("--owner", help="the owner group of contracts this creates (default: the domain)")
    args = parser.parse_args()
    estate, project = args.estate.resolve(strict=True), args.project.resolve(strict=True)
    # SQLMesh caches into the project by default; keep the pinned checkout untouched.
    with tempfile.TemporaryDirectory() as cache:
        return run(load(project, args.gateway, cache), estate, args)


if __name__ == "__main__":
    sys.exit(main())
