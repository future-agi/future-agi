/** Step 5, dependencies (SPEC §4.2 row 5): D1 only @omega/*, D2 scripts from a short list, D3 no other registry and no lock file. */
import { block } from "./findings.mjs";

const FIELDS = ["dependencies", "devDependencies", "peerDependencies", "optionalDependencies"];
// What an entry's scripts may be called. The registry has the same list (futureagi/omega_hub/services/starting.py).
const SCRIPTS = ["build", "dev", "format", "lint", "start", "test", "typecheck"];
// By names in small letters: a file system may not tell Package-Lock.json apart.
const LOCKFILES = ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"];
const SETTINGS = [".npmrc", ".yarnrc", ".yarnrc.yml", "pnpm-workspace.yaml", ".pnpmfile.cjs", ".pnpmfile.mjs", "bunfig.toml"];
/** With one of these in package.json a package manager fetches packages that nobody sees among the dependencies. */
const STEERS = ["overrides", "resolutions", "workspaces", "bundleDependencies", "bundledDependencies", "pnpm", "packageManager"];

/** D2: the scripts of a package.json. */
function scriptFindings(rel, scripts) {
  if (scripts === undefined) return [];
  if (scripts === null || typeof scripts !== "object" || Array.isArray(scripts)) {
    return [block("dependencies", "D2", rel, "scripts is no list of names and commands", { fix: 'write { "test": "node --test" }, or remove scripts' })];
  }
  const others = Object.keys(scripts).filter((name) => !SCRIPTS.includes(name));
  if (!others.length) return [];
  const named = others.slice(0, 5).map((name) => JSON.stringify(name.slice(0, 40))).join(", ") + (others.length > 5 ? ` and ${others.length - 5} more` : "");
  return [block("dependencies", "D2", rel, `scripts names ${named}; an entry's scripts are called ${SCRIPTS.join(", ")}`, { fix: "remove it, or give it one of these names" })];
}

export function dependencyFindings(files) {
  const out = [];
  for (const [rel, data] of files) {
    const base = rel.slice(rel.lastIndexOf("/") + 1);
    if (base.toLowerCase() === "package.json") {
      let pkg;
      try {
        pkg = JSON.parse(data.toString("utf8"));
      } catch {
        out.push(block("dependencies", "D1", rel, "package.json does not parse", { fix: "fix the JSON" }));
        continue;
      }
      for (const field of FIELDS) {
        const asked = pkg?.[field];
        if (asked === undefined) continue;
        // npm takes the places of any other value as names: "devDependencies": "1" installs the package named "0".
        if (asked === null || typeof asked !== "object" || Array.isArray(asked)) {
          out.push(block("dependencies", "D1", rel, `${field} is no list of names and versions`, { fix: `write { "<name>": "<version>" }, or remove ${field}` }));
          continue;
        }
        for (const name of Object.keys(asked)) {
          if (!name.startsWith("@omega/")) out.push(block("dependencies", "D1", rel, `${field} names ${name}; entries depend only on @omega/* packages`, { fix: `remove ${name}` }));
        }
      }
      for (const field of STEERS) {
        if (pkg?.[field] !== undefined) out.push(block("dependencies", "D1", rel, `${field} changes which packages are installed`, { fix: `remove ${field}` }));
      }
      out.push(...scriptFindings(rel, pkg?.scripts));
    }
    if (SETTINGS.includes(base.toLowerCase())) out.push(block("dependencies", "D3", rel, `${base} changes what an install does`, { fix: "delete it" }));
    if (LOCKFILES.includes(base.toLowerCase())) out.push(block("dependencies", "D3", rel, `${base} pins packages that no review sees`, { fix: "delete it" }));
  }
  return out;
}
