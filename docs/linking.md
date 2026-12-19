# Linking a repository

A repository whose code produces or consumes data links the estate. It pins
one commit of the estate, lists what its code uses, and keeps a copy of those
declarations. When you move the pin, its CI fails if a listed event is
retired or a listed column is gone.

```yaml
# stringline.yaml in the code repository
stringline: "0.2"
estate: acme/data-estate@4f1c0c7e9a3b5d2f8e6c1a0b7d9e3f5a2c4b6d8e
component: component:shop/checkout
uses:
  - {event: event:shop/order.placed, major: 1}
  - {dataset: dataset:shop/orders, columns: [order_id, total_minor]}
```

![Diagram: A code repository pins a 40-character estate commit SHA in stringline.yaml; stringline sync writes stringline.lock.json and flattened event schemas under stringline/events/; stringline check verifies listed uses offline while your test suite validates application payloads against the synced schemas.](images/linking.svg)

## Set it up

1. Write `stringline.yaml` as above.

   - `estate` is `<owner>/<repo>@<commit SHA>`, with the full 40-character
     SHA. Branches, tags and short SHAs are refused.
   - `component` is optional: the estate component this repository is.
   - `uses` lists each event major and each dataset the code produces or
     consumes. For a dataset, list the columns the code reads.

2. Add a `.gitattributes`, so a checkout keeps the synced files byte for
   byte:

   ```text
   stringline.lock.json text eol=lf
   stringline/** text eol=lf
   stringline/contracts/** -text
   ```

3. Sync and check. **`sync` deletes every other file below
   `stringline/events/` and `stringline/contracts/`**, untracked and hidden ones too, so first move out
   anything you want to keep.

   ```sh
   stringline sync
   stringline check
   ```

   ```text
   sync: estate: acme/data-estate@4f1c0c7e9a3b, definitions: 3, sink mappings: 0
   sync: wrote stringline/events/shop/order.placed.v1.schema.json
   sync: wrote stringline/contracts/shop/orders.odcs.yaml
   sync: wrote stringline.lock.json
   check: 2 uses resolve at acme/data-estate@4f1c0c7e9a3b; code is not compared with the estate
   ```

   `sync` fetches the pinned commit and writes `stringline.lock.json`,
   one JSON Schema per used event major under `stringline/events/` and one
   ODCS contract per used dataset under `stringline/contracts/`. Commit them
   with `stringline.yaml`. If `sync` stops
   partway, run it again. The lock is written last, after the schema and contract files.

   `sync` fails with `SL-SYNC-003` when the estate has an error at the
   pinned commit, such as a personal-data label that is not `none`,
   `indirect` or `direct`. Fix the estate, pin the new commit and sync again.

4. Install the two workflows in `.github/workflows/` and review the diff.

   ```sh
   stringline init --update
   ```

   `stringline-check.yml` runs `stringline check` on every pull request. It
   needs no secret. Require it in a ruleset on your default branch.

   `stringline-sync.yml` runs `stringline sync --check`, which proves that the
   lock and the schema and contract files came from the pinned commit. It runs on pushes to the
   configured branch (`main` by default), weekly and on demand. For a private
   GitHub estate, set up the read-only token as its header describes.

   To install Stringline from a wheel instead of PyPI, commit the
   `.whl` file. In both workflows, set `STRINGLINE_SOURCE` to its path and
   `STRINGLINE_SHA256` to its SHA-256.

5. List `stringline.yaml`, `stringline.lock.json`, `stringline/`, both
   workflows and any committed wheel in `CODEOWNERS`, and require code-owner
   review.

6. Run `stringline agents install --repo .`, so coding agents find the
   estate.

## Use the schemas

Your tests and code read event schemas from `stringline/events/`:

```text
stringline/events/shop/order.placed.v1.schema.json
```

Each file is the event's JSON Schema with every `$ref` resolved, so any JSON
Schema 2020-12 validator can load it. Sync leaves out the top-level `x-event`
block and schema `examples`. Other custom keywords, such as `x-personal-data`,
stay in; a validator that rejects unknown keywords needs them registered.

Do not read `stringline.lock.json` from code. Only Stringline reads it, and
its layout may change in any release.

## Test your producer

Run the producer with a representative input, capture its emitted payload,
and validate it against the JSON Schema for the event major it emits.
Include this test in CI so a producer change, such as dropping a required
field, fails even when the declarations still pass.

When the producer and estate share a repository, run
`stringline export --root ESTATE --to DIR` before the test to use the
working-tree schemas. `SL-LINK-003` warns when Stringline recognizes a
same-repository pin from local Git metadata. Such a pin can keep validating
the older declarations after the working estate changes. For a producer in
another repository, use the schemas from `sync`.

The [producer example](../examples/producer/) runs an emitter and validates
the JSON it prints. Run `make producer` from the Stringline checkout.

## Test a dataset

Where you have warehouse access, follow the [warehouse test recipe](recipes.md#test-against-a-warehouse)
to set up the pinned tool and configure credentials.
Run the contract test against the server named in the synced contract.

The test reads the warehouse. Offline `stringline check` verifies the
contract file's SHA-256 against the lock.

## Move the pin

When the estate changes:

1. Set the new commit SHA in `estate`.
2. Run `stringline sync` and read what it says changed.
3. Run `stringline check`.
4. Commit `stringline.yaml`, the lock and `stringline/` together.

```text
$ stringline sync
sync: estate: acme/data-estate@0d38b0005d35, was acme/data-estate@4f1c0c7e9a3b
  dataset:shop/orders: column total_minor removed
  event:shop/order.placed v1: status active -> retired
sync: wrote stringline/contracts/shop/orders.odcs.yaml
sync: wrote stringline.lock.json

$ stringline check
SL-USE-002 stringline.yaml:uses[0]: event:shop/order.placed v1 is retired at acme/data-estate@0d38b0005d35
SL-USE-001 stringline.yaml:uses[1].columns[1]: dataset:shop/orders has no such column at acme/data-estate@0d38b0005d35
```

Review a removed `uses` entry like a deleted test: only what `uses` lists is
checked.

## What the check covers

`stringline check` in a linked repository reads `stringline.yaml`, the lock
and the schema and contract files. It needs no network and no Git history.

| Exit | Meaning |
| --- | --- |
| 0 | Everything under `uses` is in the lock, and nothing used is retired. |
| 1 | A used dataset lacks a listed column, or a used event major or dataset is retired. Also when `stringline.yaml` cannot be read, pins another Stringline release or sets `org` too. |
| 2 | It could not check: `estate`, `component` or `uses` is wrong, the lock is missing or stale, or a synced schema or contract file was edited. Fix the field, or run `stringline sync`. |

A deprecated dataset (`SL-USE-003`) or a draft event major (`SL-USE-004`)
prints a warning and passes. A draft may change or be removed without a new
major.

## What a link does not prove

- **Only `uses` is protected.** Code is not compared with the estate. Your
  own tests do that, against the schema files. Sync also delivers dataset
  contracts. Testing the warehouse against a contract requires running the
  contract test with warehouse access.
- **A stale pin passes.** Nothing checks for newer estate commits. Two linked
  repositories can pass against different commits.
- **Offline, the lock is taken on trust.** Only `sync --check`, with access to
  the estate, proves it came from the pinned commit. That is why the lock
  sits behind code-owner review.
- **A renamed physical column passes** while the old spelling stays as the
  column's `name`: `uses` accepts [either name](reference.md#datasets). List
  the name your code reads.
- **Events are JSON Schema only.** A schema registry stays the runtime
  source.

## Other estate locations

An estate in a subdirectory, or outside GitHub, takes the long form:

```yaml
estate:
  repo: acme/app            # or url: an https://, ssh:// or file:// URL
  rev: 4f1c0c7e9a3b5d2f8e6c1a0b7d9e3f5a2c4b6d8e
  path: estate
```

`stringline sync --from estate=<clone>` reads the pinned commit from a local
clone instead of fetching it. It reads committed objects only, never the
working tree.
