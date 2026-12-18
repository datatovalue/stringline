# Security

## Report a vulnerability

Report it privately. Open the
[Security tab](https://github.com/datatovalue/stringline/security) of this
repository and choose **Report a vulnerability**. Do not open a public issue.

Say what you found, how to reproduce it and which version you ran
(`stringline version`).

## Scope

- The checker: the `stringline` command and the files it ships.
- The workflows and the Makefile that `stringline init` writes, and the
  workflow templates for linked repositories.

For example: a check that prints a secret or a payload value, a file read or
written outside the estate, or a workflow that exposes a token.

Report a flaw in a third-party validator that `make check` runs to that
project.

## Supported versions

The latest 0.1.x release gets security fixes.
