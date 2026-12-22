"""Check the serving ceiling and the metric keys an agent reader runs."""
import re
from pathlib import Path

from .checker import CheckContext, Reporter, UNASSESSED, manifest
from .event_schema import LABELS


# A BigQuery dataset: project (optionally domain-scoped) and dataset.
DATASET = re.compile(r"(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]\.[A-Za-z0-9_]{1,1024}")
SETTINGS = Path("stringline.yaml")


def serving_settings(value):
    """(ceiling, datasets) from stringline.yaml's serving, None when absent, or why it is invalid as a string."""
    if value is None:
        return None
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
    serving = serving_settings(settings.get("serving"))
    if isinstance(serving, str):
        reporter.report("SL-MAN-011", SETTINGS, serving, "serving")
        serving = None

    if ctx.base:
        try:
            before, _ = manifest(ctx.at_base(SETTINGS), any_release=True)
        except FileNotFoundError:
            before = None
        old = serving_settings(before.get("serving")) if isinstance(before, dict) else None
        if isinstance(old, tuple):
            ceiling, datasets = serving or ("direct", set())
            for dataset in sorted(old[1] - datasets):
                reporter.report("SL-EVO-014", SETTINGS, f"stopped serving {dataset}, which requires schema-change-reviewed",
                                "serving.datasets")
            if datasets and LABELS.index(ceiling) > LABELS.index(old[0]):
                reporter.report("SL-EVO-014", SETTINGS, f"raised maxPersonalData ({old[0]} -> {ceiling}), which requires "
                                "schema-change-reviewed", "serving.maxPersonalData")

    # Where a reader finds each table: an Ossie identifier wins, then bigqueryProject and bigqueryDataset.
    located = {}
    for id_, table in tables.items():
        sources = {".".join(parts) for parts in ctx.ossie_sources.get(id_, ())}
        if not sources and table["project"] and table["dataset"] and table["table"]:
            sources = {f"{table['project']}.{table['dataset']}.{table['table']}"}
        for name in sources:
            located.setdefault(name, set()).add(id_)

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
        ossie = {".".join(parts[:2]) for parts in ctx.ossie_sources.get(id_, ())}
        declared = ossie | table["servers"]
        if table["project"] and table["dataset"]:
            declared.add(f"{table['project']}.{table['dataset']}")
        served = sorted(declared & datasets)
        if table["dataset"] and not table["project"]:
            served += sorted(d for d in datasets if d.rsplit(".", 1)[1] == table["dataset"])
        if not ossie and not table["dataset"]:
            reporter.report("SL-SRV-001", path, "declare bigqueryProject and bigqueryDataset, or an Ossie source identifier: "
                            "without them a reader places this table in its own default dataset, which may be served",
                            "customProperties")
            continue
        if not served:
            continue
        if not table["complete"]:
            reporter.report("SL-SRV-002", path, f"served from {served[0]}, but not every column can be read")
        for at, label in table["labels"]:
            if label == UNASSESSED:
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: needs a personalData label at or below "
                                f"{ceiling}", at)
            elif LABELS.index(label) > LABELS.index(ceiling):
                reporter.report("SL-SRV-002", path, f"served from {served[0]}: personalData {label} is above the serving "
                                f"ceiling {ceiling}", at)

    # The keys a reader takes from every nonportable extension of a top-level metric, whatever its vendor.
    for path, where, node, identifiers in ctx.metric_nodes:
        named, executable, date_field = [], False, None
        for j, extension in enumerate(node.get("nonportable_extensions", [])):
            data = extension.get("data")
            if not isinstance(data, dict):
                continue
            at = f"{where}.nonportable_extensions[{j}].data"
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
            if name not in located:
                reporter.report("SL-SEM-003", path, f"source table {name} is no contract's table; name it "
                                "project.dataset.table as its Ossie identifier or bigqueryProject and bigqueryDataset "
                                "place it", f"{where}.nonportable_extensions")
        if not (executable or date_field):
            continue
        sources = named or identifiers
        if executable and len(sources) != 1:
            reporter.report("SL-SEM-003", path, f"an executable metric reads exactly one source table, not {len(sources)}",
                            f"{where}.nonportable_extensions")
            continue
        if executable and not date_field:
            reporter.report("SL-SEM-003", path, "an executable metric needs date_field", f"{where}.nonportable_extensions")
            continue
        for name in sources:
            if name not in located and not named:
                reporter.report("SL-SEM-003", path, f"source table {name}, from the model's Ossie identifiers, is no "
                                "contract's table", f"{where}.nonportable_extensions")
            for id_ in sorted(located.get(name, ())):
                table = tables[id_]
                column = table["columns"].get(date_field.lower())
                kind = column.get("physicalType") or column.get("logicalType") if column else None
                if column is None:
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} is not a column of {id_}",
                                    f"{where}.nonportable_extensions")
                elif not (isinstance(kind, str) and kind.strip().upper() == "DATE"):
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} of {id_} is {kind or 'untyped'}, not DATE",
                                    f"{where}.nonportable_extensions")
                elif table["require_partition"] and (table["partition"] or "").lower() != date_field.lower():
                    reporter.report("SL-SEM-003", path, f"{id_} requires a partition filter on "
                                    f"{table['partition'] or 'an undeclared column'}, not date_field {date_field}",
                                    f"{where}.nonportable_extensions")
