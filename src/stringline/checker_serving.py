"""Check the serving ceiling and the metric keys an agent reader runs."""
import re
from pathlib import Path

from .checker import CheckContext, Reporter, UNASSESSED, manifest, visible
from .event_schema import LABELS


# A BigQuery dataset: project (optionally domain-scoped) and dataset.
DATASET = re.compile(r"(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]\.[A-Za-z0-9_]{1,1024}")
SETTINGS = Path("stringline.yaml")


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
        # An agent reader loads every contract and model below these folders, hidden or nested; Stringline checks one
        # file layout, so a file outside it could serve columns no check has seen.
        for layer, pattern, layout in (("contracts", "*.odcs.yaml", "contracts/*/*.odcs.yaml"),
                                       ("semantic", "*.ossie.yaml", "semantic/*.ossie.yaml")):
            checked = set(visible(ctx.root, layout))
            folder = ctx.root / layer
            for found in sorted(folder.rglob(pattern)) if folder.is_dir() else ():
                if found.is_file() and found.relative_to(ctx.root) not in checked:
                    reporter.report("SL-SRV-001", found.relative_to(ctx.root), f"an agent reader loads this file, but "
                                    f"Stringline checks only {layout}; move it there or out of {layer}/")

    # Where a reader finds each table: an Ossie identifier wins, then bigqueryProject and bigqueryDataset. BigQuery
    # project IDs are lowercase, so a reader lowercases the project and keeps the dataset and table as spelled.
    located = {}
    for id_, table in tables.items():
        project = table["project"].lower() if table["project"] else None
        sources = {".".join(parts) for parts in ctx.ossie_sources.get(id_, ())}
        if not sources and project and table["dataset"] and isinstance(table["table"], str):
            sources = {f"{project}.{table['dataset']}.{table['table']}"}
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
        if not table["complete"]:
            reporter.report("SL-SRV-002", path, f"served from {served[0]}, but its columns are not all declared and named, "
                            "so a reader could serve one no label covers")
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
        parts = name.strip().strip("`").split(".")
        if len(parts) != 3 or not all(parts):
            return []
        exact = ".".join((parts[0].lower(), *parts[1:]))
        if exact in located:
            return sorted(located[exact])
        return sorted({id_ for key, ids in located.items() if key.lower() == exact.lower() for id_ in ids})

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
            if not find(name):
                reporter.report("SL-SEM-003", path, f"source table {name} is no contract's table; name it "
                                "project.dataset.table as its Ossie identifier or bigqueryProject and bigqueryDataset "
                                "place it", f"{where}.nonportable_extensions")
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
                elif not (isinstance(kind, str) and kind.strip().upper() == "DATE"):
                    reporter.report("SL-SEM-003", path, f"date_field {date_field} of {id_} is {kind or 'untyped'}, not DATE",
                                    f"{where}.nonportable_extensions")
                elif table["require_partition"] and (table["partition"] or "").lower() != date_field.lower():
                    reporter.report("SL-SEM-003", path, f"{id_} requires a partition filter on "
                                    f"{table['partition'] or 'an undeclared column'}, not date_field {date_field}",
                                    f"{where}.nonportable_extensions")
