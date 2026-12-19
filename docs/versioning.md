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
stringline: "0.2"
```

```text
# requirements-stringline.txt contains the exact release that make check and CI install
stringline==0.2.0
```

A CLI of another major.minor refuses to run `check` or `index` on the
estate, so an upgrade is always a deliberate pull request.

## Upgrading an estate

In one pull request:

1. Read the changelog entry for the new release.
2. Run `stringline init --update` with the new release from the estate directory.
3. Review the diff and reapply any workflow customizations.
4. Run `make check`.

The update refreshes the Makefile, the workflow, both skill copies, the managed
block in `AGENTS.md` and the exact pin in `requirements-stringline.txt`. It
changes the `stringline:` pin when the major.minor changes. Keep your own
settings in [`estate.mk`](reference.md#estatemk).

Dependabot can bump the exact pin. Run `stringline init --update` with that
release in the same pull request to bring the managed files up to date.
Refresh personal skill copies with `stringline agents install --global`.

## Upgrading a linked repository

In one pull request:

1. Run `stringline init --update` with the new release from the linked
   repository root. It refreshes both workflows and the `stringline:` pin.
2. Review the diff and reapply any workflow customizations. For a committed
   wheel, replace the file and set its path in `STRINGLINE_SOURCE` and its
   `STRINGLINE_SHA256` again.
3. Run `stringline sync` and `stringline check` with the new release, and
   commit the result.

The layout of the synced files follows the release that wrote them, so use
one release per repository. The lock carries a format number: a lock in
another format fails `check` and `sync --check` with `SL-LOCK-002` until the
`sync` in step 3 rewrites it.

For the move to format 3, upgrade the estate first. Pin its upgraded commit
in each linked repository and run `stringline sync`. The linked CLI checks
the pinned estate with its own rules. Wait until all linked repositories
have upgraded before using declaration syntax only the new release reads.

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
[`VERSIONS`](../src/stringline/data/vendor/VERSIONS). Stringline pins the
validators it installs or runs by default. A release that moves one of these says so in
the changelog.
