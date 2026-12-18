import { readFileSync } from "node:fs";
import { defineCollection } from "astro:content";
import { glob } from "astro/loaders";
import { docsSchema } from "@astrojs/starlight/schema";
import { route } from "./repo-docs.mjs";

const files = glob({ base: "..", pattern: ["docs/*.md", "CHANGELOG.md"], generateId: ({ entry }) => route(entry)! });

export const collections = {
  docs: defineCollection({
    loader: {
      ...files,
      // A page's title is its H1, so the files need no frontmatter.
      load: (context) =>
        files.load({
          ...context,
          parseData: (entry) =>
            context.parseData({
              ...entry,
              data: { title: readFileSync(entry.filePath!, "utf8").match(/^# (.+)$/m)?.[1], ...entry.data },
            }),
        }),
    },
    schema: docsSchema(),
  }),
};
