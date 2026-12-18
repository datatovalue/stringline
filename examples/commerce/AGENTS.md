# Declarations

Fetch the target branch. Run `make check BASE_REF=origin/main` and
`make index`. `org` in `stringline.yaml` names the GitHub organization;
CODEOWNERS owners are `@<org>/<group>`, or `@<login>` for a user.
Put this estate's own settings and extra checks in `estate.mk`, never in
the Makefile; `make check` runs the targets it names in `ESTATE_CHECKS`.

Upgrade in one PR. Apply Makefile and workflow changes. Update
`stringline.yaml` for major.minor changes only. Run
`stringline agents install --repo .` with the new release; commit both skill
copies and `AGENTS.md`; refresh personal copies with `--global`.

Use unversioned `kind:namespace/name`. Namespaces match `[a-z][a-z0-9]{0,30}`;
groups and users use `default`. Names are dot-separated snake_case segments, up
to 63 characters. Groups may also use GitHub team slugs. User names are
lowercase GitHub logins. Event titles are `<namespace>.<entity>.<action>` (≤63
characters). The entity may contain dots. Event property names are snake_case
unless `property_names: any`. When an event references an ontology concept, read
its relationship sentences and declare any new entity before the event.
After editing `semantic/`, run `make semantic`
to check mappings against fields.

| Kind | Location |
| --- | --- |
| group, user, domain, system, resource | `org/catalog-info.yaml` |
| concept | `semantic/<namespace>.ontology.yaml`, otherwise a `context/` page |
| | A context page needs a non-empty string OKF `type`. |
| component, api | `services/<namespace>.<name>/catalog-info.yaml` |
| API definition | `services/<namespace>.<name>/openapi.yaml` |
| event | `events/<namespace>/<entity>.<action>.v<major>.schema.yaml` |
| dataset | `contracts/<namespace>/<name>.odcs.yaml` |
| metric | `semantic/<namespace>.ossie.yaml` |
| standalone mapping | `semantic/<namespace>.mapping.yaml` |
| sink profile | `sinks/<sink>.yaml` |
| policy | `policies/*.cedar` |

An event major's `x-event.status` is `draft`, `active` or `retired`. A
major that is `draft` at the merge base may change, or be removed, without
a new major; once merged as `active` or `retired` it never returns to `draft`.
A sink with `enabled: false` is checked in full; linked repositories do
not see it. While it is off, `stringline check` reports what would fail it
as warnings, but `make events` still fails a profile the sink schema refuses,
and an error in a file an enabled sink or an event shares stays an error.
An event mapping may list `fields`, `[source, target]` pairs checked as
copies in each fixture pair, and `lands_in`, a dataset whose columns and
personal-data labels the targets must meet. A changed payload schema or
`fields` list, or a sink turned on, needs the `schema-change-reviewed` label.
Label personal data `none`, `indirect` or `direct`: `x-personal-data` on
an event property, `personalData` in a column's `customProperties`. A
column without a label is `unassessed`, never `none`.
A contract names what it is built from in `customProperties`: `sourceEvent` for
an event, `sourceDataset` for each upstream dataset. Keep old majors. Event
payloads live in `events/fixtures/<namespace>/<entity>.<action>.v<major>/`,
mapping pairs in `sinks/fixtures/`.

<!-- stringline:begin (managed by stringline agents install) -->
Before adding or changing events, tracking, tables, datasets, metrics, sinks,
APIs or schemas, use the `stringline` skill: find the Stringline estate,
declare the change there first, then implement and run its checks.
<!-- stringline:end -->
