# Contributing

Stringline is MIT licensed, and so is what you contribute.

## Run the checks

You need Git, [uv](https://docs.astral.sh/uv/), Make and Node.js (for `npx`),
and Cedar and oasdiff on your `PATH`. Install those two at their pinned
versions:

```sh
make -C examples/commerce install-cedar CEDAR_DIR="$HOME/.local/bin"
make -C examples/commerce install-oasdiff OASDIFF_DIR="$HOME/.local/bin"
```

Run what CI runs:

```sh
make check
```

It runs the unit tests, the self-test, the example estate's checks and a
fresh `stringline init`, plus the conformance suite. To run the unit tests
alone:

```sh
uv run --python 3.12 --locked python -m unittest discover -s tests
```

Run the [black-box conformance cases](conformance/README.md) with `make conformance`.

## Pull requests

- One change per pull request.
- Add a test for each behaviour you add or change. Tests live in
  `tests/test_stringline.py`.
- A new diagnostic code goes in the registry, `CODES` in
  `src/stringline/diagnostics.py`, with a test that triggers it and a row in
  the code table in `docs/reference.md`. A released code keeps its meaning:
  never reuse one.
- If you change the skill, run
  `uv run stringline agents install --repo examples/commerce` and commit the
  example's copies. If you change the `AGENTS.md` template, apply the same
  edits to the example's map.
- Files under `src/stringline/data/vendor/` are third-party copies. Change
  them upstream.

## The `schema-change-reviewed` label

Some schema changes break no payload but still need a person to look: an
optional property added to an open object, a property made optional, a
loosened bound, a changed sink payload schema or `fields` list, a sink turned
on. `stringline check` fails on them until the pull request has the
`schema-change-reviewed` label.

The label says a maintainer reviewed the change. It does not let a breaking
change through. In this repository it applies to changes under
`examples/commerce`.
