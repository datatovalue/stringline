- **Metric checks.** `check` warns about likely misspellings of `executable`,
  `source_tables` and `date_field` (`SL-SEM-006`). An executable metric
  needs a non-blank description (`SL-SEM-007`) and fails if it divides by
  literal zero (`SL-SEM-004`). A missing metric owner now names the key
  to add and the ID it takes (`SL-REF-002`).
- **Context pages.** Add a body after the frontmatter (`SL-CTX-004`) and
  fix relative Markdown links to missing paths (`SL-CTX-005`).
