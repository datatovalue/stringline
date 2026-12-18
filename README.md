# Stringline

Declare your data estate in Git: events, data contracts, an ontology, metrics,
owners and access policies on open standards, checked in CI.

v0.1.0 · [stringline.org](https://stringline.org)

![Diagram: A data estate in Git declares events, owners, services, concepts, contracts, ontology, metrics, sinks and policies joined by typed IDs; on a pull request, make check runs stringline check and pinned validators offline against the merge base, passing clean changes and failing broken references or breaking schema edits with stable diagnostic codes.](docs/images/overview.svg)

- **Open standards, pinned.** No new schema language and no platform to run.
  The layers use existing standards at pinned versions: Backstage, JSON
  Schema, CloudEvents, ODCS, Apache Ossie (ontology, mappings and metrics),
  OpenAPI and Cedar. Only sink profiles are Stringline's own format.
- **Checked in CI.** A broken reference, a catalog owner that differs from
  `CODEOWNERS`, an invalid example payload or a breaking schema change fails
  the pull request.
- **For people and agents.** YAML and Markdown read well in review. A skill
  and an `AGENTS.md` block tell coding agents to declare a data change before
  they write the code.

## Quickstart

You need Git, [uv](https://docs.astral.sh/uv/), Make and Node.js (for `npx`).

```sh
uvx stringline@0.1.0 init my-estate
cd my-estate && git init && make check
```

The [quickstart](docs/README.md) goes on to declare a first event and break
it, in about ten minutes.

## Example

An event names its owner, its producer and its concept by ID. From
[`examples/commerce`](examples/commerce/):

```yaml
# events/commerce/order.placed.v1.schema.yaml, trimmed
title: commerce.order.placed
x-event:
  owner: group:default/commerce
  producer: component:commerce/checkout
  concept: concept:commerce/order
```

Each ID must resolve to one declaration of the right kind. A pull request that
renames the producer and drops a property fails `stringline check` with three
errors:

```text
SL-EVO-001 events/commerce/order.placed.v1.schema.yaml: removed property shipping_minor
SL-SNK-015 sinks/bigquery.yaml:mappings[0].fields[5]: copies 'shipping_minor', which event:commerce/order.placed v1 does not declare
SL-REF-004 events/commerce/order.placed.v1.schema.yaml:x-event.producer: dangling reference component:commerce/checkout_v2
```

Stringline checks declarations, not running code. See the
[limits](docs/concepts.md#limits).

## Docs

Read them on [stringline.org/docs](https://stringline.org/docs/), or here.

- [Quickstart](docs/README.md): create an estate and declare a first event
- [Concepts](docs/concepts.md): the layers, IDs, checks and limits
- [Linking a repository](docs/linking.md): pin an estate from the code that
  uses it
- [Reference](docs/reference.md): the CLI, `stringline.yaml`, the rules and
  every diagnostic code
- [Versioning](docs/versioning.md): what a release may change, and how to
  upgrade
- [Changelog](CHANGELOG.md)

## License

Stringline's code is [MIT](LICENSE). Vendored schemas and Ossie's validator
are Apache-2.0; see the [vendor notices](src/stringline/data/vendor/).
