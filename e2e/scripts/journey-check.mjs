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
//   injected session             addInitScript, addCookies, storageState, httpCredentials, a
//                                storageState (or other context-option) fixture or test.use value,
//                                or a browser test whose fixtures do one of those
//   no sign-in through the page  a browser test that never reaches page.goto('/auth/jwt/login')
//
// What is read:
// - In a new file, everything.
// - In a changed (or renamed) file, every touched test: one whose body the change touches, or a hook,
//   test.use, fixture or in-file function it reaches, or a deleted or replaced hook that ran for it.
//   A changed constant holding a path, or a changed import binding (a name newly imported, or a
//   module switched), changes every line in the file that uses it. Each touched test is read whole,
//   with its hooks, the fixtures it runs and every function it reaches.
// - Outside touched tests: each changed call, judged whole, and the functions it calls; a sign-in
//   goto deleted (or commented out) inside a function that remains is a finding where it was. A
//   whole test deleted takes its sign-in with it and is not a finding.
// - Untracked files count as new.
// A change to an e2e/lib helper does not touch the specs that import it; it is judged at its own
// lines, with what its changed calls reach.
//
// Fixtures are read one by one through extend (chained or not), mergeTests and default exports. A
// test runs the fixtures it and its hooks take, the browser's own (page, context, browser, and the
// options the context reads: storageState, contextOptions, extraHTTPHeaders, httpCredentials) when
// it is a browser test, every fixture that may be automatic (options the check cannot read count as
// maybe automatic), and what each of those takes. A browser test is one that takes page, context,
// browser or a fixture built on one of them. What a fixture does in the page is charged to a browser
// test, or to a test that takes that fixture itself.
// A spec under e2e/flows in which no test is found is an error (exit 2), not a pass.
//
// Functions are followed by name (in the file, declared in a block, or imported from e2e/ by name,
// as a default export, through `import * as` or an `export *` barrel), through values passed or
// referenced by name, and through methods: `x.open(...)` follows every method named `open` in a
// class or object literal of the file and the e2e/ files it imports. A method is matched by name,
// not by type, so what a method does can add a finding but never counts as the sign-in.
//
// A finding marked `// journey: <reason>` on its line or the line directly above (for a test:
// above the test) is allowed and listed for the reviewer.
//
//   node e2e/scripts/journey-check.mjs                     # against the merge base with origin/dev
//   node e2e/scripts/journey-check.mjs --base origin/main  # another base
//   node e2e/scripts/journey-check.mjs flows/a/b.spec.ts   # these files, whole
//
// Exit 0: nothing found. Exit 1: findings. Exit 2: usage, git, read or parse error, or a spec with
// no test the check recognises.
// Static: a value built at run time (a computed member, a function from a map) is not followed; the
// reviewer opens those.

import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

let ts = null;
try {
  ts = (await import("typescript")).default;
} catch {
  // main() reports it and exits 2.
}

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
  httpCredentials: "injected session",
  extraHTTPHeaders: "request faking",
};
// Fixtures the browser context reads when it is made: a test that runs `context` runs them, and
// one named like a session option injects (Playwright's per-worker storageState recipe).
const CONTEXT_OPTIONS = [
  "storageState",
  "contextOptions",
  "extraHTTPHeaders",
  "httpCredentials",
];
const TEST_MODIFIERS = new Set(["only", "skip", "fixme", "fail", "slow"]);
const HOOKS = new Set(["beforeEach", "beforeAll", "use"]);
const MARK = /^\/\/\s*journey:\s*\S/;
const HOOK_TEXT = /\b(beforeEach|beforeAll|use)\s*\(/;
const BROWSER = ["page", "context", "browser"];
const SPEC =
  /\/e2e\/flows\/.*\.spec\.[cm]?[jt]sx?$|^flows\/.*\.spec\.[cm]?[jt]sx?$/;
const SIGN_IN_GOTO = /\.goto\s*\(\s*(['"`])\/auth\/jwt\/login\1/;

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

// The lines that carry a `// journey: <reason>` comment (a real comment, not text in a string), and
// those where it is the only thing on the line.
function journeyMarks(sf, text) {
  const lines = new Set();
  const own = new Set();
  const seen = new Set();
  const take = (ranges) => {
    for (const r of ranges ?? []) {
      if (seen.has(r.pos)) continue;
      seen.add(r.pos);
      if (r.kind !== ts.SyntaxKind.SingleLineCommentTrivia) continue;
      if (!MARK.test(text.slice(r.pos, r.end))) continue;
      const line = sf.getLineAndCharacterOfPosition(r.pos).line;
      lines.add(line + 1);
      if (
        text.slice(sf.getPositionOfLineAndCharacter(line, 0), r.pos).trim() ===
        ""
      )
        own.add(line + 1);
    }
  };
  const visit = (n) => {
    take(ts.getLeadingCommentRanges(text, n.getFullStart()));
    take(ts.getTrailingCommentRanges(text, n.getEnd()));
    for (const c of n.getChildren(sf)) visit(c);
  };
  visit(sf);
  return { lines, own };
}

// Methods a class or a top-level object literal declares, by name: function-valued members only.
function addMethods(map, members) {
  for (const m of members) {
    const name =
      m.name && (ts.isIdentifier(m.name) || ts.isStringLiteral(m.name))
        ? m.name.text
        : null;
    if (!name) continue;
    let fn = null;
    if ((ts.isMethodDeclaration(m) || ts.isGetAccessor(m)) && m.body) fn = m;
    else if (
      (ts.isPropertyDeclaration(m) || ts.isPropertyAssignment(m)) &&
      m.initializer &&
      (ts.isArrowFunction(m.initializer) ||
        ts.isFunctionExpression(m.initializer))
    )
      fn = m.initializer;
    if (!fn) continue;
    if (!map.has(name)) map.set(name, []);
    map.get(name).push(fn);
  }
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
  const bad = sf.parseDiagnostics?.[0];
  if (bad) {
    const at = sf.getLineAndCharacterOfPosition(bad.start ?? 0).line + 1;
    throw new Error(
      `${file}:${at}: cannot parse: ${ts.flattenDiagnosticMessageText(bad.messageText, " ")}`,
    );
  }
  const mod = {
    file,
    sf,
    lines: source.split(/\r?\n/),
    imports: new Map(),
    namespaces: new Map(),
    stars: [],
    decls: new Map(),
    methods: new Map(),
    locals: null,
    closure: null,
    marks: journeyMarks(sf, source),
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
      // `import * as s from './x'`: s.helper(...) is x's helper.
      if (b && ts.isNamespaceImport(b) && target)
        mod.namespaces.set(b.name.text, target);
    }
    const isDefault = (st.modifiers ?? []).some(
      (m) => m.kind === ts.SyntaxKind.DefaultKeyword,
    );
    if (ts.isFunctionDeclaration(st)) {
      if (st.name) mod.decls.set(st.name.text, st);
      if (isDefault) mod.decls.set("default", st);
    }
    if (ts.isClassDeclaration(st)) {
      if (st.name) mod.decls.set(st.name.text, st);
      if (isDefault) mod.decls.set("default", st);
      addMethods(mod.methods, st.members);
    }
    // `export default <expression>`, such as a test built with extend.
    if (ts.isExportAssignment(st) && !st.isExportEquals)
      mod.decls.set("default", st.expression);
    // `export * from './x'`: a barrel.
    if (
      ts.isExportDeclaration(st) &&
      !st.exportClause &&
      st.moduleSpecifier &&
      ts.isStringLiteral(st.moduleSpecifier)
    ) {
      const target = resolveImport(file, st.moduleSpecifier.text);
      if (target) mod.stars.push(target);
    }
    if (ts.isVariableStatement(st))
      for (const d of st.declarationList.declarations)
        if (ts.isIdentifier(d.name) && d.initializer) {
          mod.decls.set(d.name.text, d.initializer);
          if (ts.isObjectLiteralExpression(d.initializer))
            addMethods(mod.methods, d.initializer.properties);
        }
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
  mod.marks.lines.has(line) || mod.marks.own.has(line - 1);

// A declaration by name, followed through imports, re-exports and `export *` barrels: [module,
// node] or null.
function declaration(mod, name, seen = new Set()) {
  const key = mod.file + "#" + name;
  if (seen.has(key)) return null;
  seen.add(key);
  if (mod.decls.has(name)) return [mod, mod.decls.get(name)];
  const imp = mod.imports.get(name);
  if (imp?.target) return declaration(loadModule(imp.target), imp.name, seen);
  if (name !== "default")
    for (const star of mod.stars) {
      const found = declaration(loadModule(star), name, seen);
      if (found) return found;
    }
  return null;
}

// A declaration at the top of the file or imported; failing that, one declared inside a block
// (a helper in a describe, a function a test builds): [module, node] or null.
function declarationOrLocal(mod, name) {
  const found = declaration(mod, name);
  if (found) return found;
  const l = local(mod, name);
  return l ? [mod, l] : null;
}

// The declaration a reference names, looked up from where it is: the enclosing blocks first (a helper
// in this describe, not a same-named one in another), then the file and its imports.
function resolveAt(mod, id) {
  const name = id.text;
  for (let p = id.parent; p; p = p.parent) {
    if (ts.isSourceFile(p)) break;
    if (!ts.isBlock(p) && !ts.isModuleBlock(p)) continue;
    for (const st of p.statements) {
      if (ts.isFunctionDeclaration(st) && st.name?.text === name)
        return [mod, st];
      if (ts.isVariableStatement(st))
        for (const d of st.declarationList.declarations)
          if (ts.isIdentifier(d.name) && d.name.text === name && d.initializer)
            return [mod, d.initializer];
    }
  }
  return declaration(mod, name);
}

// Every variable or function declared anywhere in the file, by name (the first one wins): a
// variable's initializer, or the function.
function local(mod, name) {
  if (!mod.locals) {
    mod.locals = new Map();
    const visit = (n) => {
      if (
        ts.isVariableDeclaration(n) &&
        ts.isIdentifier(n.name) &&
        n.initializer &&
        !mod.locals.has(n.name.text)
      )
        mod.locals.set(n.name.text, n.initializer);
      if (ts.isFunctionDeclaration(n) && n.name && !mod.locals.has(n.name.text))
        mod.locals.set(n.name.text, n);
      ts.forEachChild(n, visit);
    };
    visit(mod.sf);
  }
  return mod.locals.get(name) ?? null;
}

// The methods named `name` in this module and every e2e/ module it imports, directly or not.
function methodsNamed(mod, name) {
  if (!mod.closure) {
    mod.closure = [];
    const seen = new Set();
    const walk = (m) => {
      if (seen.has(m.file)) return;
      seen.add(m.file);
      mod.closure.push(m);
      for (const imp of m.imports.values())
        if (imp.target) walk(loadModule(imp.target));
      for (const target of [...m.namespaces.values(), ...m.stars])
        walk(loadModule(target));
    };
    walk(mod);
  }
  const out = [];
  for (const m of mod.closure)
    for (const fn of m.methods.get(name) ?? []) out.push([m, fn]);
  return out;
}

// ---------------------------------------------------------------- what a node does

const unwrap = (n) => {
  while (
    n &&
    (ts.isAsExpression(n) ||
      ts.isParenthesizedExpression(n) ||
      ts.isSatisfiesExpression?.(n))
  )
    n = n.expression;
  return n;
};

const literal = (n) =>
  n && (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n))
    ? n.text
    : null;

// A string literal, or a constant (in the file or imported) that holds one.
function stringValue(mod, n) {
  n = unwrap(n);
  if (!n) return null;
  if (literal(n) !== null) return literal(n);
  if (ts.isIdentifier(n)) {
    const d = declaration(mod, n.text) ?? [mod, local(mod, n.text)];
    const v = unwrap(d[1]);
    return v ? literal(v) : null;
  }
  return null;
}

function memberName(n) {
  if (ts.isPropertyAccessExpression(n)) return n.name.text;
  if (ts.isElementAccessExpression(n)) return literal(n.argumentExpression);
  return null;
}

// Whether `recv.name` is a member of our own object: a local object literal that declares it, or an
// instance (`new C()`) of an e2e/ class that declares it. Those are followed as methods, not judged
// as the page's.
function ownMember(mod, recv, name) {
  recv = unwrap(recv);
  if (!recv || !ts.isIdentifier(recv)) return false;
  let init = unwrap(local(mod, recv.text) ?? declaration(mod, recv.text)?.[1]);
  if (init && ts.isAwaitExpression(init)) init = unwrap(init.expression);
  if (!init) return false;
  if (ts.isObjectLiteralExpression(init))
    return init.properties.some(
      (p) =>
        p.name &&
        (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)) &&
        p.name.text === name,
    );
  if (ts.isNewExpression(init) && ts.isIdentifier(init.expression)) {
    const c = declaration(mod, init.expression.text);
    return Boolean(
      c &&
        ts.isClassDeclaration(c[1]) &&
        c[1].members.some(
          (m) => m.name && ts.isIdentifier(m.name) && m.name.text === name,
        ),
    );
  }
  return false;
}

// Whether a function creates an API request context: its body calls `request.newContext(...)`.
function makesApiContext(fn) {
  let found = false;
  const v = (n) => {
    if (
      ts.isCallExpression(n) &&
      ts.isPropertyAccessExpression(n.expression) &&
      n.expression.name.text === "newContext" &&
      isRequestReceiver(n.expression.expression)
    )
      found = true;
    else ts.forEachChild(n, v);
  };
  if (fn.body) v(fn.body);
  return found;
}

// `request` (Playwright's API request factory or the request fixture), or `<x>.request`.
function isRequestReceiver(r) {
  r = unwrap(r);
  return Boolean(
    r &&
      ((ts.isIdentifier(r) && r.text === "request") ||
        (ts.isPropertyAccessExpression(r) && r.name.text === "request")),
  );
}

// Whether an options object is handed to an API request context: `request.newContext(...)`, or a
// function (in the file or imported) whose body hands its options there, as newBackendRequest
// does. Headers and storage state there are not the browser's.
function apiOptions(mod, objectLiteral) {
  const call = objectLiteral.parent;
  if (
    !call ||
    !ts.isCallExpression(call) ||
    !call.arguments.includes(objectLiteral)
  )
    return false;
  const e = call.expression;
  if (ts.isIdentifier(e)) {
    const found = declarationOrLocal(mod, e.text);
    return Boolean(found && isFunction(found[1]) && makesApiContext(found[1]));
  }
  if (ts.isPropertyAccessExpression(e) && e.name.text === "newContext")
    return isRequestReceiver(e.expression);
  return false;
}

// A finding at `node`; `span` is the whole call it belongs to, for judging a changed line.
function hit(mod, node, rule, span = node) {
  const line = lineOf(mod, node);
  const text = (mod.lines[line - 1] ?? "").trim().slice(0, 120);
  return {
    file: mod.file,
    line,
    end: endLineOf(mod, span),
    rule,
    marked: marked(mod, line),
    text,
  };
}

// Whether an object literal is the argument of `<x>.use(...)`.
function handedToUse(obj) {
  const call = obj?.parent;
  return Boolean(
    call &&
      ts.isCallExpression(call) &&
      call.arguments.includes(obj) &&
      ts.isPropertyAccessExpression(call.expression) &&
      call.expression.name.text === "use",
  );
}

// Whether an identifier is a reference to a value (not a name being declared or a member name).
function isReference(n) {
  const p = n.parent;
  if (!p) return false;
  if (ts.isShorthandPropertyAssignment(p)) return true;
  if (p.name === n || p.propertyName === n) return false;
  if (ts.isPropertyAccessExpression(p) && p.name === n) return false;
  if (ts.isImportClause(p) || ts.isNamespaceImport(p)) return false;
  if (ts.isTypeReferenceNode(p) || ts.isQualifiedName(p)) return false;
  return true;
}

// Each finding in node, and whether it reaches the sign-in page. `refs` collects the identifiers it
// references and `methods` the member names it calls, for reach() to follow.
function inspect(mod, node, out, refs, methods) {
  const visit = (n) => {
    // `ns.helper` through `import * as ns`: the helper itself, followed like a name.
    if (
      ts.isPropertyAccessExpression(n) &&
      ts.isIdentifier(n.expression) &&
      mod.namespaces.has(n.expression.text)
    ) {
      if (refs)
        refs.push({
          target: mod.namespaces.get(n.expression.text),
          name: n.name.text,
        });
      return;
    }
    const name = memberName(n);
    if (name !== null) {
      const call =
        ts.isCallExpression(n.parent) && n.parent.expression === n
          ? n.parent
          : null;
      // Called, bound (`.bind`) or handed on: used as a function, not read as data.
      const used =
        call ||
        (ts.isPropertyAccessExpression(n.parent) &&
          n.parent.expression === n) ||
        (ts.isCallExpression(n.parent) && n.parent.arguments.includes(n));
      const own = ownMember(mod, n.expression, name);
      if (name === "goto") {
        if (call && stringValue(mod, call.arguments[0]) === FRONT_DOOR)
          out.signsIn = true;
        else out.hits.push(hit(mod, n, "goto", call ?? n));
      } else if (used && !own && PAGE_SCRIPT.has(name))
        out.hits.push(hit(mod, n, "page script", call ?? n));
      else if (used && !own && REQUEST.has(name))
        out.hits.push(hit(mod, n, "request faking", call ?? n));
      else if (used && !own && SESSION.has(name))
        out.hits.push(hit(mod, n, "injected session", call ?? n));
      if (call && methods) methods.push(name);
    }
    // An option value; a function counts too when it is handed to `<test>.use(...)`, where
    // Playwright runs it as the fixture.
    const option =
      ts.isShorthandPropertyAssignment(n) ||
      (ts.isPropertyAssignment(n) &&
        ((!ts.isArrowFunction(n.initializer) &&
          !ts.isFunctionExpression(n.initializer)) ||
          handedToUse(n.parent)));
    if (option && n.name) {
      const key =
        ts.isIdentifier(n.name) || ts.isStringLiteral(n.name)
          ? n.name.text
          : null;
      if (key && Object.hasOwn(OPTION, key) && !apiOptions(mod, n.parent))
        out.hits.push(hit(mod, n, OPTION[key]));
    }
    // `o.storageState = ...`: an option set by assignment.
    if (
      ts.isBinaryExpression(n) &&
      n.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
      !ts.isArrowFunction(n.right) &&
      !ts.isFunctionExpression(n.right)
    ) {
      const key = memberName(n.left);
      if (key && Object.hasOwn(OPTION, key))
        out.hits.push(hit(mod, n, OPTION[key]));
    }
    // `const { addCookies } = context`: a forbidden call taken off its object.
    if (
      ts.isBindingElement(n) &&
      n.parent?.parent &&
      ts.isVariableDeclaration(n.parent.parent)
    ) {
      const key = n.propertyName ?? n.name;
      const k = ts.isIdentifier(key) ? key.text : null;
      const rule = SESSION.has(k)
        ? "injected session"
        : PAGE_SCRIPT.has(k)
          ? "page script"
          : REQUEST.has(k)
            ? "request faking"
            : null;
      if (rule) out.hits.push(hit(mod, n, rule, n.parent.parent));
    }
    if (refs && ts.isIdentifier(n) && isReference(n)) refs.push(n);
    ts.forEachChild(n, visit);
  };
  visit(node);
}

const isFunction = (d) =>
  ts.isFunctionDeclaration(d) ||
  ts.isArrowFunction(d) ||
  ts.isFunctionExpression(d) ||
  ts.isMethodDeclaration(d) ||
  ts.isGetAccessor(d);

// inspect(), then every function the node references (in its module or imported from e2e/) and
// every method it calls, once each. Spans of what is reached are kept in out.reached, to tell which
// tests a change touches. `credit` is false below a method: a method matched by name may add
// findings but never counts as signing in.
function reach(mod, node, out, seen, credit = true) {
  const into = credit ? out : { ...out, signsIn: false };
  const refs = [];
  const methods = [];
  inspect(mod, node, into, refs, methods);
  const go = (m, decl, viaMethod) => {
    const key = m.file + "@" + decl.pos;
    if (seen.has(key)) return;
    seen.add(key);
    out.reached.push({
      file: m.file,
      start: lineOf(m, decl),
      end: endLineOf(m, decl),
    });
    reach(m, decl, out, seen, credit && !viaMethod);
  };
  for (const ref of refs) {
    const found = ref.target
      ? declaration(loadModule(ref.target), ref.name)
      : resolveAt(mod, ref);
    // A function, or an object literal (fixtures handed to extend by name or spread); never a
    // call such as `base.extend(...)`, so `test` itself is not followed.
    if (
      found &&
      (isFunction(found[1]) || ts.isObjectLiteralExpression(found[1]))
    )
      go(found[0], found[1], false);
  }
  for (const name of methods)
    for (const [m, fn] of methodsNamed(mod, name)) go(m, fn, true);
}

const newOut = () => ({ hits: [], signsIn: false, reached: [] });

// ---------------------------------------------------------------- tests

// How a test function is built: `<base>.extend({...})` (chained or not) or `mergeTests(a, b)`.
// { objects: the fixture objects, nearest first; bases: the test functions it builds on } or null.
function testBuild(decl) {
  decl = unwrap(decl);
  if (!decl || !ts.isCallExpression(decl)) return null;
  const e = decl.expression;
  if (ts.isIdentifier(e) && e.text === "mergeTests")
    return {
      objects: [],
      bases: decl.arguments.filter(ts.isIdentifier).map((a) => a.text),
      merge: true,
    };
  if (ts.isPropertyAccessExpression(e) && e.name.text === "extend") {
    const objects = decl.arguments[0] ? [decl.arguments[0]] : [];
    const inner = unwrap(e.expression);
    if (ts.isIdentifier(inner)) return { objects, bases: [inner.text] };
    const deeper = testBuild(inner);
    if (deeper)
      return {
        objects: [...objects, ...deeper.objects],
        bases: deeper.bases,
        merge: deeper.merge,
      };
  }
  return null;
}

// Whether `name` in mod is a Playwright test function: imported as `test` or `it` (under any local
// name, or as a module's default export), or built with extend or mergeTests from one.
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
  const build = testBuild(mod.decls.get(name));
  return Boolean(build?.bases.some((b) => isTestFunction(mod, b, seen)));
}

function calleeParts(call) {
  const e = call.expression;
  if (ts.isIdentifier(e)) return [e.text, null];
  if (ts.isPropertyAccessExpression(e) && ts.isIdentifier(e.expression))
    return [e.expression.text, e.name.text];
  return [null, null];
}

const lastFunction = (call) =>
  [...call.arguments]
    .reverse()
    .find((a) => ts.isArrowFunction(a) || ts.isFunctionExpression(a));

export function findTests(mod) {
  const tests = [];
  const visit = (n) => {
    if (ts.isCallExpression(n)) {
      const [fn, member] = calleeParts(n);
      const fnArg = lastFunction(n);
      // A title first (a string, a template or a constant), the test function after it.
      const first = n.arguments[0];
      if (
        fn &&
        (member === null || TEST_MODIFIERS.has(member)) &&
        first &&
        fnArg &&
        first !== fnArg &&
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

// What a test function's fixtures do, following extend and mergeTests back to @playwright/test.
// fx.fixtures maps each fixture name to its definitions, nearest first: { fn, hits, signsIn, deps,
// auto }. fx.anyway holds what an extend argument that is not an object of fixtures does (it is
// charged to every test). fx.reached keeps the spans read, to tell which tests a change touches.
function fixtures(mod, name, fx, seen = new Set(), merged = false) {
  const key = mod.file + "#" + name;
  if (seen.has(key)) return;
  seen.add(key);
  const imp = mod.imports.get(name);
  if (imp) {
    if (imp.target)
      fixtures(loadModule(imp.target), imp.name, fx, seen, merged);
    return;
  }
  if (!mod.decls.has(name)) {
    // Through an `export *` barrel.
    for (const star of mod.stars)
      fixtures(loadModule(star), name, fx, seen, merged);
    return;
  }
  const decl = mod.decls.get(name);
  const build = testBuild(decl);
  if (!build) return;
  fx.reached.push({
    file: mod.file,
    start: lineOf(mod, decl),
    end: endLineOf(mod, decl),
  });
  for (const o of build.objects) {
    const defs = new Map();
    const rest = [];
    fixtureDefs(mod, o, defs, new Set(), rest);
    // What is not a fixture function (an option value, a call, an object built elsewhere) is
    // charged to every test.
    for (const [m, node] of rest) reach(m, node, fx.anyway, new Set());
    if (!defs.size && !rest.length) reach(mod, o, fx.anyway, new Set());
    for (const [fixture, d] of defs) {
      const out = newOut();
      out.reached.push({
        file: d.mod.file,
        start: lineOf(d.mod, d.fn),
        end: endLineOf(d.mod, d.fn),
      });
      reach(d.mod, d.fn, out, new Set());
      // A fixture named like a session option (storageState, httpCredentials, extraHTTPHeaders)
      // hands its value to the browser context.
      if (Object.hasOwn(OPTION, fixture))
        out.hits.push(hit(d.mod, d.fn, OPTION[fixture]));
      fx.reached.push(...out.reached);
      if (!fx.fixtures.has(fixture)) fx.fixtures.set(fixture, []);
      fx.fixtures.get(fixture).push({
        fn: d.fn,
        hits: out.hits,
        signsIn: out.signsIn,
        deps: paramNames(d.fn),
        auto: d.auto,
        merged,
      });
    }
  }
  for (const b of build.bases)
    fixtures(mod, b, fx, seen, merged || Boolean(build.merge));
}

const newFixtures = () => ({
  fixtures: new Map(),
  anyway: newOut(),
  reached: [],
});

// The names a function's first parameter destructures (a fixture's or a test's fixtures).
function paramNames(fn) {
  const p = fn?.parameters?.[0];
  return p && ts.isObjectBindingPattern(p.name)
    ? p.name.elements.map((e) => (e.propertyName ?? e.name).getText())
    : [];
}

// The fixture definitions a test runs: the names it and its hooks take, the browser's own chain
// (page -> context -> browser) for a browser test, every auto fixture, and what each of those takes.
// A definition that takes its own name (`context: async ({ context }, use)`) also runs the farther
// one.
function usedFixtures(fx, names) {
  const used = [];
  const queue = [...names];
  for (const [name, list] of fx.fixtures)
    if (list.some((d) => d.auto)) queue.push(name);
  const done = new Set();
  while (queue.length) {
    const name = queue.shift();
    if (done.has(name)) continue;
    done.add(name);
    if (name === "page") queue.push("context");
    if (name === "context") queue.push("browser", ...CONTEXT_OPTIONS);
    for (const d of fx.fixtures.get(name) ?? []) {
      used.push(d);
      queue.push(...d.deps.filter((n) => n !== name));
      // A definition shadows the farther ones, unless it takes its own name, or the two come from
      // different mergeTests branches: one branch never hides another's.
      if (!d.deps.includes(name) && !d.merged) break;
    }
  }
  return used;
}

// The fixtures an extend object defines, by name: { fn, mod, auto }, where fn is an inline function,
// one referenced by name, or the first item of `[fn, options]`; through spreads and objects named.
// What is not a fixture function goes in `rest`, [module, node], to be read as it is.
function fixtureDefs(mod, obj, defs, seen = new Set(), rest = []) {
  obj = unwrap(obj);
  if (!obj || seen.has(obj)) return;
  seen.add(obj);
  if (ts.isIdentifier(obj)) {
    const found = declarationOrLocal(mod, obj.text);
    if (found) fixtureDefs(found[0], found[1], defs, seen, rest);
    else rest.push([mod, obj]);
    return;
  }
  if (!ts.isObjectLiteralExpression(obj)) {
    rest.push([mod, obj]);
    return;
  }
  const asFunction = (v) => {
    v = unwrap(v);
    let auto = false;
    if (v && ts.isArrayLiteralExpression(v)) {
      let opts = unwrap(v.elements[1]);
      if (opts && ts.isIdentifier(opts))
        opts = unwrap(declarationOrLocal(mod, opts.text)?.[1]) ?? opts;
      // Automatic unless plainly not: options it cannot read (built elsewhere, spread) may make
      // the fixture automatic, and `auto: Boolean(dir)` is automatic when dir is set.
      const readable =
        opts &&
        ts.isObjectLiteralExpression(opts) &&
        !opts.properties.some((p) => ts.isSpreadAssignment(p));
      auto = Boolean(
        opts &&
          (!readable ||
            opts.properties.some(
              (p) =>
                p.name?.getText() === "auto" &&
                ts.isPropertyAssignment(p) &&
                p.initializer.kind !== ts.SyntaxKind.FalseKeyword,
            )),
      );
      v = unwrap(v.elements[0]);
    }
    let m = mod;
    if (v && ts.isIdentifier(v))
      [m, v] = declarationOrLocal(mod, v.text) ?? [mod, null];
    return v && isFunction(v) ? { fn: v, mod: m, auto } : null;
  };
  for (const p of obj.properties) {
    if (ts.isSpreadAssignment(p)) {
      fixtureDefs(mod, p.expression, defs, seen, rest);
      continue;
    }
    const name =
      p.name && (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name))
        ? p.name.text
        : null;
    if (!name || defs.has(name)) continue;
    const d = ts.isMethodDeclaration(p)
      ? { fn: p, mod, auto: false }
      : ts.isShorthandPropertyAssignment(p)
        ? asFunction(p.name)
        : ts.isPropertyAssignment(p)
          ? asFunction(p.initializer)
          : null;
    if (d) defs.set(name, d);
    else rest.push([mod, p]);
  }
}

// The fixture names that give a test the browser: page, context and browser, and every fixture
// that builds on one of them (adminPage from adminContext from browser).
function browserFixtures(fx) {
  const names = new Set(BROWSER);
  for (let grew = true; grew; ) {
    grew = false;
    for (const [name, list] of fx.fixtures)
      if (!names.has(name) && list.some((d) => takes(d.fn, names))) {
        names.add(name);
        grew = true;
      }
  }
  return names;
}

// Whether a function's first parameter destructures one of `names`.
function takes(fn, names) {
  return paramNames(fn).some((n) => names.has(n));
}

function usesBrowser(fn, names = new Set(BROWSER)) {
  if (!fn) return false;
  if (takes(fn, names)) return true;
  let found = false;
  const v = (n) => {
    if (ts.isIdentifier(n) && n.text === "page") found = true;
    else ts.forEachChild(n, v);
  };
  if (fn.body) v(fn.body);
  return found;
}

// ---------------------------------------------------------------- a file

const within = (changed, start, end) => {
  for (const n of changed) if (n >= start && n <= end) return true;
  return false;
};

// The innermost block holding a position between two lines (a deleted hook's place), or the file.
function blockAt(mod, at) {
  let best = mod.sf;
  const visit = (n) => {
    if (ts.isBlock(n) && lineOf(mod, n) < at && endLineOf(mod, n) > at)
      best = n;
    ts.forEachChild(n, visit);
  };
  visit(mod.sf);
  return best;
}

const isAncestor = (a, n) => {
  for (let p = n.parent; p; p = p.parent) if (p === a) return true;
  return false;
};

// changed: null for a new file (everything is read), or the Set of new-side changed line numbers; a
// deletion is the half line after the line it follows (3.5: between lines 3 and 4), and
// changed.hookDeletions lists the hunks whose removed lines held a hook.
export function checkFile(file, changed, text) {
  const mod = loadModule(file, text);
  const hits = [];
  const found = findTests(mod);
  // A spec it finds no test in would pass having read nothing: that is an error, not a pass.
  if (!found.length && SPEC.test(file.split(path.sep).join("/")))
    throw new Error(
      `${file}: no test the check recognises; it cannot read this spec (a test function it does not know?)`,
    );
  changed = withConstantUses(mod, changed);
  const tests = found.map((t) => {
    const out = newOut();
    const seen = new Set();
    out.reached.push({ file, start: t.start, end: t.end });
    reach(mod, t.fn, out, seen);
    const hooks = hooksFor(mod, t);
    for (const h of hooks) {
      out.reached.push({ file, start: lineOf(mod, h), end: endLineOf(mod, h) });
      reach(mod, h, out, seen);
    }
    const all = newFixtures();
    fixtures(mod, t.testName, all);
    out.reached.push(...all.reached);
    // A browser test: it, or a hook it runs with, takes the page, the context, the browser or a
    // fixture built on one of them.
    const names = browserFixtures(all);
    const fns = [t.fn, ...hooks.map(lastFunction)].filter(Boolean);
    const browser = fns.some((f) => usesBrowser(f, names));
    // The fixtures it runs; what they do in the page is charged to a browser test, and to any test
    // for a fixture it takes itself.
    const takenNames = fns.flatMap(paramNames);
    const run = usedFixtures(all, [...takenNames, ...(browser ? BROWSER : [])]);
    const taken = new Set(takenNames);
    const fx = { signsIn: all.anyway.signsIn, injected: null, hits: [] };
    for (const h of all.anyway.hits)
      if (h.rule !== "injected session") fx.hits.push(h);
      else if (!h.marked && !fx.injected) fx.injected = h;
    for (const [name, list] of all.fixtures)
      for (const d of list) {
        if (!run.includes(d)) continue;
        if (d.signsIn) fx.signsIn = true;
        for (const h of d.hits)
          if (h.rule !== "injected session") {
            if (browser || taken.has(name)) fx.hits.push(h);
          } else if (!h.marked && !fx.injected) fx.injected = h;
      }
    return { ...t, out, fx, browser };
  });
  const touches = (t) =>
    changed === null ||
    t.out.reached.some(
      (r) => r.file === file && within(changed, r.start, r.end),
    ) ||
    (changed.hookDeletions ?? []).some((at) => {
      const b = blockAt(mod, at);
      return ts.isSourceFile(b) || isAncestor(b, t.call);
    });
  const touched = tests.filter(touches);
  for (const t of touched) {
    hits.push(...t.out.hits, ...t.fx.hits);
    const testMarked = marked(mod, t.start);
    if (t.fx.injected && t.browser) {
      const where = `${path.basename(t.fx.injected.file)}:${t.fx.injected.line}`;
      const h = hit(mod, t.call, "injected session");
      hits.push({
        ...h,
        marked: testMarked,
        text: `${h.text.slice(0, 80)} (its fixtures inject a session, ${where})`,
      });
    } else if (t.browser && !t.out.signsIn && !t.fx.signsIn) {
      hits.push({
        ...hit(mod, t.call, "no sign-in through the page"),
        marked: testMarked,
      });
    }
  }
  // Outside the touched tests: all of a new file; in a changed one, each call a changed line is part
  // of, judged whole, and what the calls on changed lines reach.
  const inTouched = (line) =>
    touched.some((t) => line >= t.start && line <= t.end);
  const rest = newOut();
  inspect(mod, mod.sf, rest, null, null);
  for (const h of rest.hits)
    if (
      !inTouched(h.line) &&
      (changed === null || within(changed, h.line, h.end))
    )
      hits.push(h);
  const followed = newOut();
  const seen = new Set();
  const visit = (n) => {
    if (ts.isCallExpression(n) && !inTouched(lineOf(mod, n))) {
      const e = n.expression;
      const nameNode = ts.isIdentifier(e)
        ? e
        : ts.isPropertyAccessExpression(e)
          ? e.name
          : null;
      if (
        nameNode &&
        (changed === null || changed.has(lineOf(mod, nameNode)))
      ) {
        if (nameNode === e) reach(mod, nameNode, followed, seen, false);
        else if (
          ts.isIdentifier(e.expression) &&
          mod.namespaces.has(e.expression.text)
        )
          reach(mod, e, followed, seen, false);
        else
          for (const [m, fn] of methodsNamed(mod, nameNode.text)) {
            const key = m.file + "@" + fn.pos;
            if (seen.has(key)) continue;
            seen.add(key);
            reach(m, fn, followed, seen, false);
          }
      }
    }
    ts.forEachChild(n, visit);
  };
  if (changed === null || changed.size) visit(mod.sf);
  // What the changed calls reach, in this file or another.
  hits.push(...followed.hits);
  // A sign-in through the page deleted outside the touched tests (a helper's goto): a finding where
  // it was.
  for (const at of changed?.signInDeletions ?? []) {
    const line = Math.max(1, Math.floor(at));
    const inReached = touched.some((t) =>
      t.out.reached.some(
        (r) => r.file === file && at >= r.start && at <= r.end,
      ),
    );
    if (inReached) continue;
    // Only inside a surviving function: a whole test deleted (at the top or in a describe) took its
    // sign-in with it.
    const holder = functionAt(mod, at);
    if (!holder || isDescribeCallback(holder)) continue;
    hits.push({
      file,
      line,
      end: line,
      rule: "no sign-in through the page",
      marked: marked(mod, line),
      text: "a sign-in through the page was removed here",
    });
  }
  return hits;
}

// The innermost function that encloses a position between two lines, or null.
function functionAt(mod, at) {
  let best = null;
  const visit = (n) => {
    if (isFunction(n) && lineOf(mod, n) < at && endLineOf(mod, n) > at)
      best = n;
    ts.forEachChild(n, visit);
  };
  visit(mod.sf);
  return best;
}

// Whether a function is the callback of `<test>.describe(...)` (or describe.serial, ...).
function isDescribeCallback(fn) {
  const call = fn.parent;
  if (!call || !ts.isCallExpression(call) || !call.arguments.includes(fn))
    return false;
  for (
    let e = call.expression;
    e && ts.isPropertyAccessExpression(e);
    e = e.expression
  )
    if (e.name.text === "describe") return true;
  return false;
}

// What each name an import statement binds refers to: "<module> <exported name>" ("default" for a
// default import, "*" for a namespace).
function importBindings(sf, keep = () => true) {
  const out = new Map();
  for (const st of sf.statements) {
    if (!ts.isImportDeclaration(st) || !st.importClause || !keep(st)) continue;
    const from = ts.isStringLiteral(st.moduleSpecifier)
      ? st.moduleSpecifier.text
      : "?";
    const c = st.importClause;
    if (c.name) out.set(c.name.text, `${from} default`);
    const b = c.namedBindings;
    if (b && ts.isNamespaceImport(b)) out.set(b.name.text, `${from} *`);
    if (b && ts.isNamedImports(b))
      for (const el of b.elements)
        out.set(el.name.text, `${from} ${(el.propertyName ?? el.name).text}`);
  }
  return out;
}

// A changed constant that holds a path ('/dashboard/...', the sign-in page, a URL), or a changed
// import binding (a name newly imported, or a spec switching its fixtures module), changes every
// line that uses it in the file: those lines count as changed too. A name an edited import still
// binds to the same export is unchanged.
function withConstantUses(mod, changed) {
  if (changed === null) return changed;
  const names = new Set();
  const edited = importBindings(mod.sf, (st) =>
    within(changed, lineOf(mod, st), endLineOf(mod, st)),
  );
  if (edited.size) {
    let before = null;
    try {
      const text = changed.before?.();
      if (typeof text === "string")
        before = importBindings(
          ts.createSourceFile("before.ts", text, ts.ScriptTarget.Latest, true),
        );
    } catch {
      before = null;
    }
    for (const [name, ref] of edited)
      if (!before || before.get(name) !== ref) names.add(name);
  }
  const visit = (n) => {
    if (
      ts.isVariableDeclaration(n) &&
      ts.isIdentifier(n.name) &&
      changed.has(lineOf(mod, n))
    ) {
      const v = stringValue(mod, n.initializer);
      if (v !== null && /^(\/|https?:)/.test(v)) names.add(n.name.text);
    }
    ts.forEachChild(n, visit);
  };
  visit(mod.sf);
  if (!names.size) return changed;
  const out = new Set(changed);
  out.hookDeletions = changed.hookDeletions;
  out.signInDeletions = changed.signInDeletions;
  out.before = changed.before;
  const uses = (n) => {
    if (ts.isIdentifier(n) && names.has(n.text) && isReference(n))
      out.add(lineOf(mod, n));
    ts.forEachChild(n, uses);
  };
  uses(mod.sf);
  return out;
}

// ---------------------------------------------------------------- git

function git(args, cwd) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    maxBuffer: 64 << 20,
  }).replace(/\n$/, "");
}

// The new-side line numbers a zero-context diff adds or changes. A pure deletion is the half line
// after the line it follows, so it touches the test it was inside and not the one above it. A hunk
// whose removed lines held a hook (deleted or replaced) is also listed in .hookDeletions.
export function changedLines(diff) {
  const out = new Set();
  out.hookDeletions = [];
  out.signInDeletions = [];
  const hunks = diff.split(/^(?=@@ )/m).slice(1);
  for (const hunk of hunks) {
    const m = hunk.match(/^@@ -\S+ \+(\d+)(?:,(\d+))? @@/);
    if (!m) continue;
    const start = Number(m[1]);
    const count = m[2] === undefined ? 1 : Number(m[2]);
    const at = count === 0 ? start + 0.5 : start;
    if (count === 0) out.add(at);
    // Comment lines are not code: a goto commented out is a goto removed.
    const code = (sign) =>
      hunk
        .split("\n")
        .filter((l) => l.startsWith(sign))
        .map((l) => l.slice(1))
        .filter((l) => !/^\s*(\/\/|\/\*|\*)/.test(l))
        .join("\n");
    const removed = code("-");
    if (HOOK_TEXT.test(removed)) out.hookDeletions.push(at);
    const added = code("+");
    if (SIGN_IN_GOTO.test(removed) && !SIGN_IN_GOTO.test(added))
      out.signInDeletions.push(at);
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
    const changed = isNew ? null : changedLines(part);
    // The file at the merge base, read only when an import changed (see withConstantUses).
    const from =
      part.match(/^(?:rename|copy) from (.+)$/m)?.[1] ??
      part.match(/^--- a\/(.+)$/m)?.[1];
    if (changed && from)
      changed.before = () => git(["show", `${mergeBase}:${from}`], top);
    out.set(to, { file: path.join(top, to), changed });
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

export function runJourneyCheck(argv, cwd = process.cwd()) {
  const out = [];
  const errOut = [];
  const finish = (code) => ({
    code,
    stdout: out.length ? `${out.join("\n")}\n` : "",
    stderr: errOut.length ? `${errOut.join("\n")}\n` : "",
  });
  if (!ts) {
    errOut.push(
      "journey-check: cannot load typescript; run `yarn install` in e2e/",
    );
    return finish(2);
  }
  let base = "origin/dev";
  const files = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--base") base = argv[++i];
    else if (argv[i].startsWith("-")) {
      errOut.push(`unknown option ${argv[i]}`);
      return finish(2);
    } else files.push({ file: path.resolve(cwd, argv[i]), changed: null });
  }
  const seen = new Set();
  const all = [];
  let targets;
  modules.clear();
  try {
    targets = files.length ? files : changedFiles(base, cwd);
    for (const t of targets)
      for (const h of checkFile(t.file, t.changed)) {
        const key = `${h.file}:${h.line}:${h.rule}`;
        if (seen.has(key)) continue;
        seen.add(key);
        all.push(h);
      }
  } catch (err) {
    errOut.push(`journey-check: ${String(err.message).split("\n")[0]}`);
    return finish(2);
  } finally {
    modules.clear();
  }
  const rel = (f) => path.relative(cwd, f);
  for (const a of all.filter((h) => h.marked))
    out.push(`allowed  ${rel(a.file)}:${a.line}  ${a.rule}  ${a.text}`);
  const found = all.filter((h) => !h.marked);
  for (const f of found)
    out.push(`FOUND    ${rel(f.file)}:${f.line}  ${f.rule}  ${f.text}`);
  out.push(
    `journey-check: ${targets.length} file(s), ${found.length} finding(s), ${all.length - found.length} marked exception(s)`,
  );
  return finish(found.length ? 1 : 0);
}

function main(argv) {
  const result = runJourneyCheck(argv, process.cwd());
  if (result.stdout) process.stdout.write(result.stdout);
  if (result.stderr) process.stderr.write(result.stderr);
  return result.code;
}

// Run as a command, also through a linked path (/var is /private/var on macOS): compare real paths,
// or the check would read nothing and exit 0.
const isMain = (() => {
  try {
    return (
      Boolean(process.argv[1]) &&
      realpathSync(fileURLToPath(import.meta.url)) ===
        realpathSync(process.argv[1])
    );
  } catch {
    return false;
  }
})();
if (isMain) {
  process.exitCode = main(process.argv.slice(2));
}
