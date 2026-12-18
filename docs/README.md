# Quickstart

Create an estate, declare one event, and watch a breaking change fail. It
takes about ten minutes.

An **estate** is a Git repository that declares your organization's data:
events, datasets, metrics, owners and access policies, as plain text on open
standards. Stringline checks that the declarations agree with each other.

## Before you start

You need Git, [uv](https://docs.astral.sh/uv/), Make and Node.js (for `npx`).

## 1. Create the estate

```sh
uv tool install stringline==0.1.0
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
write it instead of `acme` in the concept's `x-acme-owner` key and in
`CODEOWNERS` too, where the team must exist.

## 3. Declare an event

An event names its owner, the service that produces it and the business
concept it is about. Declare those three first.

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

The concept, in `context/shop/order.md`:

```markdown
---
type: Business Concept
title: Order
description: A customer's confirmed commitment to buy.
x-acme-owner: group:default/shop
---
An order exists from the moment checkout confirms payment.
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
  concept: concept:shop/order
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
/org/catalog-info.yaml @acme/shop
/services/shop.checkout/ @acme/shop
```

## 4. Check it

```sh
stringline check
```

```text
check: 5 definitions; typed references, event compatibility, sink fixtures and CODEOWNERS passed
```

Each `group:`, `component:` and `concept:` you wrote points at one of the
five declarations, the payload matches the schema, and `CODEOWNERS` agrees
with the owners. A note above that line says there is no
Git history yet, so no schema is compared with an earlier commit. Commit:

```sh
git add -A
git commit -m "Declare shop.order.placed"
```

## 5. Break it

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

## 6. Run all checks

```sh
make check
```

`make check` runs `stringline check` plus the validator of each standard:
Backstage, JSON Schema, OpenAPI, ODCS, Ossie and Cedar. A layer you have not
used yet is skipped. The validators are pinned and fetched on first use,
except two you [install yourself](reference.md#the-makefile): oasdiff once
the estate has an API, and the Cedar CLI once it has policies.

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

- [Concepts](concepts.md): the layers, IDs and what each check covers.
- The `AGENTS.md` in your estate says where each kind of declaration lives.
  [`examples/commerce`](../examples/commerce/) shows every layer filled in.
- [Linking a repository](linking.md): pin an estate from the repository
  whose code produces or consumes the data.
- [Reference](reference.md): the CLI, `stringline.yaml`, the rules and every
  diagnostic code.
