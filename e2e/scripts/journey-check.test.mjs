// journey-check, driven on throwaway git repositories: a base commit, then the change
// under test (committed, staged or left untracked), then `journey-check --base <base>`.
// Most cases call runJourneyCheck in-process over a cloned base repo to avoid ~150 cold
// Node+TypeScript startups; dedicated CLI tests still exercise the script entrypoint via spawnSync.
import { after, test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  cpSync,
  mkdtempSync,
  mkdirSync,
  writeFileSync,
  rmSync,
  realpathSync,
  renameSync,
  readFileSync,
  symlinkSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { runJourneyCheck } from "./journey-check.mjs";

const SCRIPT = fileURLToPath(new URL("./journey-check.mjs", import.meta.url));

// Harness files every repository starts with, shaped like e2e/lib today.
const LIB = {
  // Injects the session, as lib/fixtures.ts does.
  "e2e/lib/fixtures.ts": `import { test as base, expect } from '@playwright/test';
export const test = base.extend({
  context: async ({ context }, use) => {
    await context.addInitScript(() => localStorage.setItem('accessToken', 't'));
    await use(context);
  },
});
export { expect };
`,
  // Provisions the actor and signs nobody in.
  "e2e/lib/page-fixtures.ts": `import { test as base, expect } from '@playwright/test';
export const test = base.extend({ actor: async ({}, use) => { await use({ email: 'a', password: 'b' }); } });
export { expect };
`,
  // Signs in through the page, under a name the check is not told.
  "e2e/lib/sign-in.ts": `import type { Page } from '@playwright/test';
export async function enterThroughLogin(page: Page, actor: { email: string; password: string }) {
  await page.goto('/auth/jwt/login');
  await page.getByLabel(/email/i).fill(actor.email);
  await page.getByLabel(/password/i).fill(actor.password);
  await page.getByRole('button', { name: 'Login' }).click();
}
`,
  "e2e/lib/jump.ts": `import type { Page } from '@playwright/test';
export async function openSkills(page: Page) { await page.goto('/dashboard/skills'); }
`,
};

const HEAD = `import { test } from '../../lib/page-fixtures';
import { enterThroughLogin } from '../../lib/sign-in';
`;
const signed = (id, body) => `test('${id}: a goal', async ({ page, actor }) => {
  await enterThroughLogin(page, actor);
  ${body}
});
`;
const CLICK = "await page.getByRole('link', { name: 'Skills' }).click();";

function git(cwd, ...args) {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

function write(root, files) {
  for (const [rel, text] of Object.entries(files)) {
    const full = path.join(root, rel);
    mkdirSync(path.dirname(full), { recursive: true });
    writeFileSync(full, text);
  }
}

function move(root, from, to) {
  mkdirSync(path.dirname(path.join(root, to)), { recursive: true });
  renameSync(path.join(root, from), path.join(root, to));
}

const templates = new Map();
after(() => {
  for (const tpl of templates.values()) {
    rmSync(tpl.dir, { recursive: true, force: true });
  }
  templates.clear();
});

function getTemplate(name, files) {
  let tpl = templates.get(name);
  if (!tpl) {
    const dir = mkdtempSync(path.join(tmpdir(), `journey-tpl-${name}-`));
    git(dir, "init", "-q", "-b", "dev");
    git(dir, "config", "user.email", "t@example.com");
    git(dir, "config", "user.name", "t");
    git(dir, "config", "core.fsync", "none");
    git(dir, "config", "gc.auto", "0");
    write(dir, files);
    git(dir, "add", "-A");
    git(dir, "commit", "-q", "-m", "base");
    tpl = { dir, sha: git(dir, "rev-parse", "HEAD") };
    templates.set(name, tpl);
  }
  return tpl;
}

// base: files of the base commit (LIB is always there). change: makes the change in the root;
// commit: "commit" (default), "stage", or "none" (left untracked).
function run({
  base = {},
  change,
  commit = "commit",
  gitConfig = [],
  template = "lib1",
  cli = false,
  args = null,
}) {
  const tpl =
    template === "lib2"
      ? getTemplate("lib2", { ...LIB, ...LIB2 })
      : getTemplate("lib1", LIB);
  const root = mkdtempSync(path.join(tmpdir(), "journey-"));
  const realRoot = realpathSync(root);
  try {
    cpSync(tpl.dir, realRoot, { recursive: true });
    for (const [k, v] of gitConfig) git(realRoot, "config", k, v);
    let baseSha = tpl.sha;
    if (Object.keys(base).length > 0) {
      write(realRoot, base);
      git(realRoot, "add", "-A");
      git(realRoot, "commit", "-q", "--allow-empty", "-m", "base-extra");
      baseSha = git(realRoot, "rev-parse", "HEAD");
    }
    change(realRoot);
    if (commit !== "none") git(realRoot, "add", "-A");
    if (commit === "commit") git(realRoot, "commit", "-q", "-m", "change");
    const cliArgs = args ?? ["--base", baseSha];
    const r = cli
      ? (() => {
          const spawned = spawnSync(
            process.execPath,
            [SCRIPT, ...cliArgs],
            {
              cwd: realRoot,
              encoding: "utf8",
            },
          );
          return {
            code: spawned.status,
            stdout: spawned.stdout,
            stderr: spawned.stderr,
          };
        })()
      : runJourneyCheck(cliArgs, realRoot);
    const lines = r.stdout.split("\n");
    return {
      code: r.code,
      found: lines
        .filter((l) => l.startsWith("FOUND"))
        .map((l) => l.replace(/\s+/g, " ")),
      allowed: lines.filter((l) => l.startsWith("allowed")),
      out: r.stdout + r.stderr,
    };
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

const add = (files) => (root) => write(root, files);
const has = (r, rule, where) =>
  r.found.some((l) => l.includes(` ${rule} `) && (!where || l.includes(where)));

test("CLI entrypoint exits 0 on a clean journey, 1 on a finding, and 2 on bad options", () => {
  const pass = run({
    cli: true,
    change: add({
      "e2e/flows/a/cli-ok.spec.ts": HEAD + signed("A-E2E-000", CLICK),
    }),
  });
  assert.equal(pass.code, 0, pass.out);
  assert.deepEqual(pass.found, [], pass.out);
  const fail = run({
    cli: true,
    change: add({
      "e2e/flows/a/cli-fail.spec.ts":
        HEAD + signed("A-E2E-000", "await page.goto('/dashboard/skills');"),
    }),
  });
  assert.equal(fail.code, 1, fail.out);
  assert.ok(has(fail, "goto", "cli-fail.spec.ts:5"), fail.out);
  const badOpt = run({
    cli: true,
    commit: "none",
    change: () => {},
    args: ["--bogus"],
  });
  assert.equal(badOpt.code, 2, badOpt.out);
  assert.match(badOpt.out, /unknown option --bogus/);
});

test("a new test that signs in through the page and clicks through passes", () => {
  const r = run({
    change: add({
      "e2e/flows/a/ok.spec.ts": HEAD + signed("A-E2E-001", CLICK),
    }),
  });
  assert.equal(r.code, 0, r.out);
  assert.deepEqual(r.found, []);
});

test("the sign-in page is the only front door", () => {
  for (const jump of [
    "await page.goto('/dashboard');",
    "await page.goto('/');",
    "await page.goto(`/dashboard/observe/${id}/llm-tracing`);",
    "await page.goto(POLICIES_ROUTE);",
    "await page.goto('http://localhost:3031/dashboard/skills');",
  ]) {
    const r = run({
      change: add({
        "e2e/flows/a/j.spec.ts": HEAD + signed("A-E2E-002", jump),
      }),
    });
    assert.equal(r.found.length, 1, `${jump}\n${r.out}`);
    assert.ok(has(r, "goto"), `${jump}\n${r.out}`);
  }
});

test("H2: a test on the session-injecting fixture fails even if it opens the sign-in page", () => {
  const spec = `import { test } from '../../lib/fixtures';
test('A-E2E-003: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const r = run({ change: add({ "e2e/flows/a/inj.spec.ts": spec }) });
  assert.equal(r.code, 1, r.out);
  assert.ok(has(r, "injected session"), r.out);
});

test("H2: storageState and addCookies inject a session; extraHTTPHeaders rewrites requests", () => {
  const cases = [
    ["test.use({ storageState: 'auth.json' });", "injected session"],
    ["await page.context().addCookies([]);", "injected session"],
    [
      "test.use({ extraHTTPHeaders: { Authorization: 'x' } });",
      "request faking",
    ],
  ];
  for (const [line, rule] of cases) {
    const spec = line.startsWith("test.use")
      ? HEAD + line + "\n" + signed("A-E2E-004", CLICK)
      : HEAD + signed("A-E2E-004", line);
    const r = run({ change: add({ "e2e/flows/a/s.spec.ts": spec }) });
    assert.equal(r.code, 1, line);
    assert.ok(has(r, rule), `${line}\n${r.out}`);
  }
});

test("a browser test that never signs in through the page is a finding; a browserless one is not", () => {
  const none = `${HEAD}test('A-E2E-005: g', async ({ page }) => {\n  ${CLICK}\n});\n`;
  const r = run({ change: add({ "e2e/flows/a/n.spec.ts": none }) });
  assert.ok(has(r, "no sign-in through the page"), r.out);
  const api = `${HEAD}test('A-E2E-006: g', async ({ actor }) => {\n  await actor.api.get('/x');\n});\n`;
  assert.deepEqual(
    run({ change: add({ "e2e/flows/a/api.spec.ts": api }) }).found,
    [],
  );
});

test("H1: a test whose title is on the next line is still checked", () => {
  const spec = `${HEAD}test(
  'A-E2E-007: a title long enough that the formatter moved it to its own line',
  async ({ page }) => {
    await page.goto('/dashboard/skills');
  },
);
`;
  const r = run({ change: add({ "e2e/flows/a/t.spec.ts": spec }) });
  assert.ok(has(r, "goto"), r.out);
  assert.ok(has(r, "no sign-in through the page"), r.out);
});

test("H1: a test function imported under another name is still checked", () => {
  const spec = `import { test as scopeTest } from '../../lib/page-fixtures';
scopeTest('A-E2E-008: g', async ({ page }) => {
  ${CLICK}
});
`;
  const r = run({ change: add({ "e2e/flows/a/alias.spec.ts": spec }) });
  assert.ok(has(r, "no sign-in through the page"), r.out);
});

test("H3: a touched test's in-file helper that deep-links is a finding", () => {
  const before = `${HEAD}async function openCall(page) {
  await page.goto('/dashboard/observe/1/voice');
}
${signed("A-E2E-009", "await openCall(page);")}`;
  const r = run({
    base: { "e2e/flows/a/h.spec.ts": before },
    change: add({
      "e2e/flows/a/h.spec.ts": before.replace(
        "await openCall(page);",
        "await openCall(page);\n  " + CLICK,
      ),
    }),
  });
  assert.ok(has(r, "goto", "h.spec.ts:4"), r.out);
});

test("H3: a helper imported from e2e/lib that deep-links is a finding", () => {
  const spec = `${HEAD}import { openSkills } from '../../lib/jump';
${signed("A-E2E-010", "await openSkills(page);")}`;
  const r = run({ change: add({ "e2e/flows/a/l.spec.ts": spec }) });
  assert.ok(has(r, "goto", "jump.ts"), r.out);
});

test("H3: a new file under e2e/flows that is not a spec is checked", () => {
  const stubs = `export async function stubDrafts(page) {
  await page.route('**/api/drafts/', (r) => r.fulfill({ json: [] }));
}
`;
  const r = run({ change: add({ "e2e/flows/a/drafts.stubs.ts": stubs }) });
  assert.ok(has(r, "request faking", "drafts.stubs.ts"), r.out);
});

test("H3: a changed line in e2e/lib is checked", () => {
  const r = run({
    change: add({
      "e2e/lib/jump.ts":
        LIB["e2e/lib/jump.ts"] +
        "export const x = (page) => page.evaluate(() => 1);\n",
    }),
  });
  assert.ok(has(r, "page script", "jump.ts"), r.out);
});

test("M1: a renamed spec is checked against its old path", () => {
  // The legacy test jumps; a move that touches it must not be read as a new file.
  const old = `${HEAD}test('A-E2E-011: legacy', async ({ page }) => {
  await page.goto('/dashboard/skills');
});
`;
  // A user who turned rename detection off must not turn the check's off.
  const gitConfig = [["diff.renames", "false"]];
  const moved = run({
    gitConfig,
    base: { "e2e/flows/a/old.spec.ts": old },
    change: (root) =>
      move(root, "e2e/flows/a/old.spec.ts", "e2e/flows/b/new.spec.ts"),
  });
  assert.deepEqual(moved.found, [], moved.out);
  const grown = run({
    gitConfig,
    base: { "e2e/flows/a/old.spec.ts": old },
    change: (root) => {
      move(root, "e2e/flows/a/old.spec.ts", "e2e/flows/b/new.spec.ts");
      write(root, {
        "e2e/flows/b/new.spec.ts":
          old + signed("A-E2E-012", "await page.goto('/dashboard/skills');"),
      });
    },
  });
  assert.ok(has(grown, "goto", "new.spec.ts"), grown.out);
});

test("M2: a quote in a regex or braces in a template do not run one test into the next", () => {
  const before = `${HEAD}test('A-E2E-013: old', async ({ page }) => {
  const re = /it's \\(here/;
  const sql = \`SELECT { FROM t WHERE x = '\${'a'}'\`;
  await page.goto('/dashboard/skills');
});
${signed("A-E2E-014", CLICK)}`;
  const r = run({
    base: { "e2e/flows/a/m.spec.ts": before },
    change: add({
      "e2e/flows/a/m.spec.ts": before.replace(CLICK, CLICK + "\n  " + CLICK),
    }),
  });
  assert.deepEqual(r.found, [], r.out);
});

test("M3: a sign-in in beforeEach counts, and a marked test line is allowed", () => {
  const hook = `${HEAD}test.beforeEach(async ({ page, actor }) => { await enterThroughLogin(page, actor); });
test('A-E2E-015: g', async ({ page }) => {
  ${CLICK}
});
`;
  const h = run({ change: add({ "e2e/flows/a/hook.spec.ts": hook }) });
  assert.deepEqual(h.found, [], h.out);
  const marked = `${HEAD}// journey: drives the sign-in form itself, with its own assertions
test('A-E2E-016: g', async ({ page }) => {
  ${CLICK}
});
`;
  const r = run({ change: add({ "e2e/flows/a/mk.spec.ts": marked }) });
  assert.deepEqual(r.found, [], r.out);
  assert.equal(r.allowed.length, 1, r.out);
});

test("L1: a new spec that is not added to git is checked", () => {
  const r = run({
    change: add({
      "e2e/flows/a/u.spec.ts":
        HEAD + signed("A-E2E-017", "await page.goto('/dashboard/skills');"),
    }),
    commit: "none",
  });
  assert.ok(has(r, "goto", "u.spec.ts"), r.out);
});

test("L2: coloured git output does not hide changed lines", () => {
  const before = HEAD + signed("A-E2E-018", CLICK);
  const r = run({
    gitConfig: [
      ["color.ui", "always"],
      ["color.diff", "always"],
    ],
    base: { "e2e/flows/a/c.spec.ts": before },
    change: add({
      "e2e/flows/a/c.spec.ts": before.replace(
        CLICK,
        "await page.goto('/dashboard/skills');",
      ),
    }),
  });
  assert.ok(has(r, "goto"), r.out);
});

test("L3: other spellings and calls that skip the journey are found", () => {
  for (const [line, rule] of [
    ["await page['goto']('/dashboard/skills');", "goto"],
    ["await page.goto ('/dashboard/skills');", "goto"],
    ["const go = page.goto.bind(page);", "goto"],
    ["await page?.goto('/dashboard/skills');", "goto"],
    ["await page.waitForFunction(() => window.ready);", "page script"],
  ]) {
    const r = run({
      change: add({
        "e2e/flows/a/x.spec.ts": HEAD + signed("A-E2E-019", line),
      }),
    });
    assert.equal(r.found.length, 1, `${line}\n${r.out}`);
    assert.ok(has(r, rule), `${line}\n${r.out}`);
  }
});

test("L3: a commented-out sign-in in a CRLF file does not count", () => {
  const spec = `import { test } from '../../lib/page-fixtures';\r\ntest('A-E2E-020: g', async ({ page }) => {\r\n  // await page.goto('/auth/jwt/login');\r\n  ${CLICK}\r\n});\r\n`;
  const r = run({ change: add({ "e2e/flows/a/crlf.spec.ts": spec }) });
  assert.ok(has(r, "no sign-in through the page"), r.out);
});

test("L4: every forbidden call is found", () => {
  for (const [line, rule] of [
    ["await page.evaluate(() => 1);", "page script"],
    ["await page.$eval('a', (e) => e);", "page script"],
    ["await page.$$eval('a', (e) => e);", "page script"],
    ["await page.locator('a').dispatchEvent('click');", "page script"],
    ["await page.setContent('<p/>');", "page script"],
    ["await page.context().addInitScript(() => 1);", "injected session"],
    ["await page.exposeFunction('f', () => 1);", "page script"],
    ["await page.route('**/x', (r) => r.abort());", "request faking"],
    ["await page.routeFromHAR('x.har');", "request faking"],
    ["await page.setExtraHTTPHeaders({});", "request faking"],
  ]) {
    const r = run({
      change: add({
        "e2e/flows/a/f.spec.ts": HEAD + signed("A-E2E-021", line),
      }),
    });
    assert.equal(r.code, 1, `${line}\n${r.out}`);
    assert.ok(has(r, rule), `${line}\n${r.out}`);
  }
});

test("L4: a journey marker counts only on the line or the line directly above, with a reason", () => {
  const code = (body) =>
    run({
      change: add({
        "e2e/flows/a/k.spec.ts": HEAD + signed("A-E2E-022", body),
      }),
    }).code;
  assert.equal(
    code("await page.evaluate(() => 1); // journey: read-only layout check"),
    0,
  );
  assert.equal(
    code("// journey: read-only layout check\n  await page.evaluate(() => 1);"),
    0,
  );
  assert.equal(
    code(
      "// journey: read-only layout check\n\n  await page.evaluate(() => 1);",
    ),
    1,
  );
  assert.equal(code("await page.evaluate(() => 1); // journey:"), 1);
});

test("in a changed spec an untouched test is left alone, and a deletion inside a test touches it", () => {
  const before = `${HEAD}test('A-E2E-023: old', async ({ page }) => {
  await page.goto('/dashboard/skills');
  ${CLICK}
});
${signed("A-E2E-024", CLICK + "\n  " + CLICK)}`;
  const untouched = run({
    base: { "e2e/flows/a/d.spec.ts": before },
    change: add({
      "e2e/flows/a/d.spec.ts": before.replace(
        "A-E2E-024: a goal",
        "A-E2E-024: another goal",
      ),
    }),
  });
  assert.deepEqual(untouched.found, [], untouched.out);
  const deleted = run({
    base: { "e2e/flows/a/d.spec.ts": before },
    change: add({
      "e2e/flows/a/d.spec.ts": before.replace(
        `  ${CLICK}\n});\ntest('A-E2E-024`,
        "});\ntest('A-E2E-024",
      ),
    }),
  });
  assert.ok(has(deleted, "goto", "d.spec.ts:4"), deleted.out);
});

test("a function named storageState is not a session option", () => {
  const helper = `export function wrap(req) {
  return { storageState: (opts) => req.storageState(opts), extraHTTPHeaders() { return {}; } };
}
`;
  const r = run({ change: add({ "e2e/lib/transport.ts": helper }) });
  assert.deepEqual(r.found, [], r.out);
});

// ---------------------------------------------------------------- round 2

// Shapes from e2e/lib that round 2 found escaping: a class method that injects, a fixture whose value
// is a function referenced by name, a fixture built on the injecting one, a seeding class.
const LIB2 = {
  // Like lib/scope-actors.ts openContext.
  "e2e/lib/scopes.ts": `import type { Browser } from '@playwright/test';
export class Scopes {
  async openContext(browser: Browser) {
    const context = await browser.newContext();
    await context.addInitScript(() => localStorage.setItem('accessToken', 't'));
    return context;
  }
}
`,
  // The scopes object handed to a test as a fixture value, as scopeActors is.
  "e2e/lib/scope-fixtures.ts": `import { test as base, expect } from './page-fixtures';
import { Scopes } from './scopes';
export const test = base.extend({ scopes: async ({}, use) => { await use(new Scopes()); } });
export { expect };
`,
  "e2e/lib/by-ref.ts": `import { test as base, expect } from '@playwright/test';
const withSession = async ({ context }, use) => {
  await context.addInitScript(() => localStorage.setItem('accessToken', 't'));
  await use(context);
};
export const test = base.extend({ context: withSession });
export { expect };
`,
  "e2e/lib/licensed.ts": `import { test as base, expect } from './fixtures';
export const test = base.extend({ licence: async ({}, use) => { await use('x'); } });
export { expect };
`,
  // Like lib/error-feed-harness.ts: a seeding class with a method named evaluate.
  "e2e/lib/feed-harness.ts": `export class FeedHarness {
  async evaluate(project: string, minutes: number) { return { project, minutes }; }
}
`,
  "e2e/lib/enter.ts": `import type { Page } from '@playwright/test';
export async function enter(page: Page) {
  await page.goto(
    '/auth/jwt/login',
  );
}
`,
  // A page object whose method opens the sign-in page.
  "e2e/lib/door.ts": `import type { Page } from '@playwright/test';
export class Door {
  async enter(page: Page) { await page.goto('/auth/jwt/login'); }
}
`,
  "e2e/lib/sign-in-const.ts": `import type { Page } from '@playwright/test';
export const LOGIN = '/auth/jwt/login';
export async function signIn(page: Page) { await page.goto(LOGIN); }
`,
};
const run2 = (opts) =>
  run({ ...opts, template: "lib2", base: opts.base ?? {} });
const only = (r, rule, where) => {
  assert.equal(r.found.length, 1, r.out);
  assert.ok(has(r, rule, where), r.out);
};

test("r2-H1: a class method that injects a session is a finding, built in the test or handed in as a fixture", () => {
  const built = `import { test } from '../../lib/page-fixtures';
import { Scopes } from '../../lib/scopes';
test('B-E2E-001: g', async ({ browser }) => {
  const scopes = new Scopes();
  const context = await scopes.openContext(browser);
  const page = await context.newPage();
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/built.spec.ts": built }) });
  assert.equal(r.code, 1, r.out);
  only(r, "injected session", "scopes.ts:5");
  const handed = `import { test } from '../../lib/scope-fixtures';
test('B-E2E-002: g', async ({ browser, scopes }) => {
  const context = await scopes.openContext(browser);
  const page = await context.newPage();
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const f = run2({ change: add({ "e2e/flows/b/handed.spec.ts": handed }) });
  assert.equal(f.code, 1, f.out);
  only(f, "injected session", "scopes.ts:5");
});

test("r2-H1: a fixture that injects through a function referenced by name is a finding", () => {
  const spec = `import { test } from '../../lib/by-ref';
test('B-E2E-003: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/ref.spec.ts": spec }) });
  assert.equal(r.code, 1, r.out);
  only(r, "injected session", "ref.spec.ts:2");
});

test("r2-H1: a method that opens the sign-in page does not count as signing in", () => {
  // Methods are followed by name only, so they may add findings but never excuse one.
  const spec = `import { test } from '../../lib/page-fixtures';
import { Door } from '../../lib/door';
test('B-E2E-004: g', async ({ page }) => {
  await new Door().enter(page);
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/door.spec.ts": spec }) });
  only(r, "no sign-in through the page", "door.spec.ts:3");
});

const HOOKED = `${HEAD}import { openSkills } from '../../lib/jump';
test.beforeEach(async ({ page, actor }) => {
  await enterThroughLogin(page, actor);
});
test('B-E2E-005: g', async ({ page }) => {
  ${CLICK}
});
`;

test("r2-H2: a changed hook touches the tests it runs for, and its calls are followed", () => {
  const r = run2({
    base: { "e2e/flows/b/hook.spec.ts": HOOKED },
    change: add({
      "e2e/flows/b/hook.spec.ts": HOOKED.replace(
        "await enterThroughLogin(page, actor);\n});",
        "await enterThroughLogin(page, actor);\n  await openSkills(page);\n});",
      ),
    }),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "goto", "jump.ts:2");
  // A hook that stops signing in leaves its tests without a sign-in: only touching them finds that.
  const dropped = run2({
    base: { "e2e/flows/b/hook.spec.ts": HOOKED },
    change: add({
      "e2e/flows/b/hook.spec.ts": HOOKED.replace(
        "await enterThroughLogin(page, actor);\n});",
        "await page.getByRole('link', { name: 'Home' }).click();\n});",
      ),
    }),
  });
  only(dropped, "no sign-in through the page", "hook.spec.ts:7");
});

test("r2-H2: a deleted sign-in hook touches the tests it ran for", () => {
  const r = run2({
    base: { "e2e/flows/b/hook.spec.ts": HOOKED },
    change: add({
      "e2e/flows/b/hook.spec.ts": HOOKED.replace(
        "test.beforeEach(async ({ page, actor }) => {\n  await enterThroughLogin(page, actor);\n});\n",
        "",
      ),
    }),
  });
  only(r, "no sign-in through the page", "hook.spec.ts:4");
});

test("r2-H2: a changed in-file helper touches the tests that call it", () => {
  const helped = `${HEAD}import { openSkills } from '../../lib/jump';
async function open(page) {
  ${CLICK}
}
${signed("B-E2E-006", "await open(page);")}`;
  const r = run2({
    base: { "e2e/flows/b/helped.spec.ts": helped },
    change: add({
      "e2e/flows/b/helped.spec.ts": helped.replace(
        `  ${CLICK}\n}`,
        "  await openSkills(page);\n}",
      ),
    }),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "goto", "jump.ts:2");
  const enter = `${HEAD}async function enter(page, actor) {
  await enterThroughLogin(page, actor);
}
test('B-E2E-023: g', async ({ page, actor }) => {
  await enter(page, actor);
  ${CLICK}
});
`;
  const stopped = run2({
    base: { "e2e/flows/b/enter.spec.ts": enter },
    change: add({
      "e2e/flows/b/enter.spec.ts": enter.replace(
        "  await enterThroughLogin(page, actor);\n}",
        `  ${CLICK}\n}`,
      ),
    }),
  });
  only(stopped, "no sign-in through the page", "enter.spec.ts:6");
});

test("r2-H2: a changed line outside a test is judged by its whole call", () => {
  const r = run2({
    change: add({
      "e2e/lib/enter.ts": LIB2["e2e/lib/enter.ts"].replace(
        "'/auth/jwt/login',",
        "'/dashboard/skills',",
      ),
    }),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "goto", "enter.ts:3");
});

test("r2-H2: a changed line outside a test has its calls followed", () => {
  const helper = `import type { Page } from '@playwright/test';
import { openSkills } from './jump';
export async function land(page: Page) {
  await page.getByRole('link', { name: 'Home' }).click();
}
`;
  const r = run2({
    base: { "e2e/lib/land.ts": helper },
    change: add({
      "e2e/lib/land.ts": helper.replace(
        "await page.getByRole('link', { name: 'Home' }).click();",
        "await openSkills(page);",
      ),
    }),
  });
  only(r, "goto", "jump.ts:2");
});

test("r2-H2: a changed method call outside a test has the method followed", () => {
  const helper = `import type { Browser } from '@playwright/test';
import { Scopes } from './scopes';
export async function openAs(browser: Browser, scopes: Scopes) {
  return browser.newContext();
}
`;
  const r = run2({
    base: { "e2e/lib/open-as.ts": helper },
    change: add({
      "e2e/lib/open-as.ts": helper.replace(
        "return browser.newContext();",
        "return scopes.openContext(browser);",
      ),
    }),
  });
  only(r, "injected session", "scopes.ts:5");
});

test("r2-H2: a sign-in hook replaced by other lines touches the tests it ran for", () => {
  const r = run2({
    base: { "e2e/flows/b/hook.spec.ts": HOOKED },
    change: add({
      "e2e/flows/b/hook.spec.ts": HOOKED.replace(
        "test.beforeEach(async ({ page, actor }) => {\n  await enterThroughLogin(page, actor);\n});\n",
        "// The sign-in moved to each test.\n",
      ),
    }),
  });
  only(r, "no sign-in through the page", "hook.spec.ts:5");
});

test("r2-H2: a changed helper's call to another helper in the same file is followed", () => {
  const helpers = `import type { Page } from '@playwright/test';
export async function deep(page: Page) {
  await page.goto('/dashboard/skills');
}
export async function land(page: Page) {
  await page.getByRole('link', { name: 'Home' }).click();
}
`;
  const r = run2({
    base: { "e2e/lib/two.ts": helpers },
    change: add({
      "e2e/lib/two.ts": helpers.replace(
        "await page.getByRole('link', { name: 'Home' }).click();",
        "await deep(page);",
      ),
    }),
  });
  only(r, "goto", "two.ts:3");
});

test("r2-H1: fixtures handed to extend by shorthand, by name or spread are read", () => {
  const inject =
    "await context.addInitScript(() => localStorage.setItem('accessToken', 't'));";
  const shapes = {
    shorthand: `const context = async ({ context }, use) => {
  ${inject}
  await use(context);
};
export const test = base.extend({ context });`,
    named: `const shared = { context: async ({ context }, use) => {
  ${inject}
  await use(context);
} };
export const test = base.extend(shared);`,
    spread: `const shared = { context: async ({ context }, use) => {
  ${inject}
  await use(context);
} };
export const test = base.extend({ ...shared });`,
  };
  for (const [shape, body] of Object.entries(shapes)) {
    const lib = `import { test as base, expect } from '@playwright/test';
${body}
export { expect };
`;
    const spec = `import { test } from '../../lib/shaped';
test('B-E2E-024: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
    const r = run2({
      base: { "e2e/lib/shaped.ts": lib },
      change: add({ "e2e/flows/b/shaped.spec.ts": spec }),
    });
    assert.equal(r.code, 1, `${shape}\n${r.out}`);
    assert.ok(
      has(r, "injected session", "shaped.spec.ts:2"),
      `${shape}\n${r.out}`,
    );
  }
});

test("r2-M1: a browserless test on the injecting fixture needs no sign-in", () => {
  const api = `import { test } from '../../lib/fixtures';
test('B-E2E-007: g', async ({ actor }) => {
  await actor.api.get('/x');
});
`;
  const r = run2({ change: add({ "e2e/flows/b/api.spec.ts": api }) });
  assert.equal(r.code, 0, r.out);
  assert.deepEqual(r.found, [], r.out);
  // A page used only in a hook is still a browser test.
  const hooked = `import { test } from '../../lib/fixtures';
test.beforeEach(async ({ page }) => { ${CLICK} });
test('B-E2E-008: g', async ({ actor }) => {
  await actor.api.get('/x');
});
`;
  const h = run2({ change: add({ "e2e/flows/b/hooked.spec.ts": hooked }) });
  only(h, "injected session", "hooked.spec.ts:3");
  // A browser used only to open a context is still a browser test.
  const viaBrowser = `${HEAD}test('B-E2E-009: g', async ({ browser }) => {
  const page = await (await browser.newContext()).newPage();
  ${CLICK}
});
`;
  const b = run2({
    change: add({ "e2e/flows/b/browser.spec.ts": viaBrowser }),
  });
  only(b, "no sign-in through the page", "browser.spec.ts:3");
});

test("r2-L1: our own seeding method named evaluate is not page script; the page's is", () => {
  const spec = `${HEAD}import { FeedHarness } from '../../lib/feed-harness';
${signed(
  "B-E2E-010",
  `const harness = new FeedHarness();
  const local = { evaluate: async (p, m) => m };
  await harness.evaluate('p', 10);
  await local.evaluate('p', 10);
  ${CLICK}`,
)}`;
  const r = run2({ change: add({ "e2e/flows/b/seed.spec.ts": spec }) });
  assert.deepEqual(r.found, [], r.out);
  const page = run2({
    change: add({
      "e2e/flows/b/seed.spec.ts": spec.replace(
        "await local.evaluate('p', 10);",
        "await page.evaluate(() => 1);",
      ),
    }),
  });
  only(page, "page script");
});

test("r2-L1: a property named route read as data is not request faking; a call is", () => {
  const spec =
    HEAD +
    signed(
      "B-E2E-011",
      `const routes = [{ route: 'sessions' }].map((surface) => surface.route);
  ${CLICK}`,
    );
  assert.deepEqual(
    run2({ change: add({ "e2e/flows/b/data.spec.ts": spec }) }).found,
    [],
  );
  const called = run2({
    change: add({
      "e2e/flows/b/data.spec.ts": spec.replace(
        "const routes = [{ route: 'sessions' }].map((surface) => surface.route);",
        "await page.route('**/x', (r) => r.abort());",
      ),
    }),
  });
  only(called, "request faking");
});

test("r2-L1: headers and storage state on an API request context are not the browser's; on a browser context they are", () => {
  const api = `${HEAD.replace("import { test }", "import { request } from '@playwright/test';\nimport { test }")}import { newBackendRequest } from '../../lib/backend';
${signed(
  "B-E2E-012",
  `const a = await request.newContext({ extraHTTPHeaders: { 'X-Api-Key': 'k' } });
  const b = await newBackendRequest({ extraHTTPHeaders: { 'X-Api-Key': 'k' }, storageState: 's.json' });
  ${CLICK}`,
)}`;
  const backend = {
    "e2e/lib/backend.ts": `import { request } from '@playwright/test';
export function newBackendRequest(opts) { return request.newContext(opts); }
`,
  };
  const r = run2({
    base: backend,
    change: add({ "e2e/flows/b/hdr.spec.ts": api }),
  });
  assert.deepEqual(r.found, [], r.out);
  for (const [line, rule] of [
    [
      "const c = await browser.newContext({ extraHTTPHeaders: { 'X-Api-Key': 'k' } });",
      "request faking",
    ],
    [
      "const c = await browser.newContext({ storageState: 's.json' });",
      "injected session",
    ],
  ]) {
    const b = run2({
      change: add({
        "e2e/flows/b/hdr.spec.ts": `${HEAD}test('B-E2E-013: g', async ({ page, actor, browser }) => {
  await enterThroughLogin(page, actor);
  ${line}
});
`,
      }),
    });
    only(b, rule);
  }
});

test("r2-L2: deleting the last test of a spec does not touch the test above it", () => {
  const two = `import { test } from '../../lib/page-fixtures';
test('B-E2E-014: legacy', async ({ page }) => {
  await page.goto('/dashboard/skills');
});

test('B-E2E-015: last', async ({ page }) => {
  ${CLICK}
});
`;
  const r = run2({
    base: { "e2e/flows/b/two.spec.ts": two },
    change: add({
      "e2e/flows/b/two.spec.ts":
        two.slice(0, two.indexOf("\n\ntest('B-E2E-015")) + "\n",
    }),
  });
  assert.equal(r.code, 0, r.out);
  assert.deepEqual(r.found, [], r.out);
});

test("r2-L3: a test titled by a constant is checked", () => {
  const spec = `import { test } from '../../lib/page-fixtures';
const TITLE = 'B-E2E-016: g';
test(TITLE, async ({ page }) => {
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/title.spec.ts": spec }) });
  only(r, "no sign-in through the page", "title.spec.ts:3");
});

test("r2-L3: a journey marker inside a string is not a marker", () => {
  const spec =
    HEAD +
    signed(
      "B-E2E-017",
      "await page.goto('/dashboard/skills'); const note = '// journey: x';",
    );
  const r = run2({ change: add({ "e2e/flows/b/str.spec.ts": spec }) });
  assert.equal(r.allowed.length, 0, r.out);
  only(r, "goto", "str.spec.ts:5");
});

test("r2-L3: a fixture's own goto is a finding", () => {
  const fx = {
    "e2e/lib/deep-fixtures.ts": `import { test as base, expect } from './page-fixtures';
export const test = base.extend({ landed: async ({ page }, use) => {
  await page.goto('/dashboard/skills');
  await use(page);
} });
export { expect };
`,
  };
  // The test takes the fixture, so it runs.
  const spec = `import { test } from '../../lib/deep-fixtures';
import { enterThroughLogin } from '../../lib/sign-in';
${signed("B-E2E-018", CLICK).replace("async ({ page, actor })", "async ({ page, actor, landed })")}`;
  const r = run2({ base: fx, change: add({ "e2e/flows/b/fx.spec.ts": spec }) });
  only(r, "goto", "deep-fixtures.ts:3");
});

test("r2-L4: a fixture built on the injecting one is a finding", () => {
  const spec = `import { test } from '../../lib/licensed';
test('B-E2E-019: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/lic.spec.ts": spec }) });
  only(r, "injected session", "lic.spec.ts:2");
});

test("r2-L4: a test function built with extend in the spec is a test function", () => {
  const spec = `import { test as base } from '../../lib/page-fixtures';
const scoped = base.extend({ extra: async ({}, use) => { await use(1); } });
scoped('B-E2E-020: g', async ({ page }) => {
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/ext.spec.ts": spec }) });
  only(r, "no sign-in through the page", "ext.spec.ts:3");
});

test("r2-L4: an unchanged test.use applies to a touched test", () => {
  const before = `${HEAD}test.use({ storageState: 'auth.json' });
${signed("B-E2E-021", CLICK)}`;
  const r = run2({
    base: { "e2e/flows/b/use.spec.ts": before },
    change: add({
      "e2e/flows/b/use.spec.ts": before.replace(CLICK, CLICK + "\n  " + CLICK),
    }),
  });
  only(r, "injected session", "use.spec.ts:3");
});

test("r2-M2: a sign-in path held in a constant counts as the sign-in page", () => {
  const spec = `import { test } from '../../lib/page-fixtures';
import { signIn } from '../../lib/sign-in-const';
test('B-E2E-022: g', async ({ page }) => {
  await signIn(page);
  ${CLICK}
});
`;
  const r = run2({ change: add({ "e2e/flows/b/const.spec.ts": spec }) });
  assert.equal(r.code, 0, r.out);
  assert.deepEqual(r.found, [], r.out);
});

test("r2-L5: errors exit 2, apart from findings", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "journey-err-"));
  try {
    const missing = spawnSync(
      process.execPath,
      [SCRIPT, path.join(dir, "nope.spec.ts")],
      { encoding: "utf8" },
    );
    assert.equal(missing.status, 2, missing.stdout + missing.stderr);
    const broken = path.join(dir, "broken.spec.ts");
    writeFileSync(
      broken,
      "import { test } from '@playwright/test';\ntest('x', async ({ page }) => {\n",
    );
    const parse = spawnSync(process.execPath, [SCRIPT, broken], {
      encoding: "utf8",
    });
    assert.equal(parse.status, 2, parse.stdout + parse.stderr);
    // Without typescript beside it the check cannot read anything.
    const alone = path.join(dir, "journey-check.mjs");
    writeFileSync(alone, readFileSync(SCRIPT, "utf8"));
    const ok = path.join(dir, "ok.spec.ts");
    writeFileSync(ok, "export {};\n");
    const nots = spawnSync(process.execPath, [alone, ok], {
      encoding: "utf8",
      cwd: dir,
    });
    assert.equal(nots.status, 2, nots.stdout + nots.stderr);
    assert.match(nots.stderr, /cannot load typescript/);
    // Run through a linked path, it still runs (and does not exit 0 having read nothing).
    const link = path.join(dir, "linked.mjs");
    symlinkSync(SCRIPT, link);
    const linked = spawnSync(process.execPath, [link, broken], {
      encoding: "utf8",
    });
    assert.equal(linked.status, 2, linked.stdout + linked.stderr);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------- fixes read after round 2

const lifted = (spec) => ({ "e2e/flows/c/x.spec.ts": spec });

test("r3-N1: a browserless test is not charged with what its fixtures do in the page", () => {
  const base = {
    "e2e/lib/redact.ts": `export async function masked(page) {
  await page.locator('p').evaluateAll(() => 1);
}
`,
    "e2e/lib/shots.ts": `import { test as base, expect } from './fixtures';
import { masked } from './redact';
export const test = base.extend({ shoot: async ({}, use) => { await use(masked); } });
export { expect };
`,
  };
  const api = `import { test } from '../../lib/shots';
test('C-E2E-001: g', async ({ actor }) => {
  await actor.api.get('/x');
});
`;
  const r = run2({ base, change: add(lifted(api)) });
  assert.equal(r.code, 0, r.out);
  assert.deepEqual(r.found, [], r.out);
  const browser = api
    .replace("async ({ actor })", "async ({ page, shoot })")
    .replace(
      "await actor.api.get('/x');",
      "await page.goto('/auth/jwt/login');",
    );
  const b = run2({ base, change: add(lifted(browser)) });
  assert.ok(has(b, "page script", "redact.ts:2"), b.out);
});

test("r3-N1: a fixture that may be automatic runs for every browser test", () => {
  const base = {
    "e2e/lib/redact.ts": `export async function masked(page) {
  await page.locator('p').evaluateAll(() => 1);
}
`,
    "e2e/lib/auto-shots.ts": `import { test as base, expect } from './page-fixtures';
import { masked } from './redact';
const directory = process.env.SHOTS;
export const test = base.extend({ shots: [async ({ page }, use) => { await use(); await masked(page); }, { auto: Boolean(directory) }] });
export { expect };
`,
  };
  const spec = `import { test } from '../../lib/auto-shots';
import { enterThroughLogin } from '../../lib/sign-in';
${signed("C-E2E-013", CLICK)}`;
  const r = run2({ base, change: add(lifted(spec)) });
  only(r, "page script", "redact.ts:2");
});

test("r3-N2: a page under another fixture name is a browser test", () => {
  const base = {
    "e2e/lib/admin.ts": `import { test as base, expect } from './page-fixtures';
export const test = base.extend({
  adminContext: async ({ browser }, use) => {
    const c = await browser.newContext({ storageState: 'admin.json' });
    await use(c);
  },
  adminPage: async ({ adminContext }, use) => { await use(await adminContext.newPage()); },
  plainPage: async ({ browser }, use) => { await use(await (await browser.newContext()).newPage()); },
});
export { expect };
`,
  };
  const injected = `import { test } from '../../lib/admin';
test('C-E2E-002: g', async ({ adminPage }) => {
  await adminPage.goto('/auth/jwt/login');
  await adminPage.getByRole('link', { name: 'Skills' }).click();
});
`;
  const r = run2({ base, change: add(lifted(injected)) });
  assert.equal(r.code, 1, r.out);
  assert.ok(has(r, "injected session", "x.spec.ts:2"), r.out);
  const plain = `import { test } from '../../lib/admin';
test('C-E2E-003: g', async ({ plainPage }) => {
  await plainPage.getByRole('link', { name: 'Skills' }).click();
});
`;
  const p = run2({ base, change: add(lifted(plain)) });
  only(p, "no sign-in through the page", "x.spec.ts:2");
});

test("r3-N3: a flows spec with no test the check recognises is an error, not a pass", () => {
  const spec = `import { makeTest } from '../../lib/maker';
const t = makeTest();
t('C-E2E-004: g', async ({ page }) => {
  await page.goto('/dashboard/skills');
});
`;
  const r = run2({
    base: {
      "e2e/lib/maker.ts": "export const makeTest = () => (title, fn) => fn;\n",
    },
    change: add(lifted(spec)),
  });
  assert.equal(r.code, 2, r.out);
  assert.match(r.out, /no test/);
});

test("r3-N3: mergeTests, chained extend and a default-exported test are test functions with fixtures", () => {
  const inject = `context: async ({ context }, use) => {
    await context.addInitScript(() => localStorage.setItem('accessToken', 't'));
    await use(context);
  }`;
  const base = {
    "e2e/lib/chained.ts": `import { test as base, expect } from '@playwright/test';
export const test = base.extend({ x: async ({}, use) => { await use(1); } }).extend({ ${inject} });
export { expect };
`,
    "e2e/lib/def.ts": `import { test as base } from '@playwright/test';
export default base.extend({ ${inject} });
`,
  };
  const body = `async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
}`;
  for (const [shape, spec] of [
    [
      "mergeTests",
      `import { mergeTests } from '@playwright/test';
import { test as a } from '../../lib/fixtures';
import { test as b } from '../../lib/page-fixtures';
const test = mergeTests(a, b);
test('C-E2E-005: g', ${body});
`,
    ],
    [
      "chained",
      `import { test } from '../../lib/chained';
test('C-E2E-006: g', ${body});
`,
    ],
    [
      "default",
      `import test from '../../lib/def';
test('C-E2E-007: g', ${body});
`,
    ],
  ]) {
    const r = run2({ base, change: add(lifted(spec)) });
    assert.equal(r.code, 1, `${shape}\n${r.out}`);
    assert.ok(has(r, "injected session", "x.spec.ts:"), `${shape}\n${r.out}`);
  }
});

test("r3-H2a: helpers reached through a namespace import, a default export or an export * barrel are followed", () => {
  const base = {
    "e2e/lib/jump-default.ts": `import type { Page } from '@playwright/test';
export default async function (page: Page) { await page.goto('/dashboard/skills'); }
`,
    "e2e/lib/barrel.ts": "export * from './jump';\n",
  };
  for (const [shape, imp, call, where] of [
    [
      "namespace",
      "import * as jump from '../../lib/jump';",
      "await jump.openSkills(page);",
      "jump.ts:2",
    ],
    [
      "default",
      "import open from '../../lib/jump-default';",
      "await open(page);",
      "jump-default.ts:2",
    ],
    [
      "barrel",
      "import { openSkills } from '../../lib/barrel';",
      "await openSkills(page);",
      "jump.ts:2",
    ],
  ]) {
    const r = run2({
      base,
      change: add(lifted(`${HEAD}${imp}\n${signed("C-E2E-008", call)}`)),
    });
    assert.ok(has(r, "goto", where), `${shape}\n${r.out}`);
  }
  // A sign-in reached through a namespace import counts.
  const ns = `import { test } from '../../lib/page-fixtures';
import * as door from '../../lib/sign-in';
test('C-E2E-009: g', async ({ page, actor }) => {
  await door.enterThroughLogin(page, actor);
  ${CLICK}
});
`;
  const n = run2({ change: add(lifted(ns)) });
  assert.deepEqual(n.found, [], n.out);
});

test("r3-H2a: a helper declared inside a describe is followed from a touched test", () => {
  const before = `${HEAD}test.describe('d', () => {
  async function open(page) {
    await page.goto('/dashboard/skills');
  }
  ${signed("C-E2E-010", "await open(page);")}});
`;
  const r = run2({
    base: lifted(before),
    change: add(
      lifted(
        before.replace("await open(page);", "await open(page);\n  " + CLICK),
      ),
    ),
  });
  assert.ok(has(r, "goto", "x.spec.ts:5"), r.out);
});

test("r3-H2b: a changed constant holding a path counts as a change where it is used", () => {
  const spec = `import { test } from '../../lib/page-fixtures';
const START = '/auth/jwt/login';
test('C-E2E-011: g', async ({ page }) => {
  await page.goto(START);
  ${CLICK}
});
`;
  const r = run2({
    base: lifted(spec),
    change: add(
      lifted(spec.replace("'/auth/jwt/login'", "'/dashboard/skills'")),
    ),
  });
  assert.ok(has(r, "goto", "x.spec.ts:4"), r.out);
  assert.ok(has(r, "no sign-in through the page", "x.spec.ts:3"), r.out);
  const lib = run2({
    change: add({
      "e2e/lib/sign-in-const.ts": LIB2["e2e/lib/sign-in-const.ts"].replace(
        "'/auth/jwt/login'",
        "'/dashboard/skills'",
      ),
    }),
  });
  only(lib, "goto", "sign-in-const.ts:3");
});

test("r3-H2c: a sign-in goto deleted from a helper is a finding at the helper", () => {
  const r = run2({
    change: add({
      "e2e/lib/sign-in.ts": LIB["e2e/lib/sign-in.ts"].replace(
        "  await page.goto('/auth/jwt/login');\n",
        "",
      ),
    }),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "no sign-in through the page", "sign-in.ts:2");
});

test("r3-H1: a storage state assigned, a destructured addCookies, and options to a function that only sounds like a request", () => {
  for (const [line, rule] of [
    [
      "const o = {}; o.storageState = 'auth.json'; await browser.newContext(o);",
      "injected session",
    ],
    [
      "const { addCookies } = context; await addCookies.call(context, []);",
      "injected session",
    ],
    [
      "await newRequestPage(browser, { extraHTTPHeaders: { 'X-Api-Key': 'k' } });",
      "request faking",
    ],
  ]) {
    const spec = `${HEAD}import { newRequestPage } from '../../lib/fake-req';
test('C-E2E-012: g', async ({ page, actor, browser, context }) => {
  await enterThroughLogin(page, actor);
  ${line}
});
`;
    const r = run2({
      base: {
        "e2e/lib/fake-req.ts": `export async function newRequestPage(browser, opts) {
  return (await browser.newContext(opts)).newPage();
}
`,
      },
      change: add(lifted(spec)),
    });
    assert.ok(has(r, rule, "x.spec.ts:6"), `${line}\n${r.out}`);
  }
});

test("r3-N1: a fixture object's entries that are not functions are still read", () => {
  const spec = `import { test } from '../../lib/mixed';
test('C-E2E-014: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  for (const [shape, entry, extra] of [
    ["an option value", "storageState: 'admin.json'", ""],
    [
      "a call value",
      "context: makeSession()",
      `function makeSession() {
  return async ({ context }, use) => {
    await context.addInitScript(() => localStorage.setItem('accessToken', 't'));
    await use(context);
  };
}
`,
    ],
  ]) {
    const lib = `import { test as base, expect } from '@playwright/test';
${extra}export const test = base.extend({ actor: async ({}, use) => { await use({}); }, ${entry} });
export { expect };
`;
    const r = run2({
      base: { "e2e/lib/mixed.ts": lib },
      change: add(lifted(spec)),
    });
    assert.equal(r.code, 1, `${shape}\n${r.out}`);
    assert.ok(has(r, "injected session"), `${shape}\n${r.out}`);
  }
});

test("r3-N3: one mergeTests branch never hides another branch's injection", () => {
  const base = {
    "e2e/lib/clean-context.ts": `import { test as base, expect } from '@playwright/test';
export const test = base.extend({ context: async ({ browser }, use) => { await use(await browser.newContext()); } });
export { expect };
`,
  };
  for (const order of ["clean, injecting", "injecting, clean"]) {
    const args =
      order === "clean, injecting" ? "clean, injecting" : "injecting, clean";
    const spec = `import { mergeTests } from '@playwright/test';
import { test as clean } from '../../lib/clean-context';
import { test as injecting } from '../../lib/fixtures';
const test = mergeTests(${args});
test('C-E2E-015: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
    const r = run2({ base, change: add(lifted(spec)) });
    assert.ok(has(r, "injected session", "x.spec.ts:5"), `${order}\n${r.out}`);
  }
});

test("r3-H2a: a helper is found in the test's own scope, not by its name anywhere in the file", () => {
  const TRACES = "await page.getByRole('link', { name: 'Traces' }).click();";
  const before = `${HEAD}test.describe('one', () => {
  async function enter(page, actor) {
    await enterThroughLogin(page, actor);
  }
  test('C-E2E-016: g', async ({ page, actor }) => {
    await enter(page, actor);
    ${CLICK}
  });
});
test.describe('two', () => {
  async function enter(page, actor) {
    await page.getByRole('link', { name: 'Home' }).click();
  }
  test('C-E2E-017: g', async ({ page, actor }) => {
    await enter(page, actor);
    ${TRACES}
  });
});
`;
  const r = run2({
    base: lifted(before),
    change: add(lifted(before.replace(TRACES, TRACES + "\n    " + TRACES))),
  });
  only(r, "no sign-in through the page", "x.spec.ts:16");
});

// ---------------------------------------------------------------- the read of 6b8e6a1069

const signedSpec = (from, id) => `import { test } from '${from}';
test('${id}: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;

test("r4-M2: fixtures the browser context reads (storageState, contextOptions, headers, credentials) run and inject", () => {
  for (const [shape, entry, rule] of [
    [
      "storageState fixture",
      "storageState: async ({}, use) => { await use('auth.json'); }",
      "injected session",
    ],
    [
      "worker storageState",
      "storageState: [async ({}, use) => { await use('auth.json'); }, { scope: 'worker' }]",
      "injected session",
    ],
    [
      "contextOptions",
      "contextOptions: async ({}, use) => { await use({ storageState: 'auth.json' }); }",
      "injected session",
    ],
    [
      "extraHTTPHeaders fixture",
      "extraHTTPHeaders: async ({}, use) => { await use({ Authorization: 'x' }); }",
      "request faking",
    ],
    [
      "httpCredentials fixture",
      "httpCredentials: async ({}, use) => { await use({ username: 'u', password: 'p' }); }",
      "injected session",
    ],
  ]) {
    const lib = `import { test as base, expect } from './page-fixtures';
export const test = base.extend({ ${entry} });
export { expect };
`;
    const r = run2({
      base: { "e2e/lib/ctx.ts": lib },
      change: add(lifted(signedSpec("../../lib/ctx", "D-E2E-001"))),
    });
    assert.equal(r.code, 1, `${shape}\n${r.out}`);
    assert.ok(has(r, rule), `${shape}\n${r.out}`);
  }
  // test.use with a storageState function, in the spec.
  const used = `import { test } from '../../lib/page-fixtures';
test.use({ storageState: async ({}, use) => { await use('auth.json'); } });
test('D-E2E-002: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  const u = run2({ change: add(lifted(used)) });
  assert.ok(has(u, "injected session", "x.spec.ts:2"), u.out);
});

test("r4-M3: mergeTests followed by extend keeps both branches", () => {
  const base = {
    "e2e/lib/clean-context.ts": `import { test as base, expect } from '@playwright/test';
export const test = base.extend({ context: async ({ browser }, use) => { await use(await browser.newContext()); } });
export { expect };
`,
    "e2e/lib/merged.ts": `import { mergeTests, expect } from '@playwright/test';
import { test as clean } from './clean-context';
import { test as injecting } from './fixtures';
export const test = mergeTests(clean, injecting).extend({ probe: async ({}, use) => { await use(1); } });
export { expect };
`,
  };
  const r = run2({
    base,
    change: add(lifted(signedSpec("../../lib/merged", "D-E2E-003"))),
  });
  assert.equal(r.code, 1, r.out);
  assert.ok(has(r, "injected session", "x.spec.ts:2"), r.out);
});

test("r4-M4: switching a spec's import to an injecting fixture touches the tests that use it", () => {
  const before = signedSpec("../../lib/page-fixtures", "D-E2E-004");
  const r = run2({
    base: lifted(before),
    change: add(
      lifted(before.replace("../../lib/page-fixtures", "../../lib/fixtures")),
    ),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "injected session", "x.spec.ts:2");
});

test("r5-N1: an import counts as changed only where a binding changed", () => {
  // A name added to an import whose module stays the same leaves the tests that use the old names
  // alone: the spec on lib/fixtures was already there.
  const before = signedSpec("../../lib/fixtures", "D-E2E-007");
  const widened = run2({
    base: lifted(before),
    change: add(
      lifted(
        before.replace(
          "import { test } from",
          "import { test, expect, type Page } from",
        ),
      ),
    ),
  });
  assert.equal(widened.code, 0, widened.out);
  // Switching the module of the same name still touches every test that uses it.
  const plain = signedSpec("../../lib/page-fixtures", "D-E2E-008");
  const switched = run2({
    base: lifted(plain),
    change: add(
      lifted(plain.replace("../../lib/page-fixtures", "../../lib/fixtures")),
    ),
  });
  assert.equal(switched.code, 1, switched.out);
  only(switched, "injected session", "x.spec.ts:2");
});

test("r4-L1: fixture options the check cannot read count as maybe automatic", () => {
  const base = {
    "e2e/lib/redact.ts": `export async function masked(page) {
  await page.locator('p').evaluateAll(() => 1);
}
`,
    "e2e/lib/auto-const.ts": `import { test as base, expect } from './page-fixtures';
import { masked } from './redact';
const AUTO = { auto: true };
export const test = base.extend({ shots: [async ({ page }, use) => { await use(); await masked(page); }, AUTO] });
export { expect };
`,
  };
  const spec = `import { test } from '../../lib/auto-const';
import { enterThroughLogin } from '../../lib/sign-in';
${signed("D-E2E-005", CLICK)}`;
  const r = run2({ base, change: add(lifted(spec)) });
  only(r, "page script", "redact.ts:2");
});

test("r4-L2: a test imported through an export * barrel keeps its fixtures", () => {
  const r = run2({
    base: { "e2e/lib/fx-barrel.ts": "export * from './fixtures';\n" },
    change: add(lifted(signedSpec("../../lib/fx-barrel", "D-E2E-006"))),
  });
  assert.equal(r.code, 1, r.out);
  only(r, "injected session", "x.spec.ts:2");
});

test("r4-L3: commenting out a helper's sign-in goto is a removed sign-in", () => {
  const r = run2({
    change: add({
      "e2e/lib/sign-in.ts": LIB["e2e/lib/sign-in.ts"].replace(
        "  await page.goto('/auth/jwt/login');",
        "  // await page.goto('/auth/jwt/login');",
      ),
    }),
  });
  assert.equal(r.code, 1, r.out);
  assert.ok(has(r, "no sign-in through the page", "sign-in.ts:"), r.out);
});

test("r4-M1: deleting a whole test that signed in is not a removed sign-in", () => {
  const one = (id) => `test('${id}: g', async ({ page }) => {
  await page.goto('/auth/jwt/login');
  ${CLICK}
});
`;
  for (const [shape, before, gone] of [
    [
      "top level",
      `import { test } from '../../lib/page-fixtures';\n${one("D-E2E-007")}${one("D-E2E-008")}`,
      one("D-E2E-008"),
    ],
    [
      "in a describe",
      `import { test } from '../../lib/page-fixtures';\ntest.describe('d', () => {\n${one("D-E2E-009")}${one("D-E2E-010")}});\n`,
      one("D-E2E-010"),
    ],
  ]) {
    const r = run2({
      base: lifted(before),
      change: add(lifted(before.replace(gone, ""))),
    });
    assert.equal(r.code, 0, `${shape}\n${r.out}`);
    assert.deepEqual(r.found, [], `${shape}\n${r.out}`);
  }
});
