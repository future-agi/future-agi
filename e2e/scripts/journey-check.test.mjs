import { test } from "node:test";
import assert from "node:assert/strict";
import { scan, testBlocks, changedLines } from "./journey-check.mjs";

const SIGN_IN = "await page.goto('/auth/jwt/login');";
// One test, signed in through the page, with `body` after the sign-in.
const flow = (body) =>
  `test('X-E2E-001: a goal', async ({ page }) => {\n  ${SIGN_IN}\n  ${body}\n});`;
const rules = (text, changed) =>
  scan(text, "", changed).findings.map((f) => f.rule);

test("the sign-in page is the only front door", () => {
  assert.deepEqual(rules(flow("await page.getByRole('link').click();")), []);
  assert.deepEqual(rules(flow("await page.goto('/dashboard');")), ["goto"]);
  assert.deepEqual(rules(flow("await page.goto('/');")), ["goto"]);
  assert.deepEqual(rules(flow("await page.goto('/dashboard/skills');")), [
    "goto",
  ]);
  assert.deepEqual(
    rules(flow("await page.goto(`/dashboard/observe/${id}/llm-tracing`);")),
    ["goto"],
  );
  assert.deepEqual(rules(flow("await page.goto(POLICIES_ROUTE);")), ["goto"]);
  assert.deepEqual(
    rules(flow("await page.goto('http://localhost:3031/dashboard/skills');")),
    ["goto"],
  );
});

test("a browser test that never signs in through the page is a finding", () => {
  const injected =
    "test('X-E2E-002: g', async ({ page }) => {\n  await page.getByRole('link').click();\n});";
  assert.deepEqual(rules(injected), ["no sign-in through the page"]);
  const helper =
    "test('X-E2E-003: g', async ({ page, actor }) => {\n  await signInThroughPage(page, actor);\n});";
  assert.deepEqual(rules(helper), []);
  const browserless =
    "test('X-E2E-004: g', async ({ actor }) => {\n  await actor.api.get('/x');\n});";
  assert.deepEqual(rules(browserless), []);
});

test("script in the page and faked requests are found", () => {
  assert.deepEqual(rules(flow("await page.evaluate(() => 1);")), [
    "page script",
  ]);
  assert.deepEqual(rules(flow("await context.addInitScript(fn, seed);")), [
    "page script",
  ]);
  assert.deepEqual(rules(flow("await el.dispatchEvent('click');")), [
    "page script",
  ]);
  assert.deepEqual(
    rules(flow("await page.route('**/api/x', r => r.fulfill({}));")),
    ["request faking"],
  );
});

test("a journey marker on the line or the line above allows it, and is reported", () => {
  const same = scan(
    flow(
      "await page.goto(link); // journey: the invite link from the email sink",
    ),
  );
  assert.equal(same.findings.length, 0);
  assert.equal(same.allowed.length, 1);
  const above = scan(
    flow(
      "// journey: read-only layout measurement\n  await page.evaluate(() => 1);",
    ),
  );
  assert.equal(above.findings.length, 0);
  assert.equal(above.allowed.length, 1);
  assert.deepEqual(
    rules(flow("// journey:\n  await page.evaluate(() => 1);")),
    ["page script"],
  );
  assert.deepEqual(rules(flow("await page.evaluate(() => 1); // journey:")), [
    "page script",
  ]);
});

test("commented-out code and user actions are not findings", () => {
  assert.deepEqual(rules(flow("// await page.goto('/dashboard/skills');")), []);
  assert.deepEqual(
    rules(flow("await page.reload(); await page.goBack();")),
    [],
  );
});

const TWO = [
  "test.beforeEach(async ({ page }) => { await page.goto('/dashboard'); });", // 1
  "test('X-E2E-010: old', async ({ page }) => {", // 2
  "  await page.goto('/dashboard/skills');", // 3
  "  await page.getByText('a').click();", // 4
  "});", // 5
  "test('X-E2E-011: touched', async ({ page }) => {", // 6
  "  await page.goto('/auth/jwt/login');", // 7
  "  await page.getByText('a ) and } inside a string').click();", // 8
  "});", // 9
];

test("test blocks are found with their line ranges", () => {
  assert.deepEqual(
    testBlocks(TWO.join("\n")).map((b) => [b.start, b.end]),
    [
      [2, 5],
      [6, 9],
    ],
  );
});

test("in a changed file only touched tests and changed lines are checked", () => {
  const text = TWO.join("\n");
  assert.deepEqual(rules(text, new Set([8])), []);
  assert.deepEqual(rules(text, new Set([4])), [
    "goto",
    "no sign-in through the page",
  ]);
  assert.deepEqual(rules(text, new Set([1])), ["goto"]);
  assert.deepEqual(rules(text, null).sort(), [
    "goto",
    "goto",
    "no sign-in through the page",
  ]);
});

test("changed lines come from the new side of a zero-context diff", () => {
  const diff = [
    "diff --git a/x b/x",
    "@@ -3,0 +4,2 @@",
    "+a",
    "+b",
    "@@ -10 +12 @@",
    "-c",
    "+d",
    "@@ -20,2 +21,0 @@",
  ].join("\n");
  assert.deepEqual(
    [...changedLines(diff)].sort((a, b) => a - b),
    [4, 5, 12, 21],
  );
});
