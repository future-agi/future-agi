#!/usr/bin/env node
// The customer's-journey check (writing-e2e-flows, "The journey rule").
//
// A browser test signs in through the sign-in page and reaches the feature by clicks and typing.
// This reads, with the TypeScript parser, the files a branch adds or changes under e2e/flows and
// e2e/lib, and lists what skips the journey:
//
//   goto                         a page.goto anywhere but the sign-in page (or a goto not called)
//   page script                  evaluate, $eval, dispatchEvent, setContent, waitForFunction, ...
//   request faking               route, routeFromHAR, setExtraHTTPHeaders, extraHTTPHeaders
//   injected session             addInitScript, addCookies, storageState, or a test function whose
//                                fixtures do one of those
//   no sign-in through the page  a browser test that never reaches page.goto('/auth/jwt/login')
//
// What is read: in a new file, everything; in a changed (or renamed) file, every test whose body the
// change touches, with its hooks, its test.use and every function it calls (in the file or imported
// from e2e/), and every changed line outside a test. Untracked files count as new. A finding marked
// `// journey: <reason>` on its line or the line directly above (for a test: above the test) is
// allowed and listed for the reviewer.
//
//   node e2e/scripts/journey-check.mjs                     # against the merge base with origin/dev
//   node e2e/scripts/journey-check.mjs --base origin/main  # another base
//   node e2e/scripts/journey-check.mjs flows/a/b.spec.ts   # these files, whole
//
// Exit 0: nothing found. Exit 1: findings. Exit 2: usage or git error.
// Static: a helper reached through an object (`ui.open(page)`) or a value built at run time is not
// followed; the reviewer opens those.

import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

export const FRONT_DOOR = "/auth/jwt/login";
const DIRS = ["e2e/flows", "e2e/lib"];
const CODE = /\.(ts|tsx|mts|js|mjs)$/;
const PAGE_SCRIPT = new Set([
  "evaluate",
  "evaluateAll",
  "evaluateHandle",
  "$eval",
  "$$eval",
  "dispatchEvent",
  "setContent",
  "exposeFunction",
  "exposeBinding",
  "addScriptTag",
  "addStyleTag",
  "waitForFunction",
]);
const REQUEST = new Set([
  "route",
  "routeFromHAR",
  "routeWebSocket",
  "unroute",
  "unrouteAll",
  "setExtraHTTPHeaders",
]);
const SESSION = new Set(["addInitScript", "addCookies"]);
const OPTION = {
  storageState: "injected session",
  extraHTTPHeaders: "request faking",
};
const TEST_MODIFIERS = new Set(["only", "skip", "fixme", "fail", "slow"]);
const HOOKS = new Set(["beforeEach", "beforeAll", "use"]);
const MARK = /\/\/\s*journey:\s*\S/;
const MARK_LINE = /^\s*\/\/\s*journey:\s*\S/;

// ---------------------------------------------------------------- modules

const modules = new Map();

function resolveImport(fromFile, spec) {
  if (!spec.startsWith(".")) return null;
  const base = path.resolve(path.dirname(fromFile), spec);
  const candidates = [
    base,
    ...[".ts", ".tsx", ".mts", ".js", ".mjs"].map((e) => base + e),
    path.join(base, "index.ts"),
  ];
  for (const c of candidates)
    if (existsSync(c) && statSync(c).isFile()) return c;
  return null;
}

export function loadModule(file, text) {
  if (text === undefined && modules.has(file)) return modules.get(file);
  const source = text ?? readFileSync(file, "utf8");
  const kind = file.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sf = ts.createSourceFile(
    file,
    source,
    ts.ScriptTarget.Latest,
    true,
    kind,
  );
  const mod = {
    file,
    sf,
    lines: source.split(/\r?\n/),
    imports: new Map(),
    decls: new Map(),
  };
  for (const st of sf.statements) {
    if (
      ts.isImportDeclaration(st) &&
      st.importClause &&
      ts.isStringLiteral(st.moduleSpecifier)
    ) {
      const from = st.moduleSpecifier.text;
      const target = resolveImport(file, from);
      const b = st.importClause.namedBindings;
      if (st.importClause.name)
        mod.imports.set(st.importClause.name.text, {
          from,
          target,
          name: "default",
        });
      if (b && ts.isNamedImports(b))
        for (const el of b.elements)
          mod.imports.set(el.name.text, {
            from,
            target,
            name: (el.propertyName ?? el.name).text,
          });
    }
    if (ts.isFunctionDeclaration(st) && st.name)
      mod.decls.set(st.name.text, st);
    if (ts.isVariableStatement(st))
      for (const d of st.declarationList.declarations)
        if (ts.isIdentifier(d.name) && d.initializer)
          mod.decls.set(d.name.text, d.initializer);
    if (
      ts.isExportDeclaration(st) &&
      st.exportClause &&
      ts.isNamedExports(st.exportClause) &&
      st.moduleSpecifier &&
      ts.isStringLiteral(st.moduleSpecifier)
    ) {
      const target = resolveImport(file, st.moduleSpecifier.text);
      for (const el of st.exportClause.elements)
        mod.imports.set(el.name.text, {
          from: st.moduleSpecifier.text,
          target,
          name: (el.propertyName ?? el.name).text,
        });
    }
  }
  modules.set(file, mod);
  return mod;
}

const lineOf = (mod, node) =>
  mod.sf.getLineAndCharacterOfPosition(node.getStart(mod.sf)).line + 1;
const endLineOf = (mod, node) =>
  mod.sf.getLineAndCharacterOfPosition(node.getEnd()).line + 1;
const marked = (mod, line) =>
  MARK.test(mod.lines[line - 1] ?? "") ||
  MARK_LINE.test(mod.lines[line - 2] ?? "");

// A declaration by name, followed through imports and re-exports: [module, node] or null.
function declaration(mod, name, seen = new Set()) {
  const key = mod.file + "#" + name;
  if (seen.has(key)) return null;
  seen.add(key);
  if (mod.decls.has(name)) return [mod, mod.decls.get(name)];
  const imp = mod.imports.get(name);
  if (imp?.target) return declaration(loadModule(imp.target), imp.name, seen);
  return null;
}

// ---------------------------------------------------------------- what a node does

const literal = (n) =>
  n && (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n))
    ? n.text
    : null;

function memberName(n) {
  if (ts.isPropertyAccessExpression(n)) return n.name.text;
  if (ts.isElementAccessExpression(n)) return literal(n.argumentExpression);
  return null;
}

function hit(mod, node, rule) {
  const line = lineOf(mod, node);
  const text = (mod.lines[line - 1] ?? "").trim().slice(0, 120);
  return { file: mod.file, line, rule, marked: marked(mod, line), text };
}

// Each finding in node, and whether it reaches the sign-in page. `calls` collects the identifiers
// it calls or passes on, for reach() to follow.
function inspect(mod, node, out, calls) {
  const visit = (n) => {
    const name = memberName(n);
    if (name !== null) {
      const call =
        ts.isCallExpression(n.parent) && n.parent.expression === n
          ? n.parent
          : null;
      if (name === "goto") {
        if (call && literal(call.arguments[0]) === FRONT_DOOR)
          out.signsIn = true;
        else out.hits.push(hit(mod, n, "goto"));
      } else if (PAGE_SCRIPT.has(name))
        out.hits.push(hit(mod, n, "page script"));
      else if (REQUEST.has(name)) out.hits.push(hit(mod, n, "request faking"));
      else if (SESSION.has(name))
        out.hits.push(hit(mod, n, "injected session"));
    }
    const option =
      ts.isShorthandPropertyAssignment(n) ||
      (ts.isPropertyAssignment(n) &&
        !ts.isArrowFunction(n.initializer) &&
        !ts.isFunctionExpression(n.initializer));
    if (option && n.name) {
      const key =
        ts.isIdentifier(n.name) || ts.isStringLiteral(n.name)
          ? n.name.text
          : null;
      if (key && Object.hasOwn(OPTION, key))
        out.hits.push(hit(mod, n, OPTION[key]));
    }
    if (calls && ts.isCallExpression(n) && ts.isIdentifier(n.expression))
      calls.push(n.expression.text);
    if (
      calls &&
      ts.isIdentifier(n) &&
      ts.isCallExpression(n.parent) &&
      n.parent.arguments.includes(n)
    )
      calls.push(n.text);
    ts.forEachChild(n, visit);
  };
  visit(node);
}

const isFunction = (d) =>
  ts.isFunctionDeclaration(d) ||
  ts.isArrowFunction(d) ||
  ts.isFunctionExpression(d);

// inspect(), then every function the node calls, in its module or imported from e2e/, once each.
function reach(mod, node, out, seen) {
  const calls = [];
  inspect(mod, node, out, calls);
  for (const name of calls) {
    const found = declaration(mod, name);
    if (!found || !isFunction(found[1])) continue;
    const [m, decl] = found;
    const key = m.file + "@" + decl.pos;
    if (seen.has(key)) continue;
    seen.add(key);
    reach(m, decl, out, seen);
  }
}

// ---------------------------------------------------------------- tests

function extendBase(decl) {
  const e = decl && ts.isCallExpression(decl) ? decl.expression : null;
  if (
    e &&
    ts.isPropertyAccessExpression(e) &&
    e.name.text === "extend" &&
    ts.isIdentifier(e.expression)
  )
    return e.expression.text;
  return null;
}

// Whether `name` in mod is a Playwright test function: imported as `test` or `it` (under any local
// name), or built with `<test>.extend(...)`.
function isTestFunction(mod, name, seen = new Set()) {
  const key = mod.file + "#" + name;
  if (seen.has(key)) return false;
  seen.add(key);
  const imp = mod.imports.get(name);
  if (imp) {
    if (imp.name === "test" || imp.name === "it") return true;
    return imp.target
      ? isTestFunction(loadModule(imp.target), imp.name, seen)
      : false;
  }
  const base = extendBase(mod.decls.get(name));
  return Boolean(base && isTestFunction(mod, base, seen));
}

function calleeParts(call) {
  const e = call.expression;
  if (ts.isIdentifier(e)) return [e.text, null];
  if (ts.isPropertyAccessExpression(e) && ts.isIdentifier(e.expression))
    return [e.expression.text, e.name.text];
  return [null, null];
}

export function findTests(mod) {
  const tests = [];
  const visit = (n) => {
    if (ts.isCallExpression(n)) {
      const [fn, member] = calleeParts(n);
      const fnArg = [...n.arguments]
        .reverse()
        .find((a) => ts.isArrowFunction(a) || ts.isFunctionExpression(a));
      const first = n.arguments[0];
      const titled =
        first && (literal(first) !== null || ts.isTemplateExpression(first));
      if (
        fn &&
        (member === null || TEST_MODIFIERS.has(member)) &&
        titled &&
        fnArg &&
        isTestFunction(mod, fn)
      ) {
        tests.push({
          call: n,
          fn: fnArg,
          testName: fn,
          start: lineOf(mod, n),
          end: endLineOf(mod, n),
        });
        return;
      }
    }
    ts.forEachChild(n, visit);
  };
  visit(mod.sf);
  return tests;
}

// The hooks and test.use calls that apply to a test: `<test>.beforeEach|beforeAll|use(...)` among
// the statements of the file or of an enclosing describe callback.
function hooksFor(mod, t) {
  const out = [];
  for (let p = t.call.parent; p; p = p.parent) {
    const statements =
      ts.isSourceFile(p) || ts.isBlock(p) ? p.statements : null;
    if (!statements) continue;
    for (const st of statements) {
      if (!ts.isExpressionStatement(st) || !ts.isCallExpression(st.expression))
        continue;
      const [fn, member] = calleeParts(st.expression);
      if (fn && HOOKS.has(member) && isTestFunction(mod, fn))
        out.push(st.expression);
    }
  }
  return out;
}

// What a test function's fixtures do, following `<test>.extend({...})` back to @playwright/test.
function fixtures(mod, name, out, seen = new Set()) {
  const key = mod.file + "#" + name;
  if (seen.has(key)) return;
  seen.add(key);
  const imp = mod.imports.get(name);
  if (imp) {
    if (imp.target) fixtures(loadModule(imp.target), imp.name, out, seen);
    return;
  }
  const decl = mod.decls.get(name);
  const base = extendBase(decl);
  if (!base) return;
  const inner = { hits: [], signsIn: false };
  reach(mod, decl.arguments[0] ?? decl, inner, new Set());
  if (inner.signsIn) out.signsIn = true;
  for (const h of inner.hits)
    if (h.rule === "injected session" && !h.marked && !out.injected)
      out.injected = h;
  fixtures(mod, base, out, seen);
}

function usesBrowser(fn) {
  const p = fn.parameters[0];
  if (p && ts.isObjectBindingPattern(p.name))
    if (
      p.name.elements.some((e) =>
        ["page", "context", "browser"].includes(
          (e.propertyName ?? e.name).getText(),
        ),
      )
    )
      return true;
  let found = false;
  const v = (n) => {
    if (ts.isIdentifier(n) && n.text === "page") found = true;
    else ts.forEachChild(n, v);
  };
  if (fn.body) v(fn.body);
  return found;
}

// ---------------------------------------------------------------- a file

// changed: null for a new file (everything is read), or the Set of new-side changed line numbers.
export function checkFile(file, changed, text) {
  const mod = loadModule(file, text);
  const hits = [];
  const tests = findTests(mod);
  const touched = tests.filter(
    (t) =>
      changed === null || [...changed].some((n) => n >= t.start && n <= t.end),
  );
  for (const t of touched) {
    const out = { hits: [], signsIn: false };
    const seen = new Set();
    reach(mod, t.fn, out, seen);
    for (const h of hooksFor(mod, t)) reach(mod, h, out, seen);
    const fx = { signsIn: false, injected: null };
    fixtures(mod, t.testName, fx);
    hits.push(...out.hits);
    const testMarked = marked(mod, t.start);
    if (fx.injected) {
      const where = `${path.basename(fx.injected.file)}:${fx.injected.line}`;
      const h = hit(mod, t.call, "injected session");
      hits.push({
        ...h,
        marked: testMarked,
        text: `${h.text.slice(0, 80)} (its fixtures inject a session, ${where})`,
      });
    } else if (usesBrowser(t.fn) && !out.signsIn && !fx.signsIn) {
      hits.push({
        ...hit(mod, t.call, "no sign-in through the page"),
        marked: testMarked,
      });
    }
  }
  // Outside the touched tests: all of a new file, the changed lines of a changed one.
  const inTouched = (line) =>
    touched.some((t) => line >= t.start && line <= t.end);
  const rest = { hits: [], signsIn: false };
  inspect(mod, mod.sf, rest, null);
  for (const h of rest.hits)
    if (!inTouched(h.line) && (changed === null || changed.has(h.line)))
      hits.push(h);
  return hits;
}

// ---------------------------------------------------------------- git

function git(args, cwd) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    maxBuffer: 64 << 20,
  }).replace(/\n$/, "");
}

// The new-side line numbers a zero-context diff adds or changes; a pure deletion marks the line
// before it, so a test that only lost lines still counts as touched.
export function changedLines(diff) {
  const out = new Set();
  for (const m of diff.matchAll(/^@@ -\S+ \+(\d+)(?:,(\d+))? @@/gm)) {
    const start = Number(m[1]);
    const count = m[2] === undefined ? 1 : Number(m[2]);
    if (count === 0) out.add(Math.max(start, 1));
    for (let n = start; n < start + count; n++) out.add(n);
  }
  return out;
}

// Each code file under e2e/flows and e2e/lib the branch adds, changes, renames or copies (committed,
// staged or not), and each untracked one: { file, changed }, changed null for a new file.
export function changedFiles(base, cwd) {
  const top = git(["rev-parse", "--show-toplevel"], cwd);
  const mergeBase = git(["merge-base", base, "HEAD"], top);
  const diff = git(
    [
      "-c",
      "color.ui=never",
      "-c",
      "core.quotePath=false",
      "diff",
      "--no-color",
      "--no-ext-diff",
      "--no-relative",
      "--src-prefix=a/",
      "--dst-prefix=b/",
      "-U0",
      "-M",
      "-C",
      "--diff-filter=AMRC",
      mergeBase,
      "--",
      ...DIRS,
    ],
    top,
  );
  const out = new Map();
  for (const part of diff.split(/^diff --git /m).slice(1)) {
    const to =
      part.match(/^\+\+\+ b\/(.+)$/m)?.[1] ??
      part.match(/^(?:rename|copy) to (.+)$/m)?.[1];
    if (!to || !CODE.test(to)) continue;
    const isNew = /^new file mode/m.test(part);
    out.set(to, {
      file: path.join(top, to),
      changed: isNew ? null : changedLines(part),
    });
  }
  const untracked = git(
    ["ls-files", "--others", "--exclude-standard", "--", ...DIRS],
    top,
  );
  for (const f of untracked.split("\n"))
    if (f && CODE.test(f))
      out.set(f, { file: path.join(top, f), changed: null });
  return [...out.values()];
}

// ---------------------------------------------------------------- command

function main(argv) {
  let base = "origin/dev";
  const files = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--base") base = argv[++i];
    else if (argv[i].startsWith("-")) {
      console.error(`unknown option ${argv[i]}`);
      return 2;
    } else files.push({ file: path.resolve(argv[i]), changed: null });
  }
  let targets;
  try {
    targets = files.length ? files : changedFiles(base, process.cwd());
  } catch (err) {
    console.error(`journey-check: ${err.message.split("\n")[0]}`);
    return 2;
  }
  const seen = new Set();
  const all = [];
  for (const t of targets)
    for (const h of checkFile(t.file, t.changed)) {
      const key = `${h.file}:${h.line}:${h.rule}`;
      if (seen.has(key)) continue;
      seen.add(key);
      all.push(h);
    }
  const rel = (f) => path.relative(process.cwd(), f);
  for (const a of all.filter((h) => h.marked))
    console.log(`allowed  ${rel(a.file)}:${a.line}  ${a.rule}  ${a.text}`);
  const found = all.filter((h) => !h.marked);
  for (const f of found)
    console.log(`FOUND    ${rel(f.file)}:${f.line}  ${f.rule}  ${f.text}`);
  console.log(
    `journey-check: ${targets.length} file(s), ${found.length} finding(s), ${all.length - found.length} marked exception(s)`,
  );
  return found.length ? 1 : 0;
}

if (
  process.argv[1] &&
  fileURLToPath(import.meta.url) === path.resolve(process.argv[1])
) {
  process.exitCode = main(process.argv.slice(2));
}
