# Reference

## CLI

`check`, `index`, `sync` and `export` work on the current directory.
`--root DIR` names another.

### init

```sh
stringline init [--org HANDLE] <dir>
```

Creates an estate in `<dir>`, or adds the files an existing directory lacks.
It never overwrites: it lists each file as added or kept, and marks a kept
file that differs from the template for you to merge by hand.

`--org` writes your GitHub organization into a new `stringline.yaml`. Without
it, init takes the owner of a GitHub `origin` remote, or leaves `org` empty
for you to set.

An estate may live in a subdirectory of a repository. GitHub reads workflows
from the repository's `.github/workflows/` and uses repository-wide
[`CODEOWNERS` locations](#references), so init writes the workflow
to the repository's `.github/workflows/`, writes no `CODEOWNERS`, and prints
the two steps left: add the estate's owner rules to the repository's
`CODEOWNERS`, and install the skill at the repository root.

### check

```sh
stringline check [DIR] [--base REF] [--full] [--json]
```

Checks the estate in `DIR`, or in the current directory. `--base` is the Git
ref for event and sink comparisons, and for API and contract comparisons with `--full`; the comparison uses the merge base of
`HEAD` and that ref. It defaults to `HEAD`, which compares your uncommitted
changes with the last commit.

In an estate, `--full` also runs the external [checks](concepts.md#two-checks).
Each failed validator reports up to 64 KiB of output. With `--full --json`, the
tool output is in the diagnostic message. Linked repositories keep their offline
check of `uses`.

Check reads schema-validated declarations with YAML 1.2 core scalar types.
Duplicate keys and violations of the packaged schemas are errors, including
in disabled sinks.

Errors print on stderr as `<code> <location>: <message>`, without the
location when a finding has none. Warnings and notes start with `warning:` or
`note:`.

`--json` prints the findings on stdout as a JSON array instead, on every
exit:

```json
[
  {
    "file": "events/shop/order.placed.v1.schema.yaml",
    "path": "x-event.producer",
    "code": "SL-REF-004",
    "severity": "error",
    "message": "dangling reference component:shop/checkout_v2"
  }
]
```

`file` is relative to the estate, or `null` for a finding about no single
file. `path` is a place in the file, or `null`: a field (`x-event.producer`),
a JSON path into a payload (`$.placed_at`) or a JSON Pointer into a schema
(`/properties/order_id`). `severity` is `error`, `warning` or `note`.

Set `STRINGLINE_DEBUG=1` to see Python tracebacks for unexpected exceptions
that normally become diagnostics. Tracebacks go to stderr, including in
`--json` mode.

A payload that fails its schema is reported by its path and the rule it
breaks, never by its value. A sink finding quotes a field name only when it
is plain: a letter, a digit, `_` or `$`, then up to 63 of those, `.` or `-`,
or a JSON Pointer of up to eight such names. For any other name, the path
names the mapping and the pair.

Set `SCHEMA_CHANGE_REVIEWED=1` to accept the changes that need review, in
[event schemas](#schema-changes), [datasets](#datasets) and [sinks](#sink-changes).
In text and JSON output, each accepted change keeps its diagnostic code at
severity `note`, with a message ending in “accepted by schema-change-reviewed”.
The generated workflow sets it when a same-repository pull request has the
`schema-change-reviewed` label and a review status for that pull request on
its current head commit. A successful core estate check in text mode also points to `stringline check --full`
when it finds an ontology or mapping file.

The workflow reads the current head and labels from GitHub on each run,
including reruns. It accepts a successful review status created by
`github-actions[bot]` for this pull request on the tested head. Another
workflow in the same repository with `statuses: write` can write the same
status. Require code-owner review for changes to `.github/workflows/` to
protect who can change those workflows.

A waiver also binds to the target branch. After retargeting a pull request,
remove and re-add the label to review the comparison with the new target.
When two events arrive together, the pull request check retries a missing
status at ten-second intervals for up to twelve retries. If the writer
finishes later, rerun the check. The check on `main` does not retry: if you
merge before the status is there, rerun it.

In a [linked repository](linking.md), `check` verifies what `uses` lists
instead, and ignores `--base`.

### index

```sh
stringline index [DIR] [--base REF] [--cedar]
```

Prints every ID as JSON, with the files that define it and the fields that
reference it, followed by the findings:

```json
{
  "definitions": {
    "component:shop/checkout": {
      "definitions": ["services/shop.checkout/catalog-info.yaml"],
      "referenced_by": ["events/shop/order.placed.v1.schema.yaml:x-event.producer"]
    }
  },
  "diagnostics": []
}
```

`--cedar` prints the estate's groups, users, datasets and columns as Cedar
entities instead, for an application that evaluates the policies.

In a [linked repository](linking.md), `index` prints the IDs in the lock, and
`--cedar` exits 2 with `SL-LINK-001`.

### sync

```sh
stringline sync [--check] [--from estate=CLONE]
```

In a linked repository, fetches the pinned estate commit and writes
`stringline.lock.json`, the schema files under `stringline/events/` and
the dataset contracts under `stringline/contracts/`. See
[Linking a repository](linking.md).

`--check` changes nothing and exits 1 if `sync` would change anything.
`--from estate=CLONE` reads the commit from a local clone.

### export

```sh
stringline export [--root ESTATE] --to DIR [--check]
```

Checks the working estate against `HEAD` and exports every declared event
major and dataset contract. Uncommitted schema changes are included. `DIR` is relative to the
directory where you run the command.

Export uses the same layout as `sync`: event schemas under
`DIR/stringline/events/` and contracts under `DIR/stringline/contracts/`.
Given the same schema inputs, both commands write the same schema bytes.
Export copies each contract's working-tree bytes. Sync copies its pinned Git
blob. If checkout converts line endings, these bytes can differ in a clean
checkout. An estate that needs identical bytes can set `contracts/** -text`
in its own `.gitattributes` and verify the result in a fresh checkout.
Export removes extra files in both subtrees. If
the estate has errors or a schema cannot be exported, nothing is written.
`--check` writes nothing and exits 1 with `SL-EXP-001` when a schema or contract file is
missing, changed or extra.
Export stages the changed event and contract trees before publishing either
and restores the previous trees if publication fails. Destination obstacles report their
structural diagnostic in both modes. An unreadable schema reports
`SL-LOCK-007` in check mode. An unreadable contract reports the same code.

### agents install

```sh
stringline agents install --repo [DIR] [--estate OWNER/REPO] [--no-skill] [--check]
stringline agents install --global [--check]
```

Installs the `stringline` skill for coding agents.

- `--repo` writes it to `.agents/skills/` and `.claude/skills/` in the
  repository and adds a marked block to `AGENTS.md`. Commit all three.
- `--estate OWNER/REPO` names the estate in that block, for a repository
  whose code produces or consumes data.
- `--no-skill` writes the block alone, for a repository that ships skills of
  its own.
- `--global` writes the skill for your user, to `~/.agents/skills/` and
  `~/.claude/skills/`, or `$CLAUDE_CONFIG_DIR/skills/` where that is set.
- `--check` changes nothing and exits 1 if the skill or the block is missing
  or differs from this release. The estate's `make check` runs it.

Rerun the command to update in place, with the flags you installed with:
without them, a rerun drops the estate line and writes the skill. Pass them
to `--check` too.

Install writes real files and refuses a symlinked destination: if another
tool manages the skill directory with symlinks, put the skill in that tool's
source instead.

Claude Code skips `AGENTS.md` when a `CLAUDE.md` sits in the working
directory or above it; add `@AGENTS.md` to that file. Gemini CLI reads
`AGENTS.md` only when `context.fileName` lists it.

### data-dir and version

`stringline data-dir` prints the directory of the packaged schemas and
workflow templates. `stringline version` prints the release.

### Exit codes

| Exit | Meaning |
| --- | --- |
| 0 | No errors. Warnings and notes do not fail. |
| 1 | At least one error. |
| 2 | The command line was rejected. In a linked repository: `check` could not check, or `index --cedar` was run. |

## The Makefile

`stringline init` writes a `Makefile`. CI runs the same targets.

`stringline install-tools` downloads Cedar, oasdiff and Vacuum into
`~/.local/bin`. With `--estate`, it selects Vacuum and oasdiff when
the current estate has OpenAPI files and Cedar when it has Cedar policies.
It verifies every selected archive before installing any binaries. The
binaries are available for Linux and macOS on x86-64 and ARM64.

The Python tools run through `uvx` with every dependency version pinned,
without hash enforcement.

| Target | Does |
| --- | --- |
| `make check` | `stringline check --full`, then the estate's own checks |
| `make index` | `stringline index`, as JSON on stdout |
| `make install-ci` | Installs the pinned uv release and runs `stringline install-tools --estate`. Checks each release archive's SHA-256. |

`check --full` also compares the estate's Makefile, installed skill copies and
`requirements-stringline.txt` with the running release. A missing or changed
file fails the check. Workflow differences warn so estates can customize CI.

| Variable | Use |
| --- | --- |
| `BASE_REF=origin/main` | The ref to compare with. Defaults to `HEAD`. |
| `CEDAR=false` | Skips the Cedar CLI. `stringline check` still checks policy IDs and references. |
| `VERBOSE=1` | Echoes each command. |

Existing APIs need [oasdiff](https://github.com/oasdiff/oasdiff) for the
breaking-change diff. `make install-ci` puts it in
`~/.local/bin`.

### estate.mk

Keep your estate's own settings and checks in an optional `estate.mk` beside
the `Makefile`, so an upgrade can replace the `Makefile` whole. This one
installs Stringline from a wheel the estate holds and runs the estate's own
generator:

```make
STRINGLINE_SOURCE := vendor/stringline-0.4.1-py3-none-any.whl
ESTATE_CHECKS := generated
generated: ; python scripts/build_estate.py --check
```

The `Makefile` reads it before its own defaults, so it can set variables such as `STRINGLINE_SOURCE` and `BASE_REF`.
`make check` also runs each target in `ESTATE_CHECKS`, even where a file has
the target's name. `stringline init` never writes `estate.mk`, and
`stringline check` and `sync` never read it. CI runs it as it runs the
`Makefile`, so review it the same way.

To generate estate files from another source, keep the generator in the
estate and make it deterministic. Where the format takes comments, start
each generated file with one that names the generator. Give it a `--check`
that regenerates and fails on any difference, and run that from
`ESTATE_CHECKS`, as above.

## stringline.yaml

In an estate:

```yaml
stringline: "0.4"       # the Stringline major.minor, quoted
org: "acme"             # your GitHub organization, lowercase
verbs: [clicked]        # optional: past-tense event actions beyond the built-in list
property_names: any     # optional: snake, the default, or any
external: {}            # keep empty
serving:                # optional: what an agent reader serves, see Serving
  maxPersonalData: none
  datasets: [acme-prod.agent_serving]
```

`org` sets four conventions:

- `CODEOWNERS` teams are `@<org>/<group>`; a user is `@<login>`.
- Concept pages use `x-<org>-owner`; ontology annotations use `x-<org>-owner`
  and `x-<org>-concept`.
- CloudEvents types are `com.<org>.<event title>`.
- The Ossie vendor name and the Cedar namespace use `org` with `-` as `_`,
  and `_` before a leading digit: `acme-labs` gives the vendor `acme_labs`
  and the namespace `Acme_labs`.

A GitHub team can own declarations as `group:default/<slug>`. Use the same
slug in `CODEOWNERS`, for example `@acme/data-platform`.

`property_names: any` keeps the keys a producer really sends, such as
`$exception_list`: event property names are not checked for snake_case. A
name must still be a string, and IDs and file names keep their rules.
Renaming a property removes the old name, so it can need a
[new major](#schema-changes).

In a [linked repository](linking.md), `stringline.yaml` sets `estate`,
optionally `component`, and `uses` instead of `org`.

## IDs

```text
<kind>:<namespace>/<name>
```

- **kind**: `component`, `api`, `system`, `domain`, `group`, `user`,
  `resource`, `concept`, `event`, `dataset`, `metric` or `policy`.
- **namespace**: a lowercase letter, then up to 30 lowercase letters or
  digits. Groups and users use `default`.
- **name**: snake_case segments (`[a-z][a-z0-9_]*`) joined by dots, at most 63 characters. A
  group name may also be a team slug with lowercase letters, digits,
  underscores and inner hyphens. The slug must contain a letter or digit.
  A user's name is its GitHub login, lowercased, at most 39 characters.

| Kind | Defined in | ID comes from |
| --- | --- | --- |
| group, user, domain, system, resource | `org/catalog-info.yaml` | `metadata.namespace` and `metadata.name` |
| component, api | `services/<namespace>.<name>/catalog-info.yaml` | `metadata`; the directory must match |
| concept | `semantic/<namespace>.ontology.yaml`, otherwise `context/<namespace>/<name>.md` | the namespace and snake_case concept name, otherwise the page path |
| event | `events/<namespace>/<entity>.<action>.v<major>.schema.yaml` | the path; `title` must be `<namespace>.<entity>.<action>` |
| dataset | `contracts/<namespace>/<name>.odcs.yaml` | the path; ODCS `domain`, `name` and `id` must match |
| metric | `semantic/<namespace>.ossie.yaml` | the model `name` and `metrics[].name`; a dataset metric is `<dataset>.<metric>` |
| policy | `policies/*.cedar` | `@id("<namespace>.<name>")`, required on every policy |

An OpenAPI definition lives beside its catalog file, as
`services/<namespace>.<name>/openapi.yaml`. `make check` lints and diffs
every file of that name.

A second API of a service gets a folder of its own,
`services/<namespace>.<api name>/`, with a catalog file that holds only the
`API`. The component lists it under `providesApis`, and
[`CODEOWNERS`](#references) names its owner.

An interface that is not HTTP, such as gRPC or MCP, is an `API` whose
`spec.type` names the protocol:

```yaml
apiVersion: backstage.io/v1alpha1
kind: API
metadata: {namespace: shop, name: pricing_rpc}
spec:
  type: grpc
  lifecycle: production
  owner: group:default/shop
  system: system:shop/shop
  definition: {$text: ./pricing.proto}
```

It gets an ID, an owner and references. Backstage requires `definition`,
inline or as a file, and nothing lints or diffs it. Do not name the file
`openapi.yaml`: `make check` reads that name as OpenAPI.

## References

Each field below holds an ID and must resolve to one declaration of the
target kind.

| In | Field | Target |
| --- | --- | --- |
| Backstage | `spec.owner` | group or user |
| Backstage | `spec.system` | system |
| Backstage | `spec.domain` | domain |
| Backstage | `spec.providesApis[]`, `spec.consumesApis[]` | api |
| Backstage | `spec.dependsOn[]` | component or resource |
| Backstage | `spec.memberOf[]` of a user | group |
| Concept frontmatter | `x-<org>-owner` | group or user |
| Event | `x-event.owner` | group or user |
| Event | `x-event.producer` | component |
| Event | `x-event.concept` | concept (an `EntityType` when defined in an ontology) |
| Sink | `mappings[].event`, `events[]` | event |
| Sink | `mappings[].dataset`, `mappings[].lands_in` | dataset |
| Sink | `mappings[].implemented_by` | component |
| ODCS | `description.authoritativeDefinitions[type=businessDefinition].url` | concept |
| ODCS | `customProperties[property=owner].value` | group or user |
| ODCS | `customProperties[property=sourceEvent].value` | event |
| ODCS | `customProperties[property=sourceDataset].value`, once per upstream dataset | dataset |
| Ossie ontology | `annotations.x-<org>-owner`, on the ontology or a concept | group or user |
| Ossie ontology | `concepts[].annotations.x-<org>-concept`, on a stub | concept in another namespace |
| Ossie | `datasets[].name`, as `dataset:<model>/<name>` | dataset |
| Ossie | `nonportable_extensions[vendor_name=<vendor>].data.dataset`, for a dataset of another namespace | dataset |
| Ossie | `nonportable_extensions[vendor_name=<vendor>].data.concept`, on a metric | concept |
| Ossie | `nonportable_extensions[vendor_name=<vendor>].data.owner`, on a metric | group or user |
| Cedar | `<Org>::Group::"…"` | group |
| Cedar | `<Org>::User::"…"` | user |
| Cedar | `<Org>::Dataset::"…"` | dataset |
| Cedar | `<Org>::Column::"<dataset ID>.<column>"` | a column of that dataset |

In a metric extension for the estate's own vendor, name the `owner` as
`group:default/<name>` or `user:default/<name>`. A missing or blank owner
gets `SL-REF-002` at the key to fill in.

`CODEOWNERS` must name the owners of each catalog file: the `spec.owner`
values in it. A rule is an anchored file (`/org/catalog-info.yaml`), a
directory (`/services/shop.checkout/`) or the fallback `*`; as on GitHub, the
last rule that matches a file names its owners. Any other pattern, such as
one with `**`, fails with `SL-OWN-001` unless it is anchored and cannot
reach the estate or its repository-level control files. A catalog file that declares only
groups and users has no `spec.owner` values to compare. For an estate in a
subdirectory, `check` reads the repository's `CODEOWNERS`, where a rule starts
at the repository root: `/data/services/shop.checkout/`. The repository lookup order is
`.github/CODEOWNERS`, `CODEOWNERS`, then `docs/CODEOWNERS`. If the repository
has none, it reads the estate's own.

Coverage uses the repository's `CODEOWNERS` file. A nested estate's
fallback applies only to the catalog comparison. An effective owner file
must be under 3 MB to supply rules.

Once `org` is set, every visible file under a layer folder and every
existing estate control file needs a code owner. The control files are
`Makefile`, `estate.mk`, `stringline.yaml`, `AGENTS.md`,
`requirements-stringline.txt`, the effective `CODEOWNERS` file, and
`.github/workflows/stringline.yml` at the repository root or in the estate.
Declarations and controls reached through links need coverage at the visible
path, at the target inside the repository, and at each link entry used to
reach it.
A single fallback such as `* @acme/platform` covers them all. For a
non-catalog declaration with an explicit owner, `SL-OWN-005` warns when
that owner is absent from the effective rule. That warning compares owner
identities case-insensitively. Paths match case-sensitively. Sync runs
these checks on the pinned estate commit.

Require code-owner review in the branch ruleset so a matching owner must
approve a change before it can merge. Give the named reviewers write access
to the repository. See [GitHub's CODEOWNERS documentation](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners).

## Naming

- An event is `<entity>.<action>`. The action is a past-tense verb, and the
  entity may contain dots: `dom.element.clicked`.
- Built-in verbs: `created`, `updated`, `deleted`, `placed`, `paid`,
  `cancelled`, `refunded`, `shipped`, `viewed`, `submitted`, `started`,
  `completed`, `failed`, `expired`, `logged_in`, `logged_out`, `synced`,
  `added`, `removed`. Another verb warns until you add it to `verbs` in
  `stringline.yaml`.
- An event `title` is at most 63 characters. The namespace `otel` is
  reserved.
- Event property names are snake_case, also in shared schemas, unless
  `stringline.yaml` sets [`property_names: any`](#stringlineyaml). A sink's
  payload schema may use the destination's own names. Use integer minor units
  for money, such as `net_minor`.
- Declaration discovery skips files and folders that start with a dot.

YAML reads some bare words as booleans or numbers. Quote a name such as
`on`, `no` or `010` wherever Stringline matches on it: column and table
names, a BigQuery `project` and `dataset`, and a sink mapping's `name`,
`dataset` and `fields`.

## Ontology

![Diagram: Within a namespace, semantic/<namespace>.ontology.yaml defines concept IDs paired with optional context/<namespace>/<name>.md pages, while semantic/<namespace>.mapping.yaml binds concepts to dataset fields in semantic/<namespace>.ossie.yaml; other namespaces reference concepts via x-<org>-concept stubs.](images/ontology-mapping.svg)

`semantic/<namespace>.ontology.yaml` takes its namespace as its Ossie `name`.
Each local entity or value type defines a concept ID. Use PascalCase that converts
to snake_case and back: `OrderLineItem` gives `concept:<namespace>/order_line_item`;
write `SkuCode` for `sku_code`. Built-ins and relationships define no IDs.

Set `annotations.x-<org>-owner` on the ontology. A concept inherits it or
sets its own. A page at `context/<namespace>/<name>.md` must describe a local
concept, and its optional owner must match. Without an ontology the page
defines the concept and needs an owner. `stringline index` lists both files
when a concept has a page and an ontology.

Every context page needs a non-empty string `type` in its OKF frontmatter.
Whitespace alone is empty. Choose a short name that describes the concept,
such as `type: Business Concept`.

Write a body after the closing `---` or give the page a non-blank string
`description` in the frontmatter. Without either, `check` fails with
`SL-CTX-004`.

`check` follows relative Markdown links, including reference links, from
the page's directory, even when they lead outside the estate. It warns if
a target is missing or inaccessible (`SL-CTX-005`). The warning never
blocks `sync`, which may have only the estate's own files. Footnotes,
queries, fragments and external URLs are ignored.
Stringline skips images and absolute paths such as `/orders.md`, and
filename case follows the local filesystem.

When a page differs from the merge base, `check` prints a note with the
metrics, contracts, events and other files that link to its concept
(`SL-CTX-003`). It does not compare meanings: read the list and decide
whether each still matches the page. It lists declared links only, so a
metric without a `concept` is not in it.

To use another namespace's concept, give a local stub the same PascalCase
name and set its `annotations.x-<org>-concept` to the target ID. Match its
type when the target is defined in an ontology.
A stub defines no local ID and may play roles in local relationships. If a stub declares
`identify_by`, its list and each identifying relationship's role concepts must match the target in order.
Omit `identify_by` for a page-only target.
Each supertype and identifying role concept must be an Ossie built-in or resolve to the same concept ID the target ontology uses.
A local definition or another stub can supply that binding.
Match the ontology target's `extends` list on the stub. When a subtype inherits its
identifier, omit `identify_by` on its stub and put the identifier on the local definition or stub of its identifying supertype.

For a subtype that selects a subset of its supertype's rows, map only the
supertype's objects and declare the subtype with `derived_by`. Ossie's validator
does not yet check the expression syntax. Map the subtype's own relationships under
its `link_mappings` and filter the rows in the mapping's SQL, because Ossie does
not filter links by `derived_by`.
A concept with nonempty `derived_by` cannot have `object_mappings` in either an embedded or a standalone mapping.

```yaml
- name: PlacedOrder
  type: EntityType
  extends: [Order]
  derived_by: ["EXISTS ( Order.placed_at )"]
```

An optional `semantic/<namespace>.mapping.yaml` also takes the namespace as
its name. Its `ontology_ref` and `semantic_model_ref` both name that
namespace. Their IRIs must be `./<namespace>.ontology.yaml` and
`./<namespace>.ossie.yaml`, respectively, and both files must exist.
Stringline checks standalone mappings with Ossie's validator, but Ossie's parser
and converters do not yet support them, so tools requiring embedded mappings
cannot read them. An expression alone can map an entity with a simple identifier;
a compound identifier needs `referent_mappings`. Ossie checks qualified
`dataset.field` references against the semantic model and warns if a mapping expression cannot be parsed. See the [pinned Ossie ontology specification](https://github.com/apache/ossie/blob/225f0d1b666db3e32137b899aff8777097f5d960/ontology/ontology.md).

## Events

One file per major: `events/<namespace>/<entity>.<action>.v<major>.schema.yaml`,
a JSON Schema 2020-12 with an `x-event` block.

```yaml
x-event:
  category: domain        # domain, analytics or observability
  owner: group:default/shop
  producer: component:shop/checkout
  concept: concept:shop/order  # optional
  status: active          # draft, active or retired
```

A `draft` major [may still change](#schema-changes).

Label a property that holds personal data with `x-personal-data`: `none`,
`indirect` or `direct`. The label is checked at any depth, also under
`items`, `allOf` and the other keywords that hold a schema. A label never
changes which payloads are valid. On a property, also beside a `$ref`, adding
or raising one is no schema change. Inside `allOf`, `anyOf`, `oneOf` and the
other keywords that are compared whole, it fails like any change there.

Example payloads live in
`events/fixtures/<namespace>/<entity>.<action>.v<major>/`. Each must validate
against the schema. A `*.cloudevent.json` fixture is a CloudEvents envelope
and carries the schema's `$id` as `dataschema`. Its `specversion` must be the string `"1.0"`.

Definitions shared between events live in `events/_shared.schema.yaml` or in
`*.schema.yaml` files directly under `events/_shared/`.

### JSON Schema subset

A `$ref` in an event, shared or sink payload schema takes one of two forms.
A definition in the same file:

```yaml
$ref: "#/$defs/money"
```

Or a shared schema, whole or one definition of it:

```yaml
$ref: ../_shared.schema.yaml#/$defs/money_minor
```

Everything else that names or finds a schema fails with `SL-EVT-012`: a URL
or absolute path, an anchor such as `#name`, a pointer outside `$defs`,
`$anchor`, `$dynamicRef`, `$dynamicAnchor`, `$recursiveRef`, `definitions`,
and `$id` or `$schema` below the root. References must not form a cycle.

Flatten a schema that uses these: move the definitions into `$defs` and point
at them.

### Schema changes

Each event schema is compared, with its references resolved, with the same
file at the merge base of `HEAD` and `--base`: the last commit by default,
the target branch in the generated pull request workflow. A file that is outside the
[JSON Schema subset](#json-schema-subset) at the merge base is not compared,
and `check` prints a note.

On a push to `main`, CI compares with the commit that the push replaced,
even after a force push. If the checkout lacks that commit, the check fails:
it cannot compare. A push that creates the branch has nothing to compare, so
CI uses `HEAD` and a clean estate prints `SL-GIT-004`. When there may be
nothing to compare, the text summary says event compatibility is not confirmed
instead of listing it as passed.

A push counts as reviewed only when one merged pull request accounts for all
of it: the new commit's first parent is the replaced commit, GitHub lists
exactly one merged same-repository pull request into `main` with that commit
as its merge commit, the pull request still has the `schema-change-reviewed`
label, and its head carries the review status. Squash merges, merge commits
and single-commit rebases qualify. A direct push, a rebase of several commits
or a failed GitHub lookup does not, so changes that need review fail and
breaking changes fail as always.

**Fails:**

- a removed property, or a newly required one;
- a type change that excludes a previously allowed type;
- a removed enum value, or a new `enum`;
- a tightened bound;
- any other validation keyword added or changed, except `x-*`. A keyword
  such as `allOf` or `not` is compared whole, `x-*` and descriptions too;
- a removed event major or fixture;
- a fixture from the merge base that the new schema rejects.

**Needs the `schema-change-reviewed` label:**

- a lowered `x-personal-data` label (`none` < `indirect` < `direct`), counting a
  missing label as `none`;
- a property added to an open object;
- an enum value added;
- a removed `enum`, `format`, `pattern`, `const` or other assertion;
- a widened type, such as `integer` to `number`, or `"null"` added;
- a loosened or removed bound;
- a property no longer required.

A closed object counts as open for a new property whose name a
`patternProperties` pattern matched, unless that pattern was `false` or the
checker can establish that the property imposes no constraint beyond the
matching patterns.

Some removals widen a sibling keyword and fail instead: `prefixItems` beside
`items`, `patternProperties` beside `additionalProperties`, and `items` or
`additionalProperties` where the schema has `unevaluated*`. Beside
`unevaluatedProperties` or `unevaluatedItems` this holds, also with the
label, for each removed assertion without a rule of its own, such as
`pattern`, `format` or `const`.

Accepted changes appear as notes even when the same check finds a breaking change.
For a breaking change, add a new major file and keep the old ones.

A major that is `draft` at the merge base is exempt. It is not compared, its
fixtures from the merge base are not replayed and may go, and the file may be
deleted. This holds also in the pull request that makes it `active` or
`retired`. Every other check runs on a draft. A major that is `active` or
`retired` at the merge base cannot become `draft` (`SL-EVO-006`), also with
the label.

In `make check`, contracts are diffed by `datacontract breaking` and APIs by
`oasdiff breaking`. Removing an OpenAPI file fails.

Fixture replay is regression coverage, not a compatibility proof.

## Datasets

A dataset is an ODCS contract with one schema object. A column's match name
is its `physicalName`, else its `name`; two columns may not share one. Sinks
read a column by its match name, Cedar by its `name`, and `uses` in a linked
repository by either.

A BigQuery entry in `servers[]` gives the dataset the address
`bigquery:<project>.<dataset>.<table>`. Two datasets may not share an
address.

A contract names what it is built from in its `customProperties`:
`sourceEvent` for an event, and `sourceDataset` for each upstream dataset.
`stringline index` lists the contract under each source's `referenced_by`.

A column takes one personal-data label, in its own `customProperties`:

```yaml
- name: customer_id
  customProperties: [{property: personalData, value: indirect}]
```

Lowering an assessed column's label relative to its assessment at the merge
base needs `schema-change-reviewed`.

The value is `none`, `indirect` or `direct`. A column without a label is
`unassessed` in the Cedar entities and in a linked repository's lock, so a
policy that tests `resource.personalData != "none"` treats it as personal. A
label on a nested property, under `properties` or `items` of a JSON column,
is checked but not exported.

Removing the label from a column that was assessed at the merge base also
needs `schema-change-reviewed` (`SL-EVO-011`). An accepted removal is
reported as a note.

Stringline compares each column with the strongest assessment matched by
any of three keys: match name, property `id`, or logical name. Each key
must be unique on both sides to count as a match. An unmatched column
with a repeated logical name is compared with the strongest remaining
merge-base assessment for that name. Only an unambiguous match within
that logical name removes a base column from this fallback.

### Serving

`serving` in `stringline.yaml` names the BigQuery datasets an agent reader
such as Refdesk serves from, and the highest `personalData` label a served
column may carry. Every column of a contract whose table lives in a served
dataset needs an explicit label at or below `maxPersonalData`
(`SL-SRV-002`). A column
without a label fails, even under `maxPersonalData: direct`, and so does a
served contract that does not declare and name all its columns.

`serving` assumes the reader serves only flat scalar columns, as Refdesk's
`bigquery.strict_flat_schema` profile does. Every served column must hold one
BigQuery scalar type written in full, with parameters BigQuery allows
(`STRING`, `INT64`, `NUMERIC(10, 2)`, `DATE` and so on) in `physicalType`, or in `logicalType` when there is no
`physicalType`, and declare no `properties`, `items` or `map`. `STRUCT`,
`RECORD`, `ARRAY`, `JSON` and `RANGE` columns fail (`SL-SRV-002`): publish
nested data as a flat view. Such a reader reads a column by its `name`, so a
served column's `physicalName`, when it has one, must be its `name`, and no two
columns may share a name, case aside (`SL-SRV-002`). A label in
any other place ODCS allows custom properties, such as the contract, its
table, a server or an enum value, must also be at or below the ceiling.

A table lives where a reader looks for it: the three-part Ossie
`source.identifier` of the dataset with the contract's ID, then the
contract's `bigqueryProject` and `bigqueryDataset` custom properties. A
BigQuery entry in ODCS `servers` also counts as served. Projects match case
aside, as BigQuery project IDs are lowercase; datasets and tables match as
spelled. With `serving` set, a contract needs an Ossie identifier or
`bigqueryDataset` (`SL-SRV-001`), because a reader places a table without
them in its own default dataset. Deleting a property therefore cannot take a
table out of the check. A reader also loads contracts and models nested
deeper or in hidden folders, so with `serving` set any `*.odcs.yaml` under
`contracts/` other than `contracts/<namespace>/<name>.odcs.yaml`, and any
`*.ossie.yaml` under `semantic/` other than `semantic/<namespace>.ossie.yaml`,
fails too (`SL-SRV-001`). Such a reader skips linked folders, so a contract or
model Stringline reads through one fails as well. Readers such as Refdesk parse YAML 1.1, where an
unquoted `no` is false and `010` is eight, so with `serving` set a contract
or model value that YAML 1.1 reads differently from YAML 1.2, or cannot read
at all, must be quoted (`SL-SRV-001`). Under `serving`, also write an Ossie
dataset `source` and a metric `ai_context` as mappings, the only form such a
reader reads, and give each contract its own table, case aside, since such a
reader refuses the table or keeps only one contract (`SL-SRV-001`). A table
placed by `bigqueryDataset` alone may be in any project.

Removing a dataset from `serving.datasets`, removing `serving`, or raising
`maxPersonalData` since the merge base needs `schema-change-reviewed`
(`SL-EVO-014`).

```yaml
customProperties:
  - {property: bigqueryProject, value: acme-prod}
  - {property: bigqueryDataset, value: agent_serving}
  - {property: partitionField, value: order_date}
  - {property: requirePartitionFilter, value: true}
```

`partitionField` must name a column of the contract, and
`requirePartitionFilter: true` needs it (`SL-CON-007`). Views carry no
partitioning metadata, so declare it for a view over a partitioned table.
Each of the four properties may appear once.

### Metric keys

A top-level Ossie metric's `nonportable_extensions` may carry the keys an
agent reader runs it with, under any vendor name:

```yaml
nonportable_extensions:
  - vendor_name: refdesk
    data:
      source_tables: [acme-prod.agent_serving.daily_revenue]
      executable: true
      date_field: order_date
```

`check` suggests a spelling when a metric extension key looks like
`executable`, `source_tables` or `date_field` (`SL-SEM-006`). For example,
`executble` alone gets a warning because a vendor may use a similar key.
Next to a reader key such as `date_field` in the same extension, it fails
the check. If any extension of the metric has the exact key, even
`executable: false`, there is no suggestion for that key.

An executable metric needs a non-blank `description` on the metric itself
(`SL-SEM-007`). It tells a reader what the number means.

Each `source_tables` entry must be a contract's table, named
`project.dataset.table` where its Ossie identifier or its `bigqueryProject`
and `bigqueryDataset` place it. Like the reader, Stringline matches the
project case aside, then the whole name case aside. Without `source_tables`,
the metric reads every dataset of its model that has a three-part
identifier, and a `date_field` with no table to read fails. An executable
metric reads exactly one table, with a plain BigQuery name as its contract
spells it (no wildcard or metadata table) and, with `serving` set, inside
`serving.datasets`. It needs `date_field`, and no other metric may share its
name or ID, case aside, since a reader runs it by name. `date_field` must be
a column of each table the metric reads, named as its `physicalName`, typed
`DATE` in `physicalType`, or in `logicalType` when there is no `physicalType`.
When the table sets `requirePartitionFilter: true`, `date_field` must be its
`partitionField` (`SL-SEM-003`).

#### Metric SQL

An executable metric's `expression.sql` is one BigQuery expression, held to
the SQL below as it is written (`SL-SEM-004`). Other metrics may use any SQL.

- **Aggregates.** `SUM`, `COUNT`, `COUNTIF`, `MIN`, `MAX` and `AVG`, at least
  one and none inside another. `COUNT` also takes `*` or one `DISTINCT`
  expression. Every column stands inside an aggregate, by its bare name of
  letters, digits and underscores.
- **Around and inside them.** `+ - * /`, a minus sign, parentheses, decimal
  numbers (`100`, `0.5`, `1e3`), `SAFE_DIVIDE`, `COALESCE`, `IFNULL`, `NULLIF`,
  `ABS`, `ROUND` with an optional whole number of decimals (`2` or `-3`,
  without parentheses), and `CAST` to `FLOAT64`, `NUMERIC` or `INT64`, spelled
  so. Arithmetic, `SUM`, `AVG`, `ABS`, `ROUND` and `SAFE_DIVIDE` take no
  string, date, `TRUE`, `FALSE` or `NULL`, and `CAST` takes no date.
- **Only inside an aggregate.** `IF(condition, a, b)`,
  `CASE WHEN condition THEN a ... END` and `CASE x WHEN literal THEN a ... END`,
  each `CASE` with an optional `ELSE`; and strings, `TRUE`, `FALSE`, `NULL` and
  real calendar dates written `DATE '2026-12-31'`. A string stands in single
  or double quotes, in one piece and without a prefix such as `r`. In it, a
  backslash stands only before a quote or another backslash.
- **Conditions**, only in `IF`, `CASE WHEN` and `COUNTIF`. `=`, `<>`, `!=`, `<`,
  `<=`, `>`, `>=`, `[NOT] BETWEEN`, `IS [NOT] NULL`, and `[NOT] IN` with a list
  of literals. Combine them with `AND`, `OR`, `NOT` and parentheses. A column,
  `TRUE`, `FALSE`, `IF`, `CASE`, `COALESCE`, `IFNULL` or `NULLIF` may stand as a
  condition too. A condition compares values, not other conditions, and never
  with `NULL`, which is never true.

The literals in an `IN` list and after `CASE x WHEN` are strings, numbers with
an optional minus sign, dates, `TRUE` and `FALSE`, without parentheses.

One comparison, and the results of one `IF`, `CASE`, `COALESCE`, `IFNULL` or
`NULLIF`, do not mix literals of different types, such as `1` and `'a'`.

Nothing else is allowed: no other function, routine, query, window, `LIKE`,
parameter or alias. A column whose name is a BigQuery reserved word stands in
backticks. The text is printable ASCII, line breaks and tabs included, and
holds no `--`, `/*`, `*/`, `#` or `;`, not even in a string.

```sql
SAFE_DIVIDE(SUM(IF(channel IN ('web', 'app'), revenue, 0)), COUNT(DISTINCT order_id))
```

Each column it reads, and `date_field`, must be a column of the source table's
contract, named as its `physicalName`, with a `personalData` label
(`SL-SEM-004`, or `SL-SRV-002` for a missing label with `serving` set). When
two contracts place that table, the columns its SQL reads are not checked.

A `STRING`, `BYTES` or `BOOL` column cannot stand as a number, as in
`SUM(channel)`, and only a `BOOL` column can stand as a condition, as in
`COUNTIF(is_new)` (`SL-SEM-004`). `check` compares no other types: it passes a
`STRING` column compared with a number, or inside an `IF` that is summed, which
BigQuery then refuses. A reader can also refuse a metric for its own settings,
such as its policies or a limit on query length, and one older than this
definition can refuse conditions.

[`conformance/metric-sql.json`](https://github.com/datatovalue/stringline/blob/main/conformance/metric-sql.json)
holds accepted and refused expressions. Readers test their own parser against
it, so the two do not drift apart.

After parsing, `check` rejects division by a literal zero in an executable
metric, including `SUM(amount) / (-0.0)` (`SL-SEM-004`). The shared grammar
accepts the expression. Stringline does not evaluate denominators or check
whether the data can make them zero.

#### Dimensions

ODCS `semanticType: dimension` on a contract's column lets a reader filter or
split every executable metric of that table by it:

```yaml
- {name: channel, physicalType: STRING, semanticType: dimension,
   customProperties: [{property: personalData, value: none}]}
```

It must be a `STRING`, `INT64`, `BOOL` or `DATE` column labelled
`personalData: none`. A reader leaves any other dimension out, and `check`
warns (`SL-SEM-005`).

### Dataset schema changes

When `datacontract breaking` reports a breaking change, raise the major
component of the ODCS `version` (for example, from `1.4.0` to `2.0.0`) since
the merge base and apply `schema-change-reviewed` (`SL-EVO-012`).
The diagnostic shows both versions and the tool's report.

To remove a contract, mark it `retired` in a change that reaches the target
branch first, then apply `schema-change-reviewed` to the removal
(`SL-EVO-013`). Accepted changes are reported as notes.

## Sinks

One profile per destination, `sinks/<sink>.yaml`:

```yaml
sink: segment_spec
enabled: true
name_transform: title_case
mappings:
  - event: event:commerce/order.placed
    major: 1
    name: Order Completed
    payload_schema: sinks/schemas/segment_spec.order_completed.schema.yaml
    fixtures: [sinks/fixtures/segment_spec/order_completed.basic]
```

- A mapping reads an event major or a dataset, never both. A dataset mapping
  lists its `fields` as `[column, target]` pairs or as bare names when both
  names are the same.
- `name_transform` is `identity`, `snake`, `title_case`, `prefix:<s>` or
  `explicit`. A profile that maps only datasets needs none.
- `constraints` takes `max_name` and `unique_after_mapping`, checked on event
  names.
- Each mapping needs a `name` and either `fields` or `payload_schema`. A
  mapping without `fields` also needs a fixture pair, `input.json` and
  `expected.json`. A mapping with `fields` may supply both an authored schema
  and fixture pairs.
- The input must validate against the event major, or hold only columns of the
  dataset. The expected output must validate against `payload_schema` when
  supplied, or against the derived schema.
- With `property_transform: identity`, the two files must be equal as JSON.
  Without it, listed [copied fields](#copied-fields) are still compared.
- A file or folder under `sinks/` must not be a symbolic link.

`enabled: false` declares a sink that is not live. It is checked in full, and
linked repositories do not see it. Invalid authored profiles and payload
schemas fail `stringline check`, including `SL-SNK-022` and duplicate YAML
keys. Other sink findings, such as a missing payload file, an unresolved
reference, an absent fixture file or a compatibility change, warn while the
sink is off. A finding shared with an enabled sink or event can still fail,
as can a path that leaves the estate during sync (`SL-SYNC-002`).

Without `events`, a sink selects every event, unless it maps only datasets.
One that is off can then warn about each event, so list the ones it will send.

### Copied fields

An event mapping may list the properties that arrive unchanged, and the
dataset they land in:

```yaml
mappings:
  - event: event:commerce/order.placed
    major: 1
    name: orders
    lands_in: dataset:commerce/orders
    fields:
      - order_id
      - [/customer/id, customer_id]
```

| Key | Rule |
| --- | --- |
| `fields` | List `[source, target]` pairs, or write a bare name for `[name, name]`. Each source is a property of the event major: its name, or a JSON Pointer that starts with `/` for a nested one. A pointer walks object properties only, and writes `~` as `~0` and `/` as `~1`. Each target is one top-level key of `expected.json`, taken literally. A repeated pair fails with `SL-READ-005`, as does any other `~` in a pointer. |
| `lands_in` | A dataset, on an event mapping only. With `fields`, every target must be one of its columns, by [match name](#datasets). |

Without `payload_schema`, Stringline derives an object schema with only the
copied targets, using the event properties' schemas or the dataset columns'
logical types. A dataset source uses its column's match name.

Declare `payload_schema` when a copied column has a type or constraint
Stringline cannot translate to JSON Schema (`SL-SNK-023`). For example,
Stringline translates the ODCS date format `yyyy-MM-dd` to JSON Schema's date
format. Other temporal formats require an authored schema.

Only the listed fields are compared, and only in fixture pairs whose
`input.json` holds the source, `null` included: `expected.json` must hold the
same value at the target. When at least one fixture pair can be read, a copied field
whose source no fixture holds is a warning (`SL-SNK-020`). With an authored
payload schema, what the destination computes, defaults or drops stays
schema-checked: Stringline runs no adapter. Dataset mappings with an authored
schema check the fixture's input column names and output schema.

A source counts as declared under `properties`, also through `allOf`, not
inside `anyOf` or `oneOf`.

With both keys, a property labelled [`indirect` or `direct`](#events) must
land in a column labelled at least as high: `none`, then `indirect`, then
`direct`. A column without a label fails. The property's label is the
strongest of its own, that of a definition it refers to, and those of its
`anyOf` and `oneOf` branches; a label beside a `$ref` cannot lower the
definition's.

### Sink changes

Compared with the merge base, these need the `schema-change-reviewed` label:

- an authored payload schema that changed, that a mapping swapped for another file, or
  that was removed, or a mapping that switched between a derived and an
  authored payload schema;
- a derived payload schema that changed, including when a source property
  or column changed while the field pairs stayed the same;
- a mapping's `fields` list that holds other pairs; their order does not
  count, and a bare name is equivalent to its expanded pair;
- a sink that changes from `enabled: false` to `enabled: true`.

A payload schema change is any difference beyond annotations, tightening and
loosening alike: `true` for `{}`, or `required` in another order, counts. The
annotations are `$id`, `$schema`, `$defs`, `$comment`, `title`,
`description`, `examples`, `default`, `deprecated`, `readOnly`, `writeOnly`
and `x-*`, also beside a `$ref`. Lowering `x-personal-data` counts as a
payload schema change.

The schema and field changes do not apply to a mapping whose event major is `draft` at the
merge base, and are warnings while the sink is off.

Not compared: a new mapping, a new payload schema file, a schema that no
mapping names any more, a mapping's first `fields` list, and a symbolic link
at the merge base, which gets a note.

## Diagnostic codes

A released code keeps its meaning.

| Code | Meaning |
| --- | --- |
| `SL-CLI-001` | the command line or the estate directory cannot be used |
| `SL-CLI-002` | an unexpected failure stopped the run |
| `SL-TOOL-001` | a validator failed |
| `SL-TOOL-002` | a pinned tool is missing or could not be installed |
| `SL-TPL-001` | an estate Makefile, skill or exact release pin differs from the template |
| `SL-TPL-002` | an estate workflow differs from the template |
| `SL-MAN-001` | stringline.yaml cannot be read or parsed |
| `SL-MAN-002` | the stringline pin is missing, malformed or another release |
| `SL-MAN-003` | org is not a GitHub organization handle |
| `SL-MAN-004` | verbs is not a list of snake_case past-tense verbs |
| `SL-MAN-005` | external is not empty |
| `SL-MAN-006` | estate is not a repository pinned at a full commit SHA |
| `SL-MAN-007` | stringline.yaml sets both org and estate |
| `SL-MAN-008` | component is not a component ID |
| `SL-MAN-009` | a uses entry is not a distinct event major or dataset |
| `SL-MAN-010` | property_names is not snake or any |
| `SL-MAN-011` | serving is not a ceiling and a list of BigQuery datasets |
| `SL-READ-001` | a file is not valid YAML |
| `SL-READ-002` | a file is not valid JSON |
| `SL-READ-003` | a required key is missing |
| `SL-READ-004` | a file cannot be read |
| `SL-READ-005` | a file has an unexpected structure |
| `SL-READ-006` | a document is empty or not a mapping |
| `SL-REF-001` | a derived ID is invalid |
| `SL-REF-002` | a reference is not a typed ID |
| `SL-REF-003` | a reference names the wrong kind |
| `SL-REF-004` | a reference names nothing the estate defines |
| `SL-REF-005` | an ID is defined twice |
| `SL-OWN-001` | a CODEOWNERS pattern is not supported |
| `SL-OWN-002` | CODEOWNERS differs from the catalog owners |
| `SL-OWN-003` | a group or user is outside the default namespace |
| `SL-OWN-004` | a declaration or control file has no code owner |
| `SL-OWN-005` | a declared owner is not among the code owners |
| `SL-CAT-001` | a service directory does not match its namespace and name |
| `SL-CAT-002` | an entity kind is in the wrong catalog file |
| `SL-CAT-003` | an OpenAPI API does not point to ./openapi.yaml |
| `SL-CAT-004` | a substitution is not a relative path inside the estate |
| `SL-CAT-005` | a substitution names a missing file |
| `SL-CTX-001` | a context file lacks OKF frontmatter |
| `SL-CTX-002` | OKF frontmatter type is missing or is not a non-blank string |
| `SL-CTX-003` | a context page changed, and other files link to its concept |
| `SL-CTX-004` | a context page has neither a body nor a non-blank description |
| `SL-CTX-005` | a relative link in a context page has a missing or inaccessible target |
| `SL-CON-001` | an ODCS domain, name or id does not match the path |
| `SL-CON-002` | an ODCS contract does not have one schema object |
| `SL-CON-003` | two datasets declare the same address |
| `SL-CON-004` | two columns of a dataset share a match name |
| `SL-CON-005` | a column's personalData is not none, indirect or direct, or is given twice |
| `SL-CON-006` | a contract does not match the packaged ODCS schema |
| `SL-CON-007` | a contract's BigQuery or partition custom property is invalid |
| `SL-SRV-001` | with serving set, a contract does not say where its table lives, or a reader loads a file Stringline does not check |
| `SL-SRV-002` | a served column has no personalData label or one above the serving ceiling |
| `SL-ONT-001` | an ontology name does not match its file or its file is not named after a namespace |
| `SL-ONT-002` | an ontology lacks its default owner |
| `SL-ONT-003` | a concept name has no reversible snake_case ID within the name limit |
| `SL-ONT-004` | a context page has no local ontology concept or its owner differs |
| `SL-ONT-005` | a stub names another concept or one in its own namespace, or disagrees with its target's type, supertypes or identifier |
| `SL-ONT-006` | a mapping has the wrong namespace, name or references, lacks a sibling, or supplies object mappings for a derived concept |
| `SL-ONT-007` | an event concept from an ontology is not an EntityType |
| `SL-SEM-001` | an Ossie model name does not match its file, or the file is not named after a namespace |
| `SL-SEM-002` | an Ossie model does not match the packaged schema |
| `SL-SEM-003` | a metric's source_tables, executable or date_field does not resolve against the contracts |
| `SL-SEM-004` | an executable metric uses disallowed SQL, divides by literal zero or reads a column its contract does not declare, label or type to fit |
| `SL-SEM-005` | a dimension cannot filter or split the executable metrics of its table |
| `SL-SEM-006` | a metric extension key looks like a misspelt reader key |
| `SL-SEM-007` | an executable metric lacks a non-blank description |
| `SL-POL-001` | a Cedar policy lacks @id |
| `SL-POL-002` | a Cedar file cannot be split into policies |
| `SL-EVT-001` | an event file name does not follow \<entity\>.\<action\>.v\<major\>.schema.yaml |
| `SL-EVT-002` | a schema is invalid |
| `SL-EVT-003` | an event title does not match the path |
| `SL-EVT-004` | an event name is too long or its namespace is invalid |
| `SL-EVT-005` | an event uses the reserved namespace otel |
| `SL-EVT-006` | an event action is not a known past-tense verb |
| `SL-EVT-007` | a property name is not a string, or not snake_case where property_names is snake |
| `SL-EVT-008` | a CloudEvents fixture differs from its event |
| `SL-EVT-009` | a fixture does not validate against its schema |
| `SL-EVT-010` | a fixture is in no event major's folder |
| `SL-EVT-011` | a $ref cannot be resolved |
| `SL-EVT-012` | a schema uses a reference form or keyword outside Stringline's JSON Schema subset |
| `SL-EVT-013` | x-event.status is not draft, active or retired |
| `SL-EVT-014` | a CloudEvents fixture breaks the CloudEvents schema |
| `SL-EVT-015` | an x-personal-data label is not none, indirect or direct |
| `SL-EVT-016` | an event's x-event block does not match the packaged schema |
| `SL-EVO-001` | an event schema change breaks payloads valid before |
| `SL-EVO-002` | an event schema change needs the schema-change-reviewed label |
| `SL-EVO-003` | an event major was removed |
| `SL-EVO-004` | a fixture from the merge base was removed |
| `SL-EVO-005` | a fixture from the merge base fails the current schema |
| `SL-EVO-006` | an event major that was active or retired at the merge base became draft |
| `SL-EVO-007` | a sink payload schema changed, was replaced or was removed |
| `SL-EVO-008` | a sink that was off at the merge base is turned on |
| `SL-EVO-009` | the fields a sink mapping lists changed |
| `SL-EVO-010` | a column's personalData label was lowered |
| `SL-EVO-011` | a column's personalData label was removed |
| `SL-EVO-012` | a dataset contract has a breaking change |
| `SL-EVO-013` | a dataset contract was removed |
| `SL-EVO-014` | a dataset stopped being served or the serving ceiling was raised |
| `SL-SNK-001` | a sink profile does not match its file name |
| `SL-SNK-002` | a sink mapping lacks its event major |
| `SL-SNK-003` | a sink mapping names an event major no file declares |
| `SL-SNK-004` | a sink maps an event major twice |
| `SL-SNK-005` | a sink mapping lacks a fixture pair |
| `SL-SNK-006` | a sink fixture does not validate against its schema |
| `SL-SNK-007` | expected.json differs from input.json under the declared transform |
| `SL-SNK-008` | sink fixture pairs are schema-checked only, beside the fields a mapping lists as copies |
| `SL-SNK-009` | an explicit sink needs a name for an event |
| `SL-SNK-010` | a mapped name exceeds max_name |
| `SL-SNK-011` | two events map to one name in a sink |
| `SL-SNK-012` | a sink maps one dataset to one name twice |
| `SL-SNK-013` | a sink mapping has both or neither of event and dataset |
| `SL-SNK-014` | a sink mapping reads a column its dataset does not declare |
| `SL-SNK-015` | a sink mapping copies a property its event major does not declare |
| `SL-SNK-016` | a sink mapping copies two properties to one key |
| `SL-SNK-017` | expected.json does not hold the value of a field the mapping copies |
| `SL-SNK-018` | a sink mapping copies a property to a key that is no column of the dataset it lands in |
| `SL-SNK-019` | a personal event property lands in a column labelled lower or not labelled |
| `SL-SNK-020` | no fixture pair exercises a field a sink mapping copies |
| `SL-SNK-021` | a file or folder under sinks/ is a symbolic link |
| `SL-SNK-022` | a sink profile does not match the packaged schema |
| `SL-SNK-023` | a copied dataset column needs an authored payload schema |
| `SL-GIT-001` | there is no Git history, so breaking-change checks are skipped |
| `SL-GIT-002` | the base has no stringline.yaml, so breaking-change checks may compare nothing |
| `SL-GIT-003` | Git history cannot be read |
| `SL-GIT-004` | the base is HEAD and the estate is clean |
| `SL-EXP-001` | a schema or contract file differs from what export writes for the working estate |
| `SL-LINK-001` | a linked repository lists nothing under uses, or the command does not apply there |
| `SL-LINK-002` | component, a used ID or a used event major is not defined by the estate at the pinned commit |
| `SL-LINK-003` | a linked manifest pins its own repository |
| `SL-LOCK-001` | stringline.lock.json is missing, unreadable or not in the shape sync writes |
| `SL-LOCK-002` | stringline.lock.json has a format this release does not read |
| `SL-LOCK-003` | stringline.lock.json repeats a key |
| `SL-LOCK-004` | stringline.lock.json does not hold the estate stringline.yaml pins |
| `SL-LOCK-005` | stringline.lock.json holds other IDs or event majors than stringline.yaml names |
| `SL-LOCK-006` | a schema or contract file is missing, not in the lock or differs from its sha256 |
| `SL-LOCK-007` | a link, a special file, or a directory that cannot be listed or written stands at the lock, at stringline/ or below stringline/events/ or stringline/contracts/ |
| `SL-LOCK-008` | a name at the lock, at stringline/ or below stringline/events/ or stringline/contracts/ differs only in case from one sync writes |
| `SL-SYNC-001` | the pinned commit cannot be fetched or read |
| `SL-SYNC-002` | the pinned estate has a symlink, a submodule or a path outside the estate |
| `SL-SYNC-003` | the estate at the pinned commit does not check clean, so it has no export |
| `SL-SYNC-004` | stringline.lock.json or a schema or contract file differs from what sync writes for the pinned commit |
| `SL-SYNC-005` | a used event schema has no JSON form or is not JSON Schema 2020-12 |
| `SL-USE-001` | a used dataset lacks a listed column |
| `SL-USE-002` | a used dataset or event major is retired |
| `SL-USE-003` | a used dataset is deprecated |
| `SL-USE-004` | a used event major is a draft |
