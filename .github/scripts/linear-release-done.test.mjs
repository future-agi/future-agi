// Run: node --test .github/scripts/linear-release-done.test.mjs
// Runs the sync (DRY_RUN) as a child process against a fake GitHub and Linear and
// checks it reads a release past the compare API's 250-commit page, and batches its
// PR and ticket lookups.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import test from "node:test";

const here = dirname(new URL(import.meta.url).pathname);

// 260 commits: PR #1..#260 as merge commits, each PR body naming TH-<n>.
// TH-7 is "Ready to Merge" (auto-close), TH-258 "In Review" (nudge, past commit 250),
// TH-259 Done (skip); TH-260 was moved to another team, so only issue(id:) finds it;
// TH-261 (named only in the release body) doesn't exist in Linear.
const FAKE = `
import { appendFileSync } from "node:fs";
const log = (c) => appendFileSync(process.env.CALL_LOG, JSON.stringify(c) + "\\n");
const TOTAL = 260;
const reply = (body) => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) });
const states = { nodes: [{ id: "s-done", name: "Done", type: "completed" }] };
const issue = (n) => {
  const st = n === 7 ? ["Ready to Merge", "started"] : n === 259 ? ["Done", "completed"] : ["In Review", "started"];
  return { id: "i" + n, identifier: "TH-" + n, title: "t" + n, url: "u" + n, state: { id: "x", name: st[0], type: st[1] }, assignee: null, team: { key: "TH", states } };
};
globalThis.fetch = async (url, init = {}) => {
  const u = new URL(String(url));
  if (u.host === "api.linear.app") {
    const { variables } = JSON.parse(init.body);
    if (variables.id) {
      // single lookup by identifier: TH-260 was moved to another team (now OPS-5)
      log({ api: "linear-single", id: variables.id });
      const moved = variables.id === "TH-260" ? { ...issue(260), identifier: "OPS-5", team: { key: "OPS", states } } : null;
      return reply(moved ? { data: { issue: moved } } : { errors: [{ message: "Entity not found: Issue", extensions: { code: "INPUT_ERROR" } }] });
    }
    log({ api: "linear", numbers: variables.numbers?.length ?? 0 });
    return reply({ data: { issues: { nodes: (variables.numbers ?? []).filter((n) => n < 260).map(issue) } } });
  }
  if (u.pathname === "/graphql") {
    const q = JSON.parse(init.body).query;
    const nums = [...q.matchAll(/pullRequest\\(number: (\\d+)\\)/g)].map((m) => Number(m[1]));
    log({ api: "gh-graphql", prs: nums.length });
    const repository = Object.fromEntries(nums.map((n) => ["p" + n, { title: "feat: change " + n, body: "Closes TH-" + n }]));
    return reply({ data: { repository } });
  }
  log({ api: "gh-rest", path: u.pathname, page: u.searchParams.get("page") });
  if (u.pathname.endsWith("/tags")) return reply([{ name: "v1.60.0" }, { name: "v1.59.1" }]);
  if (u.pathname.includes("/releases/tags/")) return reply({ body: "Also TH-261." });
  if (u.pathname.includes("/compare/")) {
    const page = Number(u.searchParams.get("page") || 1), per = Number(u.searchParams.get("per_page") || 250);
    if (!u.searchParams.get("page")) return reply({ total_commits: TOTAL, commits: Array.from({ length: 250 }, (_, i) => ({ sha: "s" + i, commit: { message: "Merge pull request #" + (i + 1) + " from x/y" } })) });
    const from = (page - 1) * per, to = Math.min(from + per, TOTAL);
    const commits = Array.from({ length: Math.max(0, to - from) }, (_, i) => ({ sha: "s" + (from + i), commit: { message: "Merge pull request #" + (from + i + 1) + " from x/y" } }));
    return reply({ total_commits: TOTAL, commits });
  }
  throw new Error("unexpected fetch " + url);
};
`;

function runSync() {
  const dir = mkdtempSync(join(tmpdir(), "lrd-"));
  const fake = join(dir, "fake.mjs");
  const callLog = join(dir, "calls.jsonl");
  writeFileSync(fake, FAKE);
  writeFileSync(callLog, "");
  const r = spawnSync(process.execPath, ["--import", fake, resolve(here, "linear-release-done.mjs")], {
    encoding: "utf8",
    env: { ...process.env, CALL_LOG: callLog, DRY_RUN: "true", LINEAR_API_KEY: "k", GITHUB_TOKEN: "t", GITHUB_REPOSITORY: "future-agi/future-agi", VERSION: "v1.60.0", RELEASE_URL: "https://example/r" },
  });
  const calls = readFileSync(callLog, "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l));
  rmSync(dir, { recursive: true, force: true });
  return { code: r.status, out: r.stdout + r.stderr, calls };
}

test("reads every commit past the 250-commit compare page", () => {
  const { code, out, calls } = runSync();
  assert.equal(code, 0, out);
  assert.match(out, /260 PR\(s\) since v1\.59\.1/);
  assert.equal(calls.filter((c) => c.api === "gh-rest" && c.path.includes("/compare/")).length, 3, "3 pages of 100");
  assert.match(out, /TH-258: in "In Review" — flagged for #tech/, "a ticket past commit 250 is seen");
});

test("acts on each ticket by state, finds a moved ticket, and lists an id Linear lacks", () => {
  const { out, calls } = runSync();
  assert.match(out, /\[dry\] TH-7: Ready to Merge → Done/);
  assert.match(out, /TH-259: in "Done" — skipped/);
  assert.match(out, /OPS-5: in "In Review" — flagged for #tech/, "a moved ticket is found by its old id");
  assert.match(out, /TH-261: not found in Linear/);
  assert.deepEqual(calls.filter((c) => c.api === "linear-single").map((c) => c.id).sort(), ["TH-260", "TH-261"], "only the batch misses are looked up one by one");
});

test("batches PR text and ticket lookups", () => {
  const { calls } = runSync();
  const gql = calls.filter((c) => c.api === "gh-graphql");
  const lin = calls.filter((c) => c.api === "linear");
  assert.deepEqual(gql.map((c) => c.prs), [50, 50, 50, 50, 50, 10]);
  assert.deepEqual(lin.map((c) => c.numbers), [50, 50, 50, 50, 50, 11]);
  assert.equal(calls.filter((c) => c.api === "gh-rest" && c.path.includes("/pulls/")).length, 0, "no per-PR REST calls");
});
