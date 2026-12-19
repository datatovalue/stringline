# Stringline conformance

Run `make conformance` from the repository root. Each case runs the CLI in a temporary Git repository. Set `STRINGLINE_CLI` to the executable path of an installed release to run the suite against that release.

```sh
STRINGLINE_CLI=/absolute/path/to/stringline make conformance
```

## Add a case

1. Create `conformance/cases/<area>/<slug>/case.yaml`. Choose one documented rule and write the expected result first.
2. Run `uv run python conformance/run.py --actual <area>/<slug>`. A minus line names a missing diagnostic, a plus line an extra error, and a bang line a forbidden diagnostic. Each line gives the code, file and field.
3. Run `make conformance` for the coverage gate. During development, filter with `--area ont`, `--code SL-EVO-002` or `-k enum`.

```yaml
description: A group belongs to the default namespace.
base: minimal
files:
  org/catalog-info.yaml: |
    kind: Group
    metadata: {namespace: shop, name: team}
    spec: {}
expect:
  exit: 1
  diagnostics:
    - {code: SL-OWN-003, path: org/catalog-info.yaml}
```

- Start from `minimal`, `commerce` (the example), or `empty`. File overlays accept text, `null` to delete, `{from: fixture.yaml}` for a file beside the case, or `{symlink: target}`.
- The runner commits the base and optional `history` on `work`. Use `branches: {<name>: <files>}` to fork from there. Final `files` stay uncommitted on `work` unless you set `commit: true`. Compare commits with `command: check --base HEAD^` or `--base <branch>`. Use `reviewed: true` for the review label or `unborn: true` for a repository without commits.
- List every error once per occurrence. Exit 2 covers a rejected command or a linked repository that cannot be checked. Use `path: null` for no file. Omit `field` for no field. Use `contains` to distinguish messages at the same location. Require a warning or note with `severity`, or forbid it with `expect.absent: [warning:SL-SNK-020]`.
- The default command is `check`. Use `expect.json_subset` or `expect.json_exact` for index or Cedar output. Lists match in any order. Exact matching also rejects extra keys and items. Use `stdout_contains`, `stdout_absent`, `stderr_contains` or `stderr_absent` under `expect` for text-mode output, and `created` for init files. Each takes a list of strings.
- For write modes, use `expect.files` mapping each path to `null` (must not exist), exact UTF-8 text (keeping `\r\n`), or `{contains?, absent?, json_subset?, json_exact?}`.
- For permission cases, `modes` maps fixture paths to quoted octal permissions such as `"555"`. The runner applies them only while the command runs and skips these cases when run as root.
- Set `origin` to configure the temporary repository’s Git remote without fetching. For `agents install --global`, output paths and optional `claude_config_dir` are relative to the temporary home, with the working repository at `repo/`. Structured file assertions read `.yaml` and `.yml` as YAML and other files as JSON.
- Use `env` to set supported feature switches for the CLI subprocess. The runner accepts `STRINGLINE_DEBUG` as a quoted string. Use `expect.traceback: true` to require a traceback on stderr, with a failing exit and an empty diagnostics list.
- For full checks, set `VACUUM`, `OASDIFF`, `DATACONTRACT`, `OSSIE` or `CEDAR` under `env` to `pass`, `fail` or `missing` to select a runner-owned stand-in.
  Use `error` for exit status 2. This simulates a tool execution failure, including for `DATACONTRACT`, where `fail` emits a breaking-change report and exits 1.
- The runner repeats successful installs (`init` and `agents install`) and checks that paths, contents, and file modification times stay the same. It also checks this for `--check` and failed syncs.
- For `sync` or `sync --check`, set `estate: {}` or supply an overlay on the commerce example. The runner commits this local estate and expands `@ESTATE_REV@` in inline consumer files and `expect.files`.
- Each layer needs a successful witness in `valid/` with `layers: [<layer>]`. Each diagnostic needs an expectation, or a one-line reason in `uncovered.yaml` explaining why the CLI cannot produce it.
