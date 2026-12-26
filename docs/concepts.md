# Concepts

## The estate

An estate is one Git repository, or one directory in it, with a
`stringline.yaml` at its root. Each kind of declaration has its own folder
and, except for sinks, its own open standard:

```text
my-estate/
├── stringline.yaml     the Stringline release and your GitHub organization
├── org/                teams, users, domains and systems
├── services/           services and their HTTP APIs
├── context/            business concepts, in Markdown
├── events/             event schemas and example payloads
├── contracts/          datasets and their columns
├── semantic/           ontology, mappings and metrics
├── sinks/              what each analytics destination receives
├── policies/           access policies
├── CODEOWNERS          who reviews what
├── AGENTS.md           where each kind lives, for people and coding agents
└── Makefile            make check, the same target CI runs
```

One estate per organization works best. Code stays in its own repositories,
which [link the estate](linking.md).

## Layers

Adopt only the layers you need. A layer with no files is skipped.

![Diagram: The layers of a Stringline estate—Ownership, Services and APIs, Business context, Events, Data contracts, Ontology and Metrics, Analytics sinks, Access policy and Agent map—their open standards, and the typed ID references between them.](images/layers.svg)

| Layer | Folder | Standard | Adopt when |
| --- | --- | --- | --- |
| Ownership | `org/`, `CODEOWNERS` | Backstage catalog (checked by Stringline) | Always |
| Services and APIs | `services/` | Backstage catalog (checked by Stringline), OpenAPI 3.1 | A service produces data or has an HTTP API |
| Business context | `context/` | Markdown with frontmatter, Open Knowledge Format (OKF) v0.3 | People or agents need shared definitions |
| Events | `events/` | JSON Schema 2020-12, CloudEvents 1.0 | You emit business events |
| Data contracts | `contracts/` | Open Data Contract Standard (ODCS) v3.2.0 | A dataset crosses a team boundary |
| Ontology | `semantic/` | Apache Ossie | Events and datasets need a common vocabulary |
| Metrics | `semantic/` | Apache Ossie | A second consumer must compute the same number |
| Analytics sinks | `sinks/` | Stringline's own sink profiles, with optional fixture pairs for copies | Events or datasets feed a vendor tool |
| Access policy | `policies/` | Cedar | An application evaluates the policy |
| Agent map | `AGENTS.md` | `AGENTS.md` and the `stringline` skill | Always |

[`examples/commerce`](../examples/commerce/) is a small estate that uses
every layer.

## IDs and references

An ID names a declaration:

```text
<kind>:<namespace>/<name>

event:commerce/order.placed
dataset:commerce/orders
group:default/commerce
```

IDs carry no version. `event:commerce/order.placed` covers `v1` and `v2` of
that event.

A declaration points at another by its ID. This event names its owner, its
producer and its concept:

```yaml
x-event:
  owner: group:default/commerce
  producer: component:commerce/checkout
  concept: concept:commerce/order
```

Each reference must resolve to exactly one declaration of the right kind. A
typo, a rename or a deleted file fails the check. The
[reference](reference.md#references) lists every field that holds an ID.

`stringline index` prints every ID with the files that define it and the
fields that point at it. One entry:

```json
"event:commerce/order.placed": {
  "definitions": [
    "events/commerce/order.placed.v1.schema.yaml"
  ],
  "referenced_by": [
    "contracts/commerce/orders.odcs.yaml:customProperties[1].value (sourceEvent)",
    "sinks/bigquery.yaml:events[0]",
    "sinks/bigquery.yaml:mappings[0].event",
    "sinks/segment_spec.yaml:mappings[0].event"
  ]
}
```

## Ontology

An ontology names the things your data describes. In the commerce example,
`Order` has a net merchandise value of type `AmountMinor`. Its mapping says
where to find that value: `orders.net_minor` in the semantic model. Rename
the field there and `stringline check --full` fails until the mapping follows it.
The Order page in `context/` holds the rules for using that data.

Tools such as [ohi](https://linkml.ohi.dev) convert OWL, LinkML, SHACL and
schema.org to Ossie ontologies and back.

## Two checks

![Diagram: stringline check runs offline in seconds while editing to check references, CODEOWNERS, fixtures, copied sink fields and schema diffs; make check runs backstage, openapi, events, contracts, semantic, policy, stringline and agent-map in order before push and in CI.](images/checks.svg)

**`stringline check`** is the core. It runs offline, in seconds, and reads
Git history. It checks that:

- every reference resolves;
- the owners in the catalog match `CODEOWNERS`;
- event metadata, sink profiles, ODCS contracts and Ossie models match the packaged
  schemas, and authored event and sink payload schemas match their JSON Schema metaschemas;
- event and sink fixtures match their schemas; a sink input read from a
  dataset is checked for known columns only;
- the fields a sink mapping lists arrive unchanged;
- an event schema has not changed in a breaking way since the base commit;
- sink changes that need review have the `schema-change-reviewed` label;
- file names, titles and IDs follow the [naming rules](reference.md#naming).

**`stringline check --full`** runs the core and then the external validators.
It skips a step whose layer has no files in either tree. A successful step prints
one line. A failing validator prints its output. CI runs this command through `make check`.

| Step | Runs |
| --- | --- |
| `stringline` | `stringline check` |
| `vacuum` | Vacuum lint |
| `oasdiff` | `oasdiff breaking` against the merge base |
| `datacontract` | `datacontract breaking` against the merge base |
| `ossie` | Ossie's semantic, ontology and mapping validator |
| `cedar` | `cedar validate` and `cedar format --check` |
| `agents` | `stringline agents install --repo . --check` |

An estate adds steps of its own in [`estate.mk`](reference.md#estatemk).

Run `stringline check` while you edit and `make check` before you push.
Run `stringline check --full` after editing `semantic/` to check Ossie's
mappings against semantic model fields.

Every finding from `stringline check` has a stable code, such as
`SL-REF-004`, that keeps its meaning across releases. The
[reference](reference.md#diagnostic-codes) lists them.

## Changing an event

![Diagram: Event majors move from draft to active to retired and cannot return to draft; diffs against the merge base and replayed fixtures classify edits into safe annotations, changes needing the schema-change-reviewed label, and payload-breaking edits that require a new v2 file.](images/event-evolution.svg)

`stringline check` compares each event schema with the same file in the last
commit. In a pull request, CI compares with the merge base of your branch and
the target branch. A change falls into one of three groups:

| Change | Example | Result |
| --- | --- | --- |
| Safe | Add a description or an `x-*` keyword to a property | Passes |
| Needs review | Add an optional property to an open object, make a property optional, loosen a bound, lower a personal-data label | Needs the `schema-change-reviewed` label on the pull request |
| Breaks payloads | Remove a property, add a required one, tighten a bound | Fails |

Adding the label records who reviewed the current commit. After you push a
new commit, remove the label and add it again to record a fresh review.
Changing the target branch also requires a fresh review.
Pull requests from forks run without a waiver. The check on `main` after the
merge accepts the change only if that one reviewed pull request accounts for
the whole push.

A breaking change gets a new major: add `order.placed.v2.schema.yaml` and
keep `v1`. Both majors share one ID.

Payloads in `events/fixtures/` are replayed against the new schema, so a
change that rejects an old example fails too.

A major that is `draft` in the base commit is exempt from both: it may change
or be deleted. Once `active` or `retired` there, it cannot return to `draft`.
The [reference](reference.md#schema-changes) has the full rules.

## Sinks

![Diagram: A sink profile in sinks/<sink>.yaml pairs input.json and expected.json fixtures against the source schema and payload_schema, verifies copied fields and lands_in dataset columns and personal-data labels, and runs no vendor adapter code.](images/sinks.svg)

A sink profile in `sinks/` says what one destination, such as an analytics
vendor or a CRM, receives: which event or dataset it reads, the name it sends
and a schema for the payload. A mapping that lists copied fields can leave
Stringline to derive the payload schema and can omit fixture pairs. For each
fixture pair, Stringline checks `expected.json` against the payload schema
and `input.json` against the event schema or the dataset's column names.
It runs no vendor code, so test the adapter itself where it runs.

A mapping can also list the fields that arrive unchanged and the dataset they
land in. In a fixture pair, `expected.json` must hold each copied value from
`input.json`. When the mapping names a landing dataset, each target must be
a column of that dataset, and a personal property must land in a column
labelled at least as high.

A changed payload schema, a changed field list and a sink turned on each need
the `schema-change-reviewed` label.

A sink with `enabled: false` is checked in full. Invalid authored profiles
and payload schemas fail, and other sink findings usually warn while the
sink is off. A schema it shares with an enabled sink can still fail. See
the [reference](reference.md#sinks).

## Coding agents

`stringline agents install --repo .` puts the `stringline` skill in a
repository, in `.claude/skills/` for Claude Code and `.agents/skills/` for
Codex and Gemini CLI, and adds a short block to `AGENTS.md`. The skill tells
an agent to find the estate, look up existing IDs, declare the change there
first and only then write the code.

`stringline init` installs both in a new estate. Run the command yourself in
each repository that produces or consumes data. See the
[reference](reference.md#agents-install).

## Limits

- **Declarations only.** Nothing compares application code or live events
  with the estate. A [producer test](linking.md#test-your-producer) can validate
  emitted payloads against exported or synced schemas.
  A producer can still send a field the estate does not
  declare. Stringline has no ontology reasoner or graph database.
- **Dataset fields.** Stringline does not compare Ossie fields with ODCS
  columns. Renaming a field used by a mapping fails `stringline check --full` until the
  mapping is updated. Renaming only the ODCS column passes that check.
- **One estate.** An estate cannot reference another estate.
- **A JSON Schema subset.** Event schemas may use `$ref` only into `$defs` of
  the same file or into the shared schemas under `events/`. See the
  [reference](reference.md#json-schema-subset).
- **No sink adapters.** Stringline does not transform a payload. It compares
  only the fields a mapping lists as copies.
- **HTTP APIs only.** Only OpenAPI files, `services/*/openapi.yaml`, are
  linted and diffed. Any other interface gets an ID, an owner and references.
- **Personal-data labels are compared only through a sink.** A personal
  event property is followed to its column only where a sink mapping lists
  its fields and the dataset they land in.
- **Cedar needs its CLI.** `stringline check` checks policy IDs and
  references. Validating and formatting policies needs the Cedar CLI, which
  `make install-ci` installs.
