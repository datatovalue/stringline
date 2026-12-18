# Versioning

Stringline releases are `major.minor.patch`. Before 1.0, a minor release may
change what an estate must look like; the [changelog](../CHANGELOG.md) says
what to do for each one.

Two things stay stable across releases:

- A [diagnostic code](reference.md#diagnostic-codes) keeps its meaning.
- An ID keeps its form, `<kind>:<namespace>/<name>`.

## The pins in an estate

An estate pins Stringline twice:

```yaml
# stringline.yaml: the major.minor this estate is written for
stringline: "0.1"
```

```make
# Makefile: the exact release that make check and CI install
STRINGLINE_SOURCE ?= git+https://github.com/datatovalue/stringline@v0.1.0
```

A CLI of another major.minor refuses to run `check` or `index` on the
estate, so an upgrade is always a deliberate pull request.

![Diagram: An estate pins the major.minor rule set in stringline.yaml and the exact CLI and validator versions in Makefile; a linked repository pins STRINGLINE_SOURCE, the 40-character estate commit SHA and the stringline.lock.json format version, while diagnostic codes and typed ID syntax stay stable across releases.](images/versioning-pins.svg)

## Upgrading an estate

In one pull request:

1. Read the changelog entry for the new release.
2. Run `stringline init .` from the new release in an empty directory, and
   copy the changes in its `Makefile` and workflow into yours. With your own
   settings in [`estate.mk`](reference.md#estatemk), copy the `Makefile`
   whole.
3. Set the new major.minor in `stringline.yaml`, if it changed.
4. Run `stringline agents install --repo .` with the new release; commit both
   skill copies and `AGENTS.md`; refresh personal copies with `--global`.
5. Run `make check`.

## Upgrading a linked repository

In one pull request:

1. Set the new release in `STRINGLINE_SOURCE` in both workflows. For a
   committed wheel, replace the file and its `STRINGLINE_SHA256`.
2. Set the new major.minor in `stringline.yaml`, if it changed.
3. Run `stringline sync` and `stringline check` with the new release, and
   commit the result.

The layout of the synced files follows the release that wrote them, so use
one release per repository. The lock carries a format number: a lock in
another format fails `check` and `sync --check` with `SL-LOCK-002` until the
`sync` in step 3 rewrites it.

## Pinned standards

Each release checks against fixed versions of the standards it builds on:

| Standard | Version |
| --- | --- |
| JSON Schema | 2020-12 |
| CloudEvents | 1.0.2 |
| ODCS | v3.2.0 |
| Apache Ossie semantic model, ontology and mapping | 0.3.0.dev0, at commit `225f0d1` |
| OpenAPI | 3.1 |
| Cedar | CLI 4.15.0 |

The ODCS, Ossie and CloudEvents schemas and Ossie's validator ship inside
Stringline, each recorded with its upstream commit and SHA-256 in
[`VERSIONS`](../src/stringline/data/vendor/VERSIONS). The estate `Makefile`
pins every validator it runs. A release that moves one of these says so in
the changelog.
