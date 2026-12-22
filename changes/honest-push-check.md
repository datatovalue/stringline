- **Honest push check.** A push to `main` accepts review-class changes only
  when exactly one merged, same-repository pull request accounts for the whole
  push, it still has the `schema-change-reviewed` label, and its head carries
  the waiver status that adding the label recorded. Direct pushes,
  multi-commit rebases and failed GitHub lookups now fail on those changes
  instead of passing them as accepted notes.
- A push whose replaced commit is missing from the checkout fails instead of
  silently comparing with `HEAD`.
- When there may be nothing to compare (`SL-GIT-001`, `SL-GIT-002`,
  `SL-GIT-004`), the `check` summary says event compatibility is not confirmed
  instead of listing it as passed. `SL-GIT-002` no longer claims that nothing
  was compared: a base without a `stringline.yaml` can still hold declarations.
- Estates pick up the new workflow with `stringline init --update`.
