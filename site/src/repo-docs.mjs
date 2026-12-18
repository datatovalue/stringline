// The docs are the repository's own Markdown, written to read well on GitHub: docs/*.md and CHANGELOG.md.
// Returns the site route of a path in the repository, or undefined if the site has no page for it.
export function route(path) {
  if (path === "CHANGELOG.md") return "docs/changelog";
  const page = path.match(/^docs\/([^/]+)\.md$/)?.[1];
  return page && (page === "README" ? "docs" : `docs/${page}`);
}
