"""Build the reverse index and export."""
from collections import defaultdict
from contextlib import suppress
from pathlib import Path

from .checker import CheckContext, EXPORTED, Reporter


def build_index(ctx: CheckContext, settings: dict, cedar: str, majors: dict[str, set[int]],
                concept_pages: dict[str, str]) -> tuple:
    reporter = Reporter(ctx)
    for id_, paths in ctx.definitions.items():
        # Major versions of a canonical event are instances of the same identity.
        if len(paths) > 1 and id_ not in majors:
            reporter.report("SL-REF-005", paths[0], f"duplicate definition of {id_}, also in {', '.join(paths[1:])}")
    for id_, page in concept_pages.items():
        ctx.definitions[id_].append(page)
    review_changed_pages(ctx, reporter)
    incoming = defaultdict(list)
    for target, file, field, off in ctx.edges:
        if target not in ctx.definitions:
            reporter.report("SL-REF-004", file, f"dangling reference {target}", field, off=off)
        incoming[target].append(f"{file}:{field}")
    index = {id_: {"definitions": paths, "referenced_by": sorted(incoming[id_])}
             for id_, paths in sorted(ctx.definitions.items())}
    # A shared file that cannot be read is reported once, not once per event that references it.
    return (list(dict.fromkeys(ctx.found)), index, (cedar, ctx.groups, ctx.users, ctx.contract_rows),
            export(settings, ctx.definitions, ctx.facts, ctx.event_facts, ctx.sink_rows))


def review_changed_pages(ctx, reporter):
    """Note what links to each context page that changed since the merge base: whether a metric's SQL or a table still
    matches the page's text is for a reader to judge."""
    names = {file: id_ for id_, paths in ctx.definitions.items() for file in paths}
    metrics = {f"{path}:{where}.": f"metric:{path.name.removesuffix('.ossie.yaml')}/{node.get('name')}"
               for path, where, node, _ in ctx.metric_nodes}
    linked = defaultdict(set)
    for target, file, field, _ in ctx.edges:
        metric = next((name for where, name in metrics.items() if f"{file}:{field}".startswith(where)), None)
        linked[target].add(metric or (f"{file}:{field}" if file.startswith("semantic/") else names.get(file, file)))
    for id_ in sorted(linked.keys() & ctx.definitions.keys()) if ctx.base else ():
        for page in ctx.definitions[id_]:
            if page.startswith("context/"):
                with suppress(OSError, ValueError):  # A new page changes no meaning; an unreadable one is reported.
                    if ctx.at_base(page) != ctx.read(Path(page)):
                        reporter.report("SL-CTX-003", page, f"{id_} changed; check that what links to it still matches: "
                                        f"{', '.join(sorted(linked[id_]))}", severity="note")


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
