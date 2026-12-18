---
name: stringline
description: Use before adding or changing anything that produces or consumes data, such as tracking or analytics events, tables, datasets, data contracts, ontology concepts and mappings, metrics, sinks, APIs or schemas.
---

# Stringline

A Stringline estate is a directory, usually a repository root, whose
`stringline.yaml` sets `org`. It declares an organization's events, datasets,
metrics, sinks, APIs and owners, and its CI checks them. A repository whose
`stringline.yaml` sets `estate` instead is linked: it pins an estate at a
commit and lists under `uses` the event majors and datasets its code
produces or consumes. `stringline sync` writes them to `stringline.lock.json`,
each used event major's JSON Schema to `stringline/events/` and each used
dataset's ODCS contract to `stringline/contracts/`. Declare a
change in the estate before code produces or consumes it.

1. Find the estate: this repository if a `stringline.yaml` that sets `org`
   sits at its root or in a subdirectory; run the estate's commands in that
   directory. If it sets `estate`, the estate is the repository named there, in
   its `path` if one is given. Otherwise use the one this repository's
   `AGENTS.md` or README names. If none is named, ask which estate to use; do
   not create one unasked.
2. Look it up: in the estate, `make index` runs `stringline index`, which
   prints declared IDs and their incoming references as JSON. Reuse an
   existing ID, such as `event:commerce/order.placed`, before adding one. In
   a linked repository, `stringline index` lists what `uses` names; read
   event schemas from `stringline/events/` and dataset contracts from
   `stringline/contracts/`, never from the lock, and look up
   anything `uses` does not list in the estate.
3. Declare it: the estate's `AGENTS.md` says which file each kind lives in and
   how to name it. Add or change the declaration and its fixtures on an estate
   branch. When an event references an ontology concept, read its relationship
   sentences in `semantic/<namespace>.ontology.yaml` and declare any new entity
   there before the event.
4. Implement the producer or consumer against that declaration.
5. Check: run the estate's `make check` as its `AGENTS.md` says. It runs
   `stringline check` and the external validators. Fix every failure.
   After editing `semantic/`, run `stringline check --full` for Ossie's mapping checks against semantic model fields.
6. In a linked repository, once the estate change is merged, set its commit
   SHA in `estate` and keep `uses` current with what the code produces or
   consumes. Run `stringline sync`, read what it says changed, then run
   `stringline check`. Commit `stringline.yaml`, `stringline.lock.json` and
   `stringline/` together. Never edit the lock, schema files or contract files by hand.

## Not checked automatically yet

- Nothing compares code with the estate. A producer can send, and a consumer
  can read, fields the estate does not declare. Compare them yourself and name
  the declaration IDs in the pull request. In a linked repository,
  `stringline check` covers only what `uses` lists.
- An estate cannot reference another estate; keep `external: {}`.
- Offline, nothing proves that the lock, schema files and contract files came from the
  pinned commit. `stringline sync --check` derives them again; it needs read
  access to the estate.
- Sink mappings: the output and an event input are validated against their
  schemas; a dataset input is checked for known columns. Under
  `property_transform: identity` the pair must also be equal as JSON. Omit
  the transform for schema checks alone. Stringline runs no adapter.
  An event mapping's `fields` lists the `[source, target]` pairs the sink
  copies unchanged: only those are compared, in each fixture pair whose
  `input.json` holds the source. A pair no fixture pair of the mapping
  exercises is a warning. What a sink computes, defaults or drops is not
  checked.
- Personal data: `x-personal-data` and `personalData` must be `none`,
  `indirect` or `direct`. A column without a label is `unassessed`, never
  `none`. An `indirect` or `direct` event property may not land in a column
  labelled lower or not labelled, but that is checked only where an event
  mapping lists the property in `fields` and names the dataset in `lands_in`.
  The property's strongest label counts: its own, that of a definition it
  refers to and, under `anyOf` or `oneOf`, the highest among the branches.
- Sink changes: without the `schema-change-reviewed` label, every payload
  schema change beyond descriptions and other annotations fails, and so does
  a mapping that names another payload schema or drops one, a `fields` list
  with a pair added, removed or retargeted, and a sink that was off at the
  merge base and is turned on. A mapping whose event major was `draft` at the
  merge base may change both freely. A new mapping or a new sink profile has
  nothing to compare with, and a payload schema no mapping names any more is
  not compared. Nothing under `sinks/` may be a symbolic link.
- Cedar: `stringline check` checks policy IDs and references; `make check`
  needs the Cedar CLI to validate and format-check policies, and `CEDAR=false`
  skips only that.
- JSON Schema: a `$ref` reaches only `#/$defs/<name>`,
  `events/_shared.schema.yaml` or `events/_shared/`; `$anchor`, `$dynamicRef`,
  `$dynamicAnchor`, `$recursiveRef`, `$id` or `$schema` below the root,
  `definitions` and other references fail. Flatten schemas that use them.
