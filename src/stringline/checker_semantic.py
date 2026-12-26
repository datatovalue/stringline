"""Check ontologies, context pages and semantic models."""
import re
from pathlib import Path
from urllib.parse import unquote

import yaml

from .checker import CheckContext, NS, OSSIE, OWNER, Reporter, SEG, hidden, reference, visible
from .diagnostics import SafeLoader, SchemaLoader, as_mapping


BUILTINS = {"Any", "Boolean", "Date", "DateTime", "Decimal", "Float", "Integer", "String"}


def snake_case(name):
    """Convert a PascalCase concept name to snake_case."""
    words = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", words).lower()


def pascal_case(name):
    """Convert the dot-separated snake_case segments of a concept ID to PascalCase."""
    return "".join(word.capitalize() for word in re.split(r"[._]", name))


def identifying_roles(concept, names):
    """The ordered role concept names of each identifier, or None if any is missing or unreadable."""
    roles = {}
    relationships = concept.get("relationships", [])
    if not isinstance(relationships, list):
        return None
    for relationship in relationships:
        name = relationship.get("name") if isinstance(relationship, dict) else None
        if not isinstance(name, str) or name not in names:
            continue
        players = relationship.get("roles")
        if name in roles or not isinstance(players, list) or not players:
            return None
        if not all(isinstance(role, dict) and isinstance(role.get("concept"), str) for role in players):
            return None
        roles[name] = [role["concept"] for role in players]
    return roles if names == roles.keys() else None


def relative_links(body):
    """CommonMark links, including reference links, outside code spans and blocks."""
    from markdown_it import MarkdownIt

    # CommonMark can read a one-word OKF footnote as a link reference definition.
    for block in MarkdownIt("commonmark", {"store_labels": True}).parse(body):
        for token in block.children or ():
            if token.type == "link_open" and not token.meta.get("label", "").startswith("^"):
                href = token.attrGet("href")
                target = re.split(r"[?#]", href, maxsplit=1)[0]
                if target and not re.match(r"/|[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                    yield unquote(target)


def check_ontology(ctx: CheckContext) -> tuple[list[Path], dict, dict[str, str]]:
    reporter = Reporter(ctx)
    root, read, org = ctx.root, ctx.read, ctx.org
    owner_key, stub_key = f"x-{org}-owner", f"x-{org}-concept"
    # glob() silently skips an unreadable directory. An unreadable ontology must not turn its pages back into
    # standalone definitions. A missing semantic/ is normal for an estate that has not adopted this layer.
    semantic = Path("semantic")
    documents = []
    listed_semantic = False

    with reporter.reading(semantic):
        if not ((root / semantic).exists() or (root / semantic).is_symlink()) or reporter.inside_estate(semantic):
            try:
                documents = sorted(path for entry in (root / semantic).iterdir() if not hidden(path := entry.relative_to(root)))
            except FileNotFoundError:
                if (root / semantic).is_symlink():
                    raise
            listed_semantic = True
    ontologies = {path.name.removesuffix(".ontology.yaml"): path for path in documents
                  if path.name.endswith(".ontology.yaml")}
    concepts, stubs = {}, []
    concept_owners, concept_pages = {}, {}

    derived_concepts = set()

    def check_population(path, ns, doc, prefix=""):
        rows = doc.get("concept_mappings")
        if isinstance(rows, list):
            for i, row in enumerate(rows):
                if isinstance(row, dict) and "object_mappings" in row:
                    name = row.get("concept")
                    if isinstance(name, str) and (ns, name) in derived_concepts:
                        reporter.report("SL-ONT-006", path, f"{name} already derives its population through derived_by",
                                        f"{prefix}concept_mappings[{i}].object_mappings")

    for ns, path in ontologies.items():
        with reporter.reading(path):
            if not re.fullmatch(NS, ns):
                reporter.report("SL-ONT-001", path, "name the file semantic/<namespace>.ontology.yaml")
                continue
            if not reporter.inside_estate(path):
                continue
            doc = as_mapping(ctx.load(path), "the document")
            reporter.require(doc.get("name") == ns, "SL-ONT-001", path, f"ontology name must match {ns}", "name")
            annotations = as_mapping(doc.get("annotations", {}), "annotations")
            owner = annotations.get(owner_key)
            if owner_key in annotations:
                reporter.link(path, f"annotations.{owner_key}", owner, OWNER)
            else:
                reporter.report("SL-ONT-002", path, "the ontology needs a default owner", f"annotations.{owner_key}")
            if not isinstance(doc["concepts"], list):
                reporter.report("SL-READ-005", path, "expected a list of concepts", "concepts")
                continue
            for i, concept in enumerate(doc["concepts"]):
                at = f"concepts[{i}]"
                with reporter.reading(path, at):
                    concept = as_mapping(concept, at)
                    name = concept.get("name")
                    snake = snake_case(name) if isinstance(name, str) and name.isascii() and len(name) <= 63 else ""
                    pascal = pascal_case(snake)
                    valid_id = bool(re.fullmatch(SEG, snake)) and len(snake) <= 63
                    if not valid_id or name != pascal:
                        suggested = snake_case(pascal) if valid_id else ""
                        usable = (bool(re.fullmatch(SEG, suggested)) and len(suggested) <= 63
                                  and pascal_case(suggested) == pascal)
                        hint = f"; use {pascal}" if usable else ""
                        reporter.report("SL-ONT-003", path, f"expected PascalCase with a reversible snake_case ID{hint}", f"{at}.name")
                        continue
                    annotations = as_mapping(concept.get("annotations", {}), f"{at}.annotations")
                    if concept.get("derived_by"):
                        derived_concepts.add((ns, name))
                    if owner_key in annotations:
                        reporter.link(path, f"{at}.annotations.{owner_key}", annotations[owner_key], OWNER)
                    if stub_key in annotations:
                        target = annotations[stub_key]
                        field = f"{at}.annotations.{stub_key}"
                        reporter.link(path, field, target, "concept")
                        parts = reference(target)
                        if parts and parts[0] == "concept" and len(parts[2]) <= 63:
                            expected = pascal_case(parts[2])
                            hint = f"; name it {expected}" if expected != name else ""
                            if parts[1] == ns or expected != name:
                                reporter.report("SL-ONT-005", path, f"a stub must name the same concept in another namespace{hint}", field)
                            else:
                                stubs.append((ns, at, concept, target))
                    elif name not in BUILTINS:
                        id_ = f"concept:{ns}/{snake}"
                        reporter.define(path, id_)
                        concepts[id_] = concept
                        concept_owners[id_] = annotations.get(owner_key, owner)

            embedded = doc.get("ontology_mappings")
            if isinstance(embedded, list):
                for i, mapping in enumerate(embedded):
                    if isinstance(mapping, dict):
                        check_population(path, ns, mapping, f"ontology_mappings[{i}].")

    # Resolve stubs after reading every ontology, including targets that sort after their stubs.
    bindings = ({(reference(id_)[1], concept["name"]): id_ for id_, concept in concepts.items()}
                | {(ns, stub["name"]): target for ns, _, stub, target in stubs})
    for ns, at, stub, target in stubs:
        path = ontologies[ns]
        target_ns = reference(target)[1]

        def verify_names(names, field):
            for name in names:
                if name in BUILTINS:
                    continue
                expected = bindings.get((target_ns, name))
                if expected is None or bindings.get((ns, name)) != expected:
                    reporter.report("SL-ONT-005", path, f"{name} must resolve to the concept used by {target}", f"{at}.{field}")

        source = concepts.get(target)
        parents = stub.get("extends", [])
        expected_parents = source.get("extends", []) if source is not None else None
        if not isinstance(parents, list) or not all(isinstance(name, str) for name in parents):
            reporter.report("SL-ONT-005", path, "extends must be a list of concept names", f"{at}.extends")
        elif source is not None and parents != expected_parents:
            reporter.report("SL-ONT-005", path, f"{target} declares extends {expected_parents!r}", f"{at}.extends")
        else:
            verify_names(parents, "extends")
        if source is None:
            if "identify_by" in stub:
                reporter.report("SL-ONT-005", path, f"cannot verify identify_by without an ontology defining {target}", f"{at}.identify_by")
            continue
        expected_type = source.get("type")
        reporter.require(isinstance(stub.get("type"), str) and stub["type"] == expected_type, "SL-ONT-005", path,
                         f"{target} declares type {expected_type!r}", f"{at}.type")
        if "identify_by" in stub:
            names = stub["identify_by"]
            if "identify_by" not in source:
                hint = "; the identifier is inherited through extends" if expected_parents else ""
                reporter.report("SL-ONT-005", path, f"omit identify_by because {target} declares none{hint}", f"{at}.identify_by")
            elif not isinstance(names, list) or not all(isinstance(name, str) for name in names) or names != source["identify_by"]:
                reporter.report("SL-ONT-005", path, f"{target} declares identify_by {source['identify_by']!r}", f"{at}.identify_by")
            else:
                identifiers = set(names)
                roles = identifying_roles(stub, identifiers)
                expected_roles = identifying_roles(source, identifiers)
                if roles is not None and roles == expected_roles:
                    verify_names((name for players in roles.values() for name in players), "relationships")
                else:
                    reporter.report("SL-ONT-005", path, f"expected identifying role concepts {expected_roles!r} from {target}",
                                    f"{at}.relationships")

    mapping_files = {path.name.removesuffix(".mapping.yaml"): path for path in documents
                     if path.name.endswith(".mapping.yaml")}
    for ns, path in mapping_files.items():
        with reporter.reading(path):
            if not re.fullmatch(NS, ns):
                reporter.report("SL-ONT-006", path, "name the file semantic/<namespace>.mapping.yaml")
                continue
            if not reporter.inside_estate(path):
                continue
            doc = as_mapping(ctx.load(path), "the document")
            check_population(path, ns, doc)
            reporter.require(doc.get("name") == ns, "SL-ONT-006", path, f"mapping name must match {ns}", "name")
            for key, expected in (("ontology_ref", {"name": ns, "iri": f"./{ns}.ontology.yaml"}),
                                  ("semantic_model_ref", {"name": ns, "iri": f"./{ns}.ossie.yaml"})):
                reporter.require(doc.get(key) == expected, "SL-ONT-006", path, f"must name {ns} at {expected['iri']}", key)
                sibling = path.with_name(expected["iri"][2:])
                reporter.require(sibling in documents and (root / sibling).is_file(), "SL-ONT-006", path,
                                 f"missing sibling {sibling}", key)

    for path in visible(root, "context/*/*.md"):
        ns = path.parent.name
        id_ = f"concept:{ns}/{path.stem}"
        if listed_semantic:
            if ns not in ontologies:
                reporter.define(path, id_)
            elif id_ in concept_owners:
                concept_pages[id_] = str(path)
            else:
                reporter.report("SL-ONT-004", path, f"{ontologies[ns]} does not declare {id_} as a local concept")
        with reporter.reading(path):
            parts = re.split(r"^---[ \t]*$", read(path), maxsplit=2, flags=re.MULTILINE)
            has_frontmatter = len(parts) == 3 and not parts[0]
            reporter.require(has_frontmatter, "SL-CTX-001", path, "missing OKF frontmatter")
            if has_frontmatter:
                # The frontmatter keeps the newline after the opening ---, so its YAML lines are the file's lines.
                meta = as_mapping(yaml.load(parts[1], Loader=SafeLoader), "the frontmatter")
                page_type = meta.get("type")
                reporter.require(isinstance(page_type, str) and page_type.strip(), "SL-CTX-002", path,
                                 "OKF frontmatter type must be a non-blank string", "type")
                body = parts[2]
                description = meta.get("description")
                reporter.require(body.strip() or isinstance(description, str) and description.strip(), "SL-CTX-004", path,
                                 "add a description in the frontmatter or a body after it")
                for target in relative_links(body):
                    # A linked repository may have only the estate subtree. Never block sync on a page link.
                    try:
                        (root / path.parent / target).stat()
                    except (OSError, ValueError) as error:
                        problem = "missing" if isinstance(error, FileNotFoundError) else "cannot check"
                        shown = target if target.isprintable() else repr(target)
                        reporter.report("SL-CTX-005", path, f"{problem} link target {shown}", severity="warning")
                if (listed_semantic and ns not in ontologies) or owner_key in meta:
                    reporter.link(path, owner_key, meta.get(owner_key), OWNER)
                    if id_ in concept_owners and concept_owners[id_] is not None:
                        reporter.require(meta[owner_key] == concept_owners[id_], "SL-ONT-004", path,
                                         "page owner differs from the ontology concept owner", owner_key)
    return documents, concepts, concept_pages


def check_semantic(ctx: CheckContext, documents: list[Path], identifier: str) -> None:
    reporter = Reporter(ctx)
    for path in (path for path in documents if path.name.endswith(".ossie.yaml")):
        ns = path.name.removesuffix(".ossie.yaml")
        # Every ID the model derives starts with the file name, so one that is no namespace is the one problem.
        canonical_ns = re.fullmatch(NS, ns)
        if not canonical_ns:
            reporter.report("SL-SEM-001", path, f"{ns} is not a namespace ({NS}); name the file semantic/<namespace>.ossie.yaml "
                            "and the model after its namespace")
        with reporter.reading(path):
            if not reporter.inside_estate(path):
                continue
            doc = ctx.load(path, SchemaLoader)
            if canonical_ns and isinstance(doc, dict) and "name" in doc:
                reporter.require(doc["name"] == ns, "SL-SEM-001", path, f"Ossie model name must match {ns}")
            errors = reporter.schema_violations(OSSIE, doc, path, "SL-SEM-002",
                                                lambda error: canonical_ns and error.validator == "type" and list(error.path) == ["name"])
            if errors is None or errors or not canonical_ns:
                continue

            def extensions(node, where):
                """The data of each of node's nonportable extensions that carry this estate's vendor name."""
                for j, extension in enumerate(node.get("nonportable_extensions", [])):
                    if extension.get("vendor_name") == identifier:
                        at = f"{where}.nonportable_extensions[{j}].data"
                        yield at, as_mapping(extension.get("data"), at)

            def metric(where, name, node):
                reporter.define(path, f"metric:{ns}/{name}")
                for at, data in extensions(node, where):
                    for field, kind in (("concept", "concept"), ("owner", OWNER)):
                        value = data.get(field)
                        if field == "owner" and (value is None or isinstance(value, str) and not value.strip()):
                            reporter.report("SL-REF-002", path, "missing owner; expected group:default/<name> or "
                                            "user:default/<name>", f"{at}.owner")
                        else:
                            reporter.link(path, f"{at}.{field}", value, kind)

            # An agent reader takes each dataset's three-part identifier as where dataset:<model>/<dataset> lives, and
            # reads the model's top-level metrics against them.
            identifiers = []
            for i, node in enumerate(doc.get("metrics", [])):
                if "ai_context" in node and not isinstance(node["ai_context"], dict):
                    ctx.reader_unreadable.append((path, f"metrics[{i}].ai_context"))
            for i, dataset in enumerate(doc.get("datasets", [])):
                source = dataset.get("source")
                if not isinstance(source, dict):
                    ctx.reader_unreadable.append((path, f"datasets[{i}].source"))
                parts = source.get("identifier") if isinstance(source, dict) else None
                if isinstance(parts, list) and len(parts) == 3:
                    parts = tuple(map(str, parts))
                    ctx.ossie_sources[f"dataset:{ns}/{dataset['name']}"].add(parts)
                    identifiers.append(".".join(parts))
            ctx.metric_nodes.extend((path, f"metrics[{i}]", node, identifiers) for i, node in enumerate(doc.get("metrics", [])))
            for i, dataset in enumerate(doc.get("datasets", [])):
                # A dataset is the model's own unless its extensions name datasets of another namespace; each is checked.
                targets = [(f"{at}.dataset", data["dataset"]) for at, data in extensions(dataset, f"datasets[{i}]")
                           if "dataset" in data]
                for target in targets or [(f"datasets[{i}].name", f"dataset:{ns}/{dataset['name']}")]:
                    reporter.link(path, *target, "dataset")
                # Dataset metric names are unique only within their dataset.
                for j, node in enumerate(dataset.get("metrics", [])):
                    metric(f"datasets[{i}].metrics[{j}]", f"{dataset['name']}.{node['name']}", node)
            for i, node in enumerate(doc.get("metrics", [])):
                metric(f"metrics[{i}]", node["name"], node)
