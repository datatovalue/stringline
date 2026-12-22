"""Keep a SQLMesh project and a Stringline estate in step.

Run it from the estate root, in the SQLMesh project's own environment:

    python scripts/observe_sqlmesh.py [--check] [--domain NS] path/to/sqlmesh/project

Without --check it writes observed/sqlmesh.json and creates a contract for each model that has none. With --check it
writes nothing. Either way it fails on any difference between a model and its contract, on a partitioned model whose
contract does not require the partition filter, and on a served column whose lineage reaches a direct or unassessed
source column without a lineageWaiver. See examples/observe-sqlmesh/README.md in Stringline.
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
from sqlmesh.core.config import Config, DuckDBConnectionConfig
from sqlmesh.core.config.loader import load_configs
from sqlmesh.core.dialect import normalize_model_name
from sqlmesh.core.lineage import lineage

SNAPSHOT = Path("observed/sqlmesh.json")
DIALECT = "bigquery"
LABELS = ("none", "indirect", "direct")
NAMESPACE, NAME = re.compile(r"[a-z][a-z0-9]{0,30}"), re.compile(r"[a-z][a-z0-9_]{0,62}")
PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
YAML11_WORDS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null"}


def scalar(value):
    """A YAML flow scalar that YAML 1.1 and 1.2 readers both read as this string."""
    plain = PLAIN.fullmatch(value) and value.lower() not in YAML11_WORDS
    return value if plain else json.dumps(value, ensure_ascii=False)


def load(project, gateway, cache):
    """The project's models, loaded without a warehouse connection."""
    configs = load_configs(None, Config, [project])
    for path, config in configs.items():
        selected = config.get_gateway(gateway)
        catalog = config.get_connection(gateway).get_catalog()
        if not catalog:
            sys.exit(f"{path}: the gateway's connection names no default project; set it, or pass --gateway")
        # As SQLMesh's own unit tests do: an in-memory DuckDB whose catalog is the warehouse's default project.
        offline = selected.model_copy(update={"connection": DuckDBConnectionConfig(catalogs={catalog: ":memory:"}),
                                              "state_connection": None, "test_connection": None})
        gateways = ({key: offline if value is selected else value for key, value in config.gateways.items()}
                    if isinstance(config.gateways, dict) else offline)
        configs[path] = config.model_copy(update={"gateways": gateways, "cache_dir": cache})
    return Context(paths=project, config=configs, gateway=gateway)


def view(table):
    return f"{table.catalog}.{table.db}.{table.name}"


def observe(context):
    """Each materialized model by its view, and the snapshot of their columns, descriptions, grain and partition."""
    models, entries = {}, []
    for model in context.models.values():
        if model.kind.is_symbolic:
            continue
        name = view(model.fully_qualified_table)
        partitions = {column.name for part in model.partitioned_by for column in part.find_all(exp.Column)}
        models[name] = model
        entries.append({
            "view": name,
            "description": model.description,
            "grain": [grain.sql(dialect=DIALECT) for grain in model.grains],
            "partition": ",".join(sorted(partitions)) or None,
            "columnsDeclared": model.columns_to_types_ is not None,
            "columns": [{"name": column, "type": kind.sql(dialect=DIALECT),
                         "description": model.column_descriptions.get(column)}
                        for column, kind in (model.columns_to_types or {}).items()],
        })
    entries.sort(key=lambda entry: entry["view"])
    snapshot = {"generatedBy": "observe_sqlmesh.py from the pinned SQLMesh project; regenerate it, do not edit",
                "models": entries}
    return models, entries, json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def read_yaml(path):
    return YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))


def values(node, key):
    """The values of each custom property `key` on an ODCS node."""
    rows = node.get("customProperties") if isinstance(node, dict) else None
    return [row.get("value") for row in rows or [] if isinstance(row, dict) and row.get("property") == key]


def label(field):
    found = values(field, "personalData")
    return found[0] if len(found) == 1 and found[0] in LABELS else "unassessed"


def type_of(text):
    """A BigQuery type as BigQuery SQL, so INTEGER and INT64 compare equal."""
    try:
        return exp.DataType.build(str(text), dialect=DIALECT).sql(dialect=DIALECT)
    except (SqlglotError, ValueError):
        return str(text).strip().upper()


def index(estate):
    """Each contract under every table name a reader places it at, lowercased, and the served datasets."""
    datasets = ((read_yaml(estate / "stringline.yaml") or {}).get("serving") or {}).get("datasets", [])
    served = {f"{d.rsplit('.', 1)[0].lower()}.{d.rsplit('.', 1)[1]}" for d in datasets}
    ossie = {}
    for path in sorted(estate.glob("semantic/*.ossie.yaml")):
        for dataset in (read_yaml(path) or {}).get("datasets") or []:
            source = dataset.get("source")
            parts = source.get("identifier") if isinstance(source, dict) else None
            if isinstance(parts, list) and len(parts) == 3:
                ossie.setdefault(f"{path.name.removesuffix('.ossie.yaml')}/{dataset.get('name')}", []).append(parts)
    located = {}
    for path in sorted(estate.glob("contracts/*/*.odcs.yaml")):
        doc = read_yaml(path)
        table = doc["schema"][0]
        name = table.get("physicalName") or table.get("name") or doc.get("name")
        places = [tuple(map(str, p)) for p in ossie.get(f"{path.parent.name}/{path.name.removesuffix('.odcs.yaml')}", [])]
        project, dataset = (values(doc, key)[:1] or [None] for key in ("bigqueryProject", "bigqueryDataset"))
        if dataset[0]:
            places.append((project[0] or "*", dataset[0], name))
        places += [(s["project"], s["dataset"], name) for s in doc.get("servers") or []
                   if isinstance(s, dict) and s.get("type") == "bigquery" and s.get("project") and s.get("dataset")]
        # A table placed by dataset alone lives in the reader's default project, which may be a served one.
        homes = {f"{p.lower()}.{d}" for p, d, _ in places if p != "*"}
        homes |= {home for home in served for p, d, _ in places if p == "*" and home.rsplit(".", 1)[1] == d}
        contract = {"path": path.relative_to(estate), "doc": doc, "served": bool(homes & served),
                    "columns": {str(f.get("physicalName") or f.get("name")).lower(): f
                                for f in table.get("properties") or [] if isinstance(f, dict)}}
        for place in {".".join(place).lower() for place in places}:
            located.setdefault(place, []).append(contract)
    return located, served


def read_estate(estate):
    try:
        return index(estate)
    except Exception as error:  # Nothing is checked or created against a partly read estate.
        sys.exit(f"cannot read the estate's stringline.yaml, contracts or Ossie models; nothing was checked: {error!r}")


def find(located, name):
    """The contracts that name this project.dataset.table, or one placed by dataset alone."""
    return located.get(name.lower()) or located.get(".".join(["*", *name.lower().rsplit(".", 2)[1:]]), [])


def column_line(column):
    fields = [f"name: {scalar(column['name'])}", f"physicalType: {scalar(column['type'])}"]
    if column["description"]:
        fields.append(f"description: {scalar(column['description'])}")
    return "      - {" + ", ".join(fields) + "}"


def partition_lines(column):
    return [f"  - {{property: partitionField, value: {scalar(column)}}}",
            "  - {property: requirePartitionFilter, value: true}"]


def new_contract(entry, domain, owner):
    project, dataset, table = entry["view"].rsplit(".", 2)
    lines = [f"# Created by observe_sqlmesh.py from {entry['view']}. Review it, then label each column's personalData.",
             "apiVersion: v3.2.0", "kind: DataContract", f"id: {scalar(f'dataset:{domain}/{table}')}",
             f"domain: {domain}", f"name: {table}", "version: 0.1.0", "status: draft"]
    if entry["description"]:
        lines += ["description:", f"  purpose: {scalar(entry['description'])}"]
    lines += ["customProperties:", f"  - {{property: owner, value: {scalar(f'group:default/{owner}')}}}",
              f"  - {{property: bigqueryProject, value: {scalar(project)}}}",
              f"  - {{property: bigqueryDataset, value: {scalar(dataset)}}}"]
    if entry["partition"]:
        lines += partition_lines(entry["partition"])
    lines += ["schema:", f"  - name: {table}", f"    physicalName: {table}", "    physicalType: view",
              "    properties:" + ("" if entry["columns"] else " []"), *map(column_line, entry["columns"])]
    return "\n".join(lines) + "\n"


def unlinked(estate, path):
    """Whether path lies in the estate folder it names, through no link, so a write stays in the estate."""
    return path.parent.resolve() == estate / path.parent.relative_to(estate) and not path.is_symlink()


def create(entry, estate, args, problems, notes):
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
            output.write(new_contract(entry, args.domain, args.owner or args.domain))
        notes.append(f"{path.relative_to(estate)}: created from {entry['view']}; label each column's personalData")
    except FileExistsError:
        problems.append(f"{path.relative_to(estate)}: exists or is a link, so {entry['view']} has no contract; give "
                        "the existing contract bigqueryProject and bigqueryDataset, or write one by hand")


def compare(entry, contract, problems):
    """Columns, types and partition properties of a model against its contract."""
    at, columns = contract["path"], {c["name"].lower(): c for c in entry["columns"]}
    missing = [c for name, c in columns.items() if name not in contract["columns"]]
    if missing:
        problems.append(f"{at}: lacks columns of {entry['view']}; add them under schema[0].properties and label their "
                        "personalData:\n" + "\n".join(map(column_line, missing)))
    for name, field in contract["columns"].items():
        if name not in columns:
            problems.append(f"{at}: declares column {name}, which {entry['view']} does not have")
            continue
        declared, actual = field.get("physicalType") or field.get("logicalType"), columns[name]["type"]
        if declared is None or type_of(declared) != type_of(actual):
            problems.append(f"{at}: column {name} is {actual} in {entry['view']} but {declared or 'untyped'} here")
    partition = entry["partition"]
    if partition:
        field = values(contract["doc"], "partitionField")[:1]
        required = values(contract["doc"], "requirePartitionFilter")[:1]
        if "," in partition:
            problems.append(f"{at}: {entry['view']} is partitioned by more than one column ({partition})")
        elif not (field and str(field[0]).lower() == partition.lower()
                  and required and str(required[0]).lower() == "true"):
            problems.append(f"{at}: {entry['view']} is partitioned by {partition}, which its view does not show; "
                            "declare under customProperties:\n" + "\n".join(partition_lines(partition)))


def trace(context, model, column, memo):
    """The (table, column) pairs a model column reads, followed through every SQL model, and what lineage cannot
    resolve."""
    key = (model.fqn, column)
    if key not in memo:
        sources, unresolved = set(), set()
        for node in lineage(exp.column(column, quoted=True), model, trim_selects=False).walk():
            if node.downstream:
                continue
            table = node.expression.find(exp.Table)
            if table is None:
                # A column no table owns; a literal or COUNT(*) reads nothing.
                if isinstance(node.expression, exp.Placeholder) or node.expression.find(exp.Column, exp.Placeholder):
                    unresolved.add(node.name)
                continue
            parent = context.get_model(normalize_model_name(table, default_catalog=context.default_catalog,
                                                            dialect=model.dialect))
            name = exp.to_column(node.name).name
            if parent is not None and parent.is_sql and parent.fqn != model.fqn:
                found, missing = trace(context, parent, name, memo)
                sources |= found
                unresolved |= missing
            elif parent is not None:
                sources.add((view(parent.fully_qualified_table), name))
            else:
                sources.add((f"{table.catalog or context.default_catalog}.{table.db}.{table.name}", name))
        memo[key] = sources, unresolved
    return memo[key]


def check_lineage(context, model, entry, contract, located, memo, problems, notes):
    """Fail a served column that reads a direct or unassessed source column, unless it carries a lineageWaiver."""
    at = contract["path"]
    for column in entry["columns"]:
        name = column["name"]
        try:
            sources, unresolved = trace(context, model, name, memo)
            findings = [f"reads {item}, which SQLMesh lineage cannot resolve to a table" for item in sorted(unresolved)]
        except Exception as error:  # An untraced column fails unless waived.
            sources, findings = set(), [f"cannot be traced ({str(error)[:200]})"]
        for table, source in sorted(sources):
            owners = find(located, table)
            field = owners[0]["columns"].get(source.lower()) if len(owners) == 1 else None
            if len(owners) != 1:
                findings.append(f"traces to {table}.{source}, which {'more than one' if owners else 'no'} contract "
                                "declares")
            elif field is None:
                findings.append(f"traces to {table}.{source}, which {owners[0]['path']} does not declare")
            elif label(field) in ("direct", "unassessed"):
                findings.append(f"traces to {table}.{source}, labelled {label(field)} in {owners[0]['path']}")
        waivers = values(contract["columns"].get(name.lower()), "lineageWaiver")
        if waivers and not (isinstance(waivers[0], str) and waivers[0].strip()):
            problems.append(f"{at}: column {name}: lineageWaiver needs a reason")
        elif waivers and not findings:
            problems.append(f"{at}: column {name} has a lineageWaiver but reads no direct or unassessed column; "
                            "remove it")
        elif waivers:
            notes += [f"{at}: column {name} {finding}; waived: {waivers[0].strip()}" for finding in findings]
        else:
            problems += [f"{at}: served column {name} {finding}; add a reviewed lineageWaiver or stop serving it"
                         for finding in findings]


def run(context, estate, args):
    problems, notes = [], []
    models, entries, snapshot = observe(context)
    target = estate / SNAPSHOT
    if args.check:
        if not target.is_file() or target.read_text(encoding="utf-8") != snapshot:
            problems.append(f"{SNAPSHOT}: differs from the SQLMesh project; run without --check and review the diff")
    else:
        target.parent.mkdir(exist_ok=True)
        if not unlinked(estate, target):
            sys.exit(f"{SNAPSHOT}: is or lies behind a link; replace it with a file in the estate")
        target.write_text(snapshot, encoding="utf-8")
    located, _ = read_estate(estate)
    for entry in entries:
        if find(located, entry["view"]):
            continue
        if args.check:
            problems.append(f"{entry['view']}: no contract names this view; run without --check to create one")
        else:
            create(entry, estate, args, problems, notes)
    located, served = read_estate(estate)
    memo = {}
    for entry in entries:
        contracts = find(located, entry["view"])
        if len(contracts) > 1:
            problems.append(f"{entry['view']}: named by more than one contract: "
                            + ", ".join(str(contract["path"]) for contract in contracts))
        if len(contracts) != 1:
            continue
        compare(entry, contracts[0], problems)
        if contracts[0]["served"] or entry["view"].rsplit(".", 1)[0].lower() in served:
            if not entry["columnsDeclared"]:
                problems.append(f"{entry['view']}: a served model must declare columns (...) in its MODEL block")
            check_lineage(context, models[entry["view"]], entry, contracts[0], located, memo, problems, notes)
    for note in notes:
        print(f"note: {note}")
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("project", type=Path, help="the SQLMesh project, checked out at the commit the estate pins")
    parser.add_argument("--check", action="store_true", help="write nothing; fail on any difference")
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
