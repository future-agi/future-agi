/** Step 5, dependencies (SPEC §4.2 row 5): D1 only @omega/*, D2 no install scripts, D3 no other registry and no lock file. */
import { block } from "./findings.mjs";

const FIELDS = ["dependencies", "devDependencies", "peerDependencies", "optionalDependencies"];
const SCRIPTS = ["preinstall", "install", "postinstall", "prepare"];
const LOCKFILES = ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock"];
/** With one of these in package.json npm fetches packages that nobody sees among the dependencies. */
const STEERS = ["overrides", "workspaces", "bundleDependencies", "bundledDependencies"];

export function dependencyFindings(files) {
  const out = [];
  for (const [rel, data] of files) {
    const base = rel.slice(rel.lastIndexOf("/") + 1);
    if (base === "package.json") {
      let pkg;
      try {
        pkg = JSON.parse(data.toString("utf8"));
      } catch {
        out.push(block("dependencies", "D1", rel, "package.json does not parse", { fix: "fix the JSON" }));
        continue;
      }
      for (const field of FIELDS) {
        for (const name of Object.keys(pkg?.[field] ?? {})) {
          if (!name.startsWith("@omega/")) out.push(block("dependencies", "D1", rel, `${field} names ${name}; entries depend only on @omega/* packages`, { fix: `remove ${name}` }));
        }
      }
      for (const field of STEERS) {
        if (pkg?.[field] !== undefined) out.push(block("dependencies", "D1", rel, `${field} changes which packages npm installs`, { fix: `remove ${field}` }));
      }
      for (const script of SCRIPTS) {
        if (pkg?.scripts?.[script] !== undefined) out.push(block("dependencies", "D2", rel, `a ${script} script runs at install time`, { fix: `remove scripts.${script}` }));
      }
    }
    if (base === ".npmrc" || base === ".yarnrc" || base === ".yarnrc.yml") out.push(block("dependencies", "D3", rel, `${base} can point installs at another registry`, { fix: "delete it" }));
    if (LOCKFILES.includes(base)) out.push(block("dependencies", "D3", rel, `${base} pins packages that no review sees`, { fix: "delete it" }));
  }
  return out;
}
