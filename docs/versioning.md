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
stringline: "0.3"
```

```text
# requirements-stringline.txt contains the exact release that make check and CI install
stringline==0.3.0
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

### From 0.2 to 0.3

Run step 2 as `uvx --from stringline==0.3.0 stringline init --update`. It sets
the `stringline:` pin to `"0.3"` and installs the new workflow.

With that workflow, a push to `main` counts as reviewed only when one merged,
labelled pull request accounts for all of it. Merge changes that need
`schema-change-reviewed` with a squash, a merge commit or a single-commit
rebase. See [Schema changes](reference.md#schema-changes).

An estate that passed 0.2 can report these diagnostics under 0.3:

| Diagnostic | How to fix it |
| --- | --- |
| `SL-CON-007` | Correct the `partitionField`, `requirePartitionFilter`, `bigqueryProject` or `bigqueryDataset` custom property the message names. |
| `SL-SEM-003` | Make the metric's `source_tables`, `executable` and `date_field` match a contract, as [Metric keys](reference.md#metric-keys) describes, or remove those keys. |

The checks under [Serving](reference.md#serving) start only when you add
`serving` to `stringline.yaml`.

### From 0.1 to 0.2

Start on an upgrade branch. To run step 2 with the new release, use
`uvx --from stringline==0.2.0 stringline init --update`. The update sets the
`stringline:` pin to `"0.2"`.

Before running `make check`, move custom checks that used the old Makefile's
internal targets or variables into [`estate.mk`](reference.md#estatemk).
List the custom targets in `ESTATE_CHECKS` so `make check` runs them. Use
`check`, `index` and `install-ci` as the supported estate targets.

An estate that passed 0.1 can report these diagnostics under 0.2:

| Diagnostic | How to fix it |
| --- | --- |
| `SL-CTX-002` | Give each `context/<namespace>/*.md` page a non-blank string `type` in its OKF frontmatter, such as `type: Business Concept`. |
| `SL-OWN-004` | Cover the reported declaration or control file in the repository's `CODEOWNERS`. A rule such as `* @acme/data` can supply a default owner. Keep finer rules where different people or teams review a path, and make sure the last matching rule names an owner. |
| `SL-TOOL-002` | For a missing validator, run `make install-ci` with `pipx` available, then rerun the check. If installation fails, follow the error for the affected tool. |

In the repository's branch protection settings or ruleset, require review from
code owners and require the Stringline workflow's `check` status before merge.

## Upgrading a linked repository

In one pull request:

1. Run `stringline init --update` with the new release from the linked
   repository root. It refreshes both workflows and the `stringline:` pin.
2. Review the diff and reapply any workflow customizations. For a committed
   wheel, replace the file and set its path in `STRINGLINE_SOURCE` and its
   `STRINGLINE_SHA256` again.
3. Before the first 0.2 sync, inspect `stringline/contracts/`, including
   hidden and untracked files. Move anything you want to keep outside that
   directory. Sync removes files there that it does not manage.

   Add this line to `.gitattributes`. It preserves the exact contract bytes
   so the lock digest matches after checkout. Place it after
   `stringline/** text eol=lf` if that rule is present.

   ```gitattributes
   stringline/contracts/** -text
   ```

4. If the repository has the `stringline` skill installed, refresh it with
   `stringline agents install --repo .` using the new release.
5. Run `stringline sync` and `stringline check` with the new release, and
   commit the result.

The layout of the synced files follows the release that wrote them, so use
one release per repository. The lock carries a format number: a lock in
another format fails `check` and `sync --check` with `SL-LOCK-002` until the
`sync` in step 5 rewrites it.

For the move to format 3, upgrade the estate first. Pin its upgraded commit
in each linked repository and run `stringline sync`. The linked CLI checks
the pinned estate with its own rules. Wait until all linked repositories
have upgraded before using declaration syntax only the new release reads.

For a mapping-form pin in `stringline.yaml`, set `estate.rev` to the full SHA
of the estate's upgrade commit or a later commit. For `owner/repo@SHA` form,
replace the SHA after `@`. The new lock uses format 3, and `stringline sync`
writes each used dataset's ODCS file under `stringline/contracts/`.

Point producer tests at the synced schemas in `stringline/events/`. For a
repository with warehouse access, follow the
[warehouse test recipe](recipes.md#test-against-a-warehouse) to test the synced
contract.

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
[`VERSIONS`](../src/stringline/data/vendor/VERSIONS). `stringline install-tools`
verifies the SHA-256 digests of the pinned Vacuum, oasdiff and Cedar release
archives before installing their binaries. Checks can use an executable already
on `PATH` without verifying its version. A release that moves one of these says
so in the changelog.
