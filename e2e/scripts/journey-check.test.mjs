// journey-check, driven as the CLI on throwaway git repositories: a base commit, then the change
// under test (committed, staged or left untracked), then `journey-check --base <base>`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  mkdtempSync,
  mkdirSync,
  writeFileSync,
  rmSync,
  renameSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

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

// base: files of the base commit (LIB is always there). change: makes the change in the root;
// commit: "commit" (default), "stage", or "none" (left untracked).
function run({ base = {}, change, commit = "commit", gitConfig = [] }) {
  const root = mkdtempSync(path.join(tmpdir(), "journey-"));
  try {
    git(root, "init", "-q", "-b", "dev");
    git(root, "config", "user.email", "t@example.com");
    git(root, "config", "user.name", "t");
    for (const [k, v] of gitConfig) git(root, "config", k, v);
    write(root, { ...LIB, ...base });
    git(root, "add", "-A");
    git(root, "commit", "-q", "-m", "base");
    const baseSha = git(root, "rev-parse", "HEAD");
    change(root);
    if (commit !== "none") git(root, "add", "-A");
    if (commit === "commit") git(root, "commit", "-q", "-m", "change");
    const r = spawnSync(process.execPath, [SCRIPT, "--base", baseSha], {
      cwd: root,
      encoding: "utf8",
    });
    const lines = r.stdout.split("\n");
    return {
      code: r.status,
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
