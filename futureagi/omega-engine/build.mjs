// Writes dist/engine.mjs, the whole program in one file, and the notices of the code in it.
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { build } from "esbuild";

const { metafile } = await build({
  absWorkingDir: import.meta.dirname,
  entryPoints: ["engine.mjs"],
  outfile: "dist/engine.mjs",
  bundle: true,
  format: "esm",
  platform: "node",
  target: "node26",
  // The comments with a licence are in the notices.
  legalComments: "none",
  metafile: true,
});

const inRoot = (path) => new URL(path, import.meta.url);
const files = Object.keys(metafile.inputs);
const notices = [];

const packages = files.map(
  (file) => file.match(/^node_modules\/((?:@[^/]+\/)?[^/]+)\//)?.[1],
);
for (const name of [...new Set(packages)].filter(Boolean).sort()) {
  const folder = `node_modules/${name}`;
  const { version, license } = JSON.parse(
    await readFile(inRoot(`${folder}/package.json`), "utf8"),
  );
  // A package without a LICENSE file stops the build, so that somebody looks at it.
  notices.push([
    `${name} ${version} (${license})`,
    await readFile(inRoot(`${folder}/LICENSE`), "utf8"),
  ]);
}

// Code that a package took from somebody else carries its licence in a comment.
for (const file of files.sort()) {
  const code = await readFile(inRoot(file), "utf8");
  for (const [comment] of code.matchAll(/\/\*[\s\S]*?\*\//g)) {
    if (/copyright \(c\)|permission is hereby granted/i.test(comment)) {
      const text = comment.replace(/^\/\*+|\*\/$/g, "");
      notices.push([file, text.replace(/^ \* ?/gm, "")]);
    }
  }
}

const line = "=".repeat(80);
await mkdir(inRoot("dist/"), { recursive: true });
await writeFile(
  inRoot("dist/THIRD-PARTY-NOTICES.txt"),
  notices
    .map(([title, text]) => `${line}\n${title}\n${line}\n\n${text.trim()}\n`)
    .join("\n"),
);
