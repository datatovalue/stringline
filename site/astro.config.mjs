import { defineConfig } from "astro/config";
import { satteri } from "@astrojs/markdown-satteri";
import starlight from "@astrojs/starlight";
import { route } from "./src/repo-docs.mjs";

const repository = new URL("../", import.meta.url);
const site = "https://stringline.org";
const github = "https://github.com/datatovalue/stringline/";

// The H1 is the page title, which Starlight prints itself. A relative link points at another page of
// the site, or at a file (blob) or directory (tree) in the repository on GitHub.
const repoDocs = {
  name: "repo-docs",
  heading(node, ctx) {
    if (node.depth === 1) ctx.removeNode(node);
  },
  link(node, ctx) {
    if (/^([a-z]+:|#)/.test(node.url)) return;
    const target = new URL(node.url, ctx.fileURL);
    const path = target.pathname.slice(repository.pathname.length);
    const page = route(path);
    const kind = path.endsWith("/") ? "tree" : "blob";
    ctx.setField(node, "url", (page ? `/${page}/` : `${github}${kind}/stable/${path}`) + target.hash);
  },
};

// Multi-column docs tables stack on narrow screens with column labels, matching the landing page table.
const tableLabels = {
  name: "table-labels",
  element: {
    filter: ["table"],
    visit(node, ctx) {
      const elements = (n) => (n?.children ?? []).filter((c) => c.type === "element");
      const head = elements(node).find((c) => c.tagName === "thead");
      const body = elements(node).find((c) => c.tagName === "tbody");
      const labels = elements(elements(head)[0]).map((th) => ctx.textContent(th).trim());
      if (!body || labels.length < 3) return;
      ctx.setProperty(node, "data-stack", "");
      for (const row of elements(body)) {
        elements(row).forEach((cell, i) => {
          if (i > 0 && labels[i]) ctx.setProperty(cell, "data-label", labels[i]);
        });
      }
    },
  },
};

export default defineConfig({
  site,
  output: "static",
  // HTML whitespace rules, not Astro 7's JSX default: a line break between a word and a link stays a space.
  compressHTML: true,
  markdown: { processor: satteri({ mdastPlugins: [repoDocs], hastPlugins: [tableLabels] }) },
  integrations: [
    starlight({
      title: "Stringline",
      description: "Declare your data estate in Git: events, data contracts, an ontology, metrics, owners and access policies on open standards, checked in CI.",
      favicon: "/favicon.svg",
      social: [{ icon: "github", label: "GitHub", href: github }],
      disable404Route: true,
      head: [
        { tag: "link", attrs: { rel: "icon", href: "/favicon.ico", sizes: "32x32" } },
        { tag: "link", attrs: { rel: "icon", href: "/favicon.png", type: "image/png", sizes: "32x32" } },
        { tag: "link", attrs: { rel: "apple-touch-icon", href: "/apple-touch-icon.png" } },
        { tag: "meta", attrs: { property: "og:image", content: `${site}/og.png` } },
        { tag: "meta", attrs: { property: "og:image:width", content: "1200" } },
        { tag: "meta", attrs: { property: "og:image:height", content: "630" } },
        { tag: "meta", attrs: { property: "og:image:alt", content: "Stringline — Declare your data estate in Git." } },
      ],
      customCss: ["./src/styles/docs.css"],
      components: {
        SiteTitle: "./src/components/Wordmark.astro",
        // The docs follow the system colour scheme, initially and on live changes, as the landing page does.
        ThemeProvider: "./src/components/SystemTheme.astro",
        ThemeSelect: "./src/components/NoThemeSelect.astro",
      },
      markdown: { processedDirs: [".."] },
      // Plain code blocks, sharing the landing page's metrics and focus ring. `npm run build` passes --force
      // because cached Markdown would keep its link to the old code-block stylesheet after a change here.
      expressiveCode: {
        defaultProps: { frame: "code" },
        styleOverrides: {
          borderRadius: "var(--radius)",
          borderColor: "var(--border)",
          focusBorderColor: "var(--accent)",
          codeLineHeight: "var(--leading-code)",
          codePaddingBlock: "var(--code-pad-y)",
          codePaddingInline: "var(--code-pad-x)",
        },
      },
      sidebar: ["docs", "docs/concepts", "docs/linking", "docs/recipes", "docs/reference", "docs/versioning", "docs/changelog"],
    }),
  ],
});
