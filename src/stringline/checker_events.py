"""Check event schemas, fixtures and history."""
from collections import defaultdict
import json
import os
import re
from pathlib import Path

import yaml

from . import checker
from .checker import CheckContext, EVENT_META, NS, OWNER, Reporter, SEG, visible
from .diagnostics import Invalid, SchemaLoader, as_mapping
from .event_schema import LABELS, SHARED_DIR, compatibility, envelope, escaped, resolved, shared, stray


# The entity may have several segments; the action is the last one before the major.
EVENT_FILE = re.compile(rf"({SEG}(?:\.{SEG})+)\.v([1-9][0-9]*)\.schema\.yaml")


def check_events(ctx: CheckContext, history: set[str], verbs: set[str],
                 property_names: str, concepts: dict[str, dict]) -> dict[str, set[int]]:
    reporter = Reporter(ctx)
    root, read, org, base = ctx.root, ctx.read, ctx.org, ctx.base

    def base_status(path):
        """x-event.status of the event file at the merge base as written, or None if it has none or cannot be parsed.
        Raises OSError if Git cannot read the file there."""
        try:
            meta = yaml.load(ctx.at_base(path), Loader=SchemaLoader).get("x-event")
            return meta.get("status") if isinstance(meta, dict) else None
        except (ValueError, OverflowError, yaml.YAMLError, AttributeError, RecursionError):
            return None

    # Each shared schema is read whole, so what it may not use is reported even where no event refers to it; one that
    # links out of the shared schemas is not read, as a $ref to it is refused.
    for path in visible(root, "events/_shared.schema.yaml") + visible(root, "events/_shared/*.schema.yaml"):
        landing = stray(path, root)
        if landing:
            reporter.report("SL-EVT-012", path, f"a link to {landing} is not supported in Stringline estates; a shared schema is "
                            "a file in events/_shared/")
            continue
        with reporter.reading(path):
            raw = ctx.schema_document(path)
            if errors := reporter.written_errors(path, raw):
                ctx.broken[path] = errors
            else:
                resolved(path, read, root, documents=ctx.schema_documents)
    # The former Makefile metaschema step also checked loose schemas and sink payloads that no mapping uses.
    for path in visible(root, "events/*.schema.yaml"):
        if not shared(path):
            with reporter.reading(path):
                if reporter.inside_estate(path):
                    reporter.written_errors(path, ctx.schema_document(path))
    current, folders, majors = set(), set(), defaultdict(set)
    # (file, JSON Pointer, whether the key is a string) of each property name and personal-data label checked: a shared
    # definition is checked once, where it is written.
    names_checked = set()
    # events/_shared/ holds definitions for $ref, not events.
    for path in sorted(p for p in visible(root, "events/*/*.schema.yaml") if p.parent != SHARED_DIR):
        current.add(str(path))
        ns = path.parent.name
        match = EVENT_FILE.fullmatch(path.name)
        reporter.require(match, "SL-EVT-001", path, "expected <entity>.<action>.v<major>.schema.yaml")
        if not match:
            with reporter.reading(path):
                if reporter.inside_estate(path):
                    raw = ctx.schema_document(path)
                    reporter.written_errors(path, raw)
                    reporter.schema_violations(EVENT_META, raw, path, "SL-EVT-016")
            continue
        name, major = match[1], int(match[2])
        # The ID comes from the path, so references to an event whose schema cannot be read do not dangle.
        id_ = f"event:{ns}/{name}"
        majors[id_].add(major)
        reporter.define(path, id_)
        # Namespaced, so two namespaces may declare the same <entity>.<action>.
        folder = Path("events/fixtures") / ns / f"{name}.v{major}"
        folders.add(folder)
        # What the history checks below need, in case this schema cannot be read or checked.
        schema, errors, usable, state = None, False, None, None
        with reporter.reading(path):
            if path not in ctx.link_targets and not Path(os.path.realpath(root / path)).is_relative_to(root):
                raise Invalid("resolves outside the estate", code="SL-READ-004")
            raw = ctx.schema_document(path)
            problems = reporter.written_errors(path, raw)
            errors = bool(problems)
            if not isinstance(raw, dict):
                if errors:
                    at, message = problems[0]
                    raise Invalid(message, str(path), "SL-EVT-002", at or None)
                raise Invalid("an event needs an object with an x-event block", code="SL-EVT-016", path="")
            meta = raw.get("x-event")
            reporter.schema_violations(EVENT_META, raw, path, "SL-EVT-016", lambda error:
                                       list(error.path) in (["x-event", "status"], ["x-event", "concept"]) or
                                       list(error.path) == ["x-event"] and error.validator == "required"
                                       and error.message == "'status' is a required property")
            if isinstance(meta, dict):
                state = meta.get("status")
                reporter.require(state in ("draft", "active", "retired"), "SL-EVT-013", path,
                                 "must be draft, active or retired", "x-event.status")
            # Each schema the event inlines, where it is written: its own and the shared definitions it reaches.
            reached = []
            if not errors:
                schema = resolved(path, read, root, visit=lambda *node: reached.append(node), documents=ctx.schema_documents)
                errors = reporter.unusable(path, schema, raw, reached)
            else:
                # Naming, references and fixture parsing still give useful diagnostics against an invalid schema.
                schema = raw
                with reporter.reading(path):
                    try:
                        if all(at for at, _ in problems):
                            resolved(path, read, root, visit=lambda *node: reached.append(node), documents=ctx.schema_documents)
                    except Invalid as error:
                        if not (error.code == "SL-EVT-002" and error.file == str(path) and
                                any(at == error.path for at, _ in problems)):
                            raise
            title = schema.get("title")
            canonical = f"{ns}.{name}"
            reporter.require(title == canonical, "SL-EVT-003", path, f"title must be {canonical}")
            reporter.require((not isinstance(title, str) or len(title) <= 63) and len(canonical) <= 63 and re.fullmatch(NS, ns), "SL-EVT-004", path,
                             "event name exceeds 63 characters or has an invalid namespace")
            reporter.require(ns != "otel", "SL-EVT-005", path, "reserved event namespace otel")
            action = name.split(".")[-1]
            if action not in verbs:
                reporter.report("SL-EVT-006", path, f"unknown past-tense verb in {name}; if {action} is one, add it to verbs in stringline.yaml",
                                severity="warning")
            usable = None if errors else schema
            ctx.events[id_][major] = title, usable
            ctx.event_files[id_, major] = path
            meta = meta if isinstance(meta, dict) else {}
            for field, kind in (("owner", OWNER), ("producer", "component")):
                if isinstance(meta.get(field), str):
                    reporter.link(path, f"x-event.{field}", meta[field], kind)
            concept = meta.get("concept")
            if "concept" in meta:
                reporter.link(path, "x-event.concept", concept, "concept")
            if isinstance(concept, str) and concept in concepts:
                reporter.require(concepts[concept].get("type") == "EntityType", "SL-ONT-007", path,
                                 "an event concept must be an EntityType", "x-event.concept")
            ctx.event_facts[id_][major] = {"file": str(path), "title": title, "owner": meta.get("owner"),
                                       "producer": meta.get("producer"), "status": meta.get("status")}

            # Event properties are snake_case unless property_names is any; a shared definition only a sink payload
            # uses may keep wire names.
            for file, where, node in reached:
                at = f"{where}/x-personal-data"
                if "x-personal-data" in node and (str(file), at, True) not in names_checked:
                    names_checked.add((str(file), at, True))
                    reporter.require(node["x-personal-data"] in LABELS, "SL-EVT-015", file,
                                     "x-personal-data must be none, indirect or direct", at)
                properties = node.get("properties", {})
                for prop in properties if isinstance(properties, dict) else ():
                    # A key that is no string is reported at the map, as its text may match a string key's.
                    at = f"{where}/properties" + (f"/{escaped(prop)}" if isinstance(prop, str) else "")
                    if (str(file), at, isinstance(prop, str)) not in names_checked:
                        names_checked.add((str(file), at, isinstance(prop, str)))
                        if not isinstance(prop, str):
                            reporter.report("SL-EVT-007", file, "property names must be strings; quote each key (YAML reads "
                                            "unquoted 1, true and null as other types)", at)
                        elif property_names == "snake":
                            reporter.require(re.fullmatch(SEG, prop), "SL-EVT-007", file, f"invalid property name {prop}", at)
            for fixture in visible(root, f"{folder}/*.json"):
                with reporter.reading(fixture):
                    data = json.loads(read(fixture))
                    if fixture.name.endswith(".cloudevent.json"):
                        data = as_mapping(data, "the CloudEvent")
                        for at, message in envelope(data):
                            reporter.report("SL-EVT-014", fixture, message, at)
                        reporter.require(data.get("dataschema") == schema.get("$id") and data.get("type") == f"com.{org}.{title}",
                                         "SL-EVT-008", fixture, "CloudEvents type or dataschema differs from event")
                        data = data["data"]
                    reporter.payload(usable, data, fixture, "SL-EVT-009")
        # A major that was draft at the merge base may change freely, also as it becomes active; one that was not
        # may never become draft again.
        before = None
        if str(path) in history:
            try:
                before = base_status(path)
            except OSError:
                # Git listed it there, so the history checks cannot pass without it.
                reporter.report("SL-READ-004", f"{path} (merge-base)", "Git could not read it at the merge base; run the check again")
        if before == "draft":
            ctx.drafts.add((id_, major))
        if before in ("active", "retired") and state == "draft":
            reporter.report("SL-EVO-006", path, f"was {before} at the merge base and may not become draft; publish a new major",
                            "x-event.status")
        # Outside the schema's own checks, so a schema that cannot be read or checked never hides a removed fixture.
        if str(path) in history and before != "draft":
            # Schemas that cannot validate payloads, here or at the merge base, have no compatibility to compare;
            # the fixtures from the merge base are checked all the same.
            with reporter.reading(path):
                old = reporter.merge_base_schema(path)
                if old is not None and schema is not None and not errors and not any(checker.schema_errors(old)):
                    for change in compatibility(old, schema):
                        reporter.report("SL-EVO-002" if change.review else "SL-EVO-001", path, change.message, change.pointer)
            # A 0.1 base kept a major's fixtures at events/fixtures/<entity>.<action>.v<major>/ and checked them
            # against that major in every namespace; each namespace keeps them as its own history.
            legacy = f"events/fixtures/{name}.v{major}/"
            for original in sorted(p for p in history if p.startswith((f"{folder}/", legacy)) and p.endswith(".json")):
                moved = original.startswith(legacy)
                fixture = folder / original.removeprefix(legacy) if moved else Path(original)
                if not (root / fixture).is_file():
                    reporter.report("SL-EVO-004", fixture, "removed historical fixture" +
                                    (f" ({original} at the merge base)" if moved else ""))
                previous = checker.git("show", f"{base}:./{original}", text=False, root=root)
                # An unchanged fixture is checked, or reported unreadable, where it is read above; the merge-base
                # version of one that cannot be read is checked all the same.
                try:
                    changed = not (root / fixture).is_file() or (root / fixture).read_bytes() != previous
                except OSError:
                    changed = True
                if changed:
                    with reporter.reading(f"{original} (merge-base)"):
                        data = json.loads(previous.decode("utf-8"))
                        reporter.payload(usable, data["data"] if original.endswith(".cloudevent.json") else data,
                                         original + " (merge-base)", "SL-EVO-005")

    # A fixture no event major reads, such as one at the 0.1 path without a namespace, would pass unchecked.
    for fixture in visible(root, "events/fixtures/**/*.json"):
        reporter.require(fixture.parent in folders, "SL-EVT-010", fixture,
                         "no event major reads this fixture; use events/fixtures/<namespace>/<entity>.<action>.v<major>/")

    for removed in sorted(history - current):
        match = EVENT_FILE.fullmatch(Path(removed).name)
        # Only events/<namespace>/ holds event majors; a file nested deeper never was one.
        if match and len(Path(removed).parts) == 3:
            try:
                draft = base_status(removed) == "draft"
            except OSError:
                draft = False
            reporter.require(draft, "SL-EVO-003", removed, "removed event major")
            if draft:
                ctx.drafts.add((f"event:{Path(removed).parent.name}/{match[1]}", int(match[2])))
    return majors
