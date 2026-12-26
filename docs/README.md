# Quickstart

Create an estate, declare one event, and watch a breaking change fail. It
takes about ten minutes.

An **estate** is a Git repository that declares your organization's data:
events, datasets, metrics, owners and access policies, as plain text on open
standards. Stringline checks that the declarations agree with each other.

## Before you start

You need Git, [uv](https://docs.astral.sh/uv/) and Make.

## 1. Create the estate

```sh
uv tool install stringline==0.4.1
stringline init my-estate
cd my-estate
git init
```

`init` writes the folder layout, a `Makefile`, a GitHub Actions workflow, an
`AGENTS.md` and the skill for coding agents. In a repository you already
have, run `stringline init .` instead: it adds the files you lack and never
overwrites one.

## 2. Name your organization

Open `stringline.yaml` and set `org`. This page uses `acme`:

```yaml
org: "acme"
```

In your own estate, use your GitHub organization, lowercase and quoted. Then
write it instead of `acme` in `CODEOWNERS`, where the team must exist.

## 3. Declare an event

An event names its owner and the service that produces it. Declare both first.

![Diagram: events/shop/order.placed.v1.schema.yaml defines event:shop/order.placed, references group:default/shop in org/catalog-info.yaml, component:shop/checkout in services/shop.checkout/catalog-info.yaml and concept:shop/order in context/shop/order.md, and is checked alongside basic.json and CODEOWNERS.](images/quickstart-event.svg)

The team and the system it runs, in `org/catalog-info.yaml`:

```yaml
apiVersion: backstage.io/v1alpha1
kind: Group
metadata:
  namespace: default
  name: shop
spec:
  type: team
  children: []
---
apiVersion: backstage.io/v1alpha1
kind: System
metadata:
  namespace: shop
  name: shop
spec:
  owner: group:default/shop
```

The service, in `services/shop.checkout/catalog-info.yaml`:

```yaml
apiVersion: backstage.io/v1alpha1
kind: Component
metadata:
  namespace: shop
  name: checkout
spec:
  type: service
  lifecycle: production
  owner: group:default/shop
  system: system:shop/shop
```

Now the event, in `events/shop/order.placed.v1.schema.yaml`. It is a JSON
Schema with an `x-event` block:

```yaml
$schema: https://json-schema.org/draft/2020-12/schema
$id: https://schemas.acme.example/events/shop/order.placed/v1.json
title: shop.order.placed
description: A customer order was confirmed.
x-event:
  category: domain
  owner: group:default/shop
  producer: component:shop/checkout
  status: active
type: object
required: [order_id, total_minor, placed_at]
properties:
  order_id: {type: string, minLength: 1}
  total_minor: {type: integer, minimum: 0}
  placed_at: {type: string, format: date-time}
```

One example payload, in `events/fixtures/shop/order.placed.v1/basic.json`:

```json
{
  "order_id": "order-100",
  "total_minor": 2495,
  "placed_at": "2026-12-16T08:30:00Z"
}
```

Last, add the team to `CODEOWNERS`, so GitHub asks it to review changes:

```text
* @acme/shop
```

## 4. Declare a dataset

Put one Open Data Contract Standard (ODCS) contract in
`contracts/shop/orders.odcs.yaml`:

```yaml
apiVersion: v3.2.0
kind: DataContract
id: dataset:shop/orders
domain: shop
name: orders
version: 1.0.0
status: active
customProperties:
  - {property: owner, value: 'group:default/shop'}
  - {property: sourceEvent, value: 'event:shop/order.placed'}
schema:
  - name: orders
    properties:
      - {name: order_id, logicalType: string, required: true}
```

## 5. Check it

```sh
stringline check
```

```text
note: SL-GIT-001 no Git history; breaking-change checks skipped
check: 5 definitions; typed references, sink fixtures and CODEOWNERS passed; event compatibility not confirmed: no Git history; breaking-change checks skipped (SL-GIT-001)
```

Each `group:`, `component:` and `event:` you wrote points at one of the
five declarations, the payload matches the schema, and `CODEOWNERS` agrees
with the owners. A note above that line says there is no
Git history yet, so no schema is compared with an earlier commit. Commit:

```sh
git add -A
git commit -m "Declare shop.order.placed"
```

## 6. Break it

In the event file, change the producer to `component:shop/checkout_v2`,
delete the `total_minor` property and take it out of `required`. Then check
again:

```text
$ stringline check
SL-EVO-001 events/shop/order.placed.v1.schema.yaml: removed property total_minor
SL-REF-004 events/shop/order.placed.v1.schema.yaml:x-event.producer: dangling reference component:shop/checkout_v2
```

Two findings, and the command exits 1. Nothing declares `checkout_v2`, and
removing a property breaks consumers of version 1. A breaking change belongs
in a new file, `order.placed.v2.schema.yaml`, next to the old one.

Undo the edit:

```sh
git restore events
```

## 7. Run all checks

```sh
make check
```

`make check` runs `stringline check` for the packaged
schemas, plus OpenAPI and ODCS breaking-change checks and the OpenAPI,
Ossie and Cedar validators. A layer you have not
used yet is skipped. Before running the full check on an estate with OpenAPI
files or Cedar policies, run [`make install-ci`](reference.md#the-makefile)
with `pipx` available. It installs Vacuum and oasdiff for OpenAPI files and
the Cedar CLI for Cedar policies.

CI runs the same target. The workflow that `init` wrote,
`.github/workflows/stringline.yml`, runs it on every pull request and
compares with the target branch.

Once the estate has an `origin` remote, compare with its `main` branch
yourself:

```sh
git fetch origin
make check BASE_REF=origin/main
```

## Next

- [Observe a SQLMesh project](recipes.md#observe-a-sqlmesh-project): compare
  BigQuery models with their contracts without a warehouse connection.
- [Concepts](concepts.md): the layers, IDs and what each check covers.
- The `AGENTS.md` in your estate says where each kind of declaration lives.
  [`examples/commerce`](../examples/commerce/) shows every layer filled in.
- [Linking a repository](linking.md): pin an estate from the repository
  whose code produces or consumes the data.
- [Reference](reference.md): the CLI, `stringline.yaml`, the rules and every
  diagnostic code.
