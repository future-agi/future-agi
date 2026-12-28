/** Step 5, dependencies (SPEC §4.2 row 5): D1 only @omega/* by published names, D2 scripts from a short list, D3 no other registry and no lock file. */
import { block } from "./findings.mjs";

const FIELDS = ["dependencies", "devDependencies", "peerDependencies", "optionalDependencies"];
// What an entry's scripts may be called. The registry has the same list (futureagi/omega_hub/services/starting.py).
const SCRIPTS = ["build", "dev", "format", "lint", "start", "test", "typecheck"];
// By names in small letters: a file system may not tell Package-Lock.json apart.
const LOCKFILES = ["package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"];
const SETTINGS = [".npmrc", ".yarnrc", ".yarnrc.yml", "pnpm-workspace.yaml", ".pnpmfile.cjs", ".pnpmfile.mjs", "pnpmfile.js", "package.yaml", "package.json5", "bunfig.toml"];
/** With one of these in package.json a package manager fetches packages that nobody sees among the dependencies. */
const STEERS = ["overrides", "resolutions", "workspaces", "bundleDependencies", "bundledDependencies", "pnpm", "packageManager", "devEngines"];

/** The published package of an Omega package: "@omega/core": "npm:@future-agi/omega-core@^1". */
const published = (name) => `npm:@future-agi/omega-${name.slice("@omega/".length)}@`;

/** A key that stands twice at one level of this JSON text, or null. A package.json has each key once, so that everybody reads the same one. */
function repeatedKey(text) {
  const open = [];
  for (const [token] of text.matchAll(/"(?:[^"\\]|\\.)*"|[{}[\],]/g)) {
    const level = open.at(-1);
    if (token === "{") open.push({ keys: new Set(), next: true });
    else if (token === "[") open.push({ next: false });
    else if (token === "}" || token === "]") open.pop();
    else if (token === ",") level.next = Boolean(level.keys);
    else if (level?.next) {
      const key = JSON.parse(token);
      if (level.keys.has(key)) return key;
      level.keys.add(key);
      level.next = false;
    }
  }
  return null;
}

/** D1: each key once, and no `__proto__`. */
function keyFindings(rel, text, pkg) {
  const out = [];
  const twice = repeatedKey(text);
  if (twice !== null) out.push(block("dependencies", "D1", rel, `${JSON.stringify(twice.slice(0, 40))} stands twice at one level`, { fix: "keep one of them" }));
  if (pkg !== null && typeof pkg === "object" && Object.hasOwn(pkg, "__proto__")) out.push(block("dependencies", "D1", rel, "__proto__ is no field of package.json", { fix: "remove __proto__" }));
  return out;
}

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
  const made = [...files.keys()].find((rel) => rel.split("/").some((part) => part.toLowerCase() === ".omega"));
  if (made) out.push(block("dependencies", "D3", made, ".omega holds what a run of the entry has left", { fix: "delete the .omega folder" }));
  for (const [rel, data] of files) {
    const base = rel.slice(rel.lastIndexOf("/") + 1);
    if (base.toLowerCase() === "package.json") {
      let pkg;
      try {
        pkg = JSON.parse(data.toString("utf8"));
        out.push(...keyFindings(rel, data.toString("utf8"), pkg));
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
        for (const [name, spec] of Object.entries(asked)) {
          if (!name.startsWith("@omega/")) out.push(block("dependencies", "D1", rel, `${field} names ${name}; entries depend only on @omega/* packages`, { fix: `remove ${name}` }));
          else if (typeof spec !== "string" || !spec.startsWith(published(name))) {
            out.push(block("dependencies", "D1", rel, `${field} does not take ${name} from its published package`, { fix: `write "${name}": "${published(name)}^1"` }));
          }
        }
      }
      for (const field of STEERS) {
        if (pkg?.[field] !== undefined) out.push(block("dependencies", "D1", rel, `${field} changes which packages are installed`, { fix: `remove ${field}` }));
      }
      out.push(...scriptFindings(rel, pkg?.scripts));
      if (pkg?.bin !== undefined || pkg?.directories?.bin !== undefined) {
        out.push(block("dependencies", "D2", rel, "bin gives commands of its own; an entry is started by run.keyless", { fix: "remove bin" }));
      }
    }
    if (SETTINGS.includes(base.toLowerCase())) out.push(block("dependencies", "D3", rel, `${base} changes what an install does`, { fix: "delete it" }));
    if (LOCKFILES.includes(base.toLowerCase())) out.push(block("dependencies", "D3", rel, `${base} pins packages that no review sees`, { fix: "delete it" }));
  }
  return out;
}
