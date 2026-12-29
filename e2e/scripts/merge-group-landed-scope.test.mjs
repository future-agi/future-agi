import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parse } from "yaml";

// Collector CI selects merge-group jobs from what the group lands. Update CI
// does not run in merge groups: it is not a required check, so a group run
// would gate nothing.
const load = (file) =>
  parse(
    readFileSync(
      new URL(`../../.github/workflows/${file}`, import.meta.url),
      "utf8",
    ),
  );
const update = load("update-ci.yml");
const collector = load("fi-collector-ci.yml");
const step = (job, id) => job.steps.find((s) => s.id === id);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const collectorJobs = [
  "collector",
  "integration",
  "otlp-benchmark-smoke",
  "replicated",
  "compose",
];

test("Collector CI resolves the landed base before selecting merge-group jobs", () => {
  for (const [name, job] of [["fi-collector-ci", collector.jobs.changes]]) {
    const landed = step(job, "landed");
    assert.ok(landed?.with?.script, name);
    assert.equal(landed.uses, "actions/github-script@v7", name);
    assert.equal(landed.with.retries, 3, name);
    assert.equal(landed.with["result-encoding"], "string", name);
    // A failure or timeout leaves the base empty, and the selection then runs everything.
    assert.equal(landed["continue-on-error"], true, name);
    assert.equal(landed["timeout-minutes"], 3, name);
    assert.ok(
      job.steps.indexOf(landed) < job.steps.indexOf(step(job, "filter")),
      name,
    );
  }
  // Update CI: no merge_group trigger, so no landed-base step either.
  assert.ok(!Object.keys(update.on).includes("merge_group"));
  assert.equal(step(update.jobs.changes, "landed"), undefined);
  assert.equal(
    update.jobs.changes.outputs.ordinary,
    "${{ steps.filter.outputs.ordinary_update }}",
  );
  // Collector CI: the selection runs on merge groups only, and only when switched
  // on; every job waits for it and runs unless it succeeded and reported
  // collector=false.
  assert.equal(
    collector.jobs.changes.if,
    "github.event_name == 'merge_group' && vars.MERGE_GROUP_SCOPE == 'on'",
  );
  assert.deepEqual(collector.jobs.changes.permissions, { contents: "read" });
  assert.equal(
    step(collector.jobs.changes, "filter").env.BASE_SHA,
    "${{ steps.landed.outputs.result }}",
  );
  assert.equal(
    collector.jobs.changes.outputs.collector,
    "${{ steps.filter.outputs.collector }}",
  );
  assert.deepEqual(Object.keys(collector.jobs), ["changes", ...collectorJobs]);
  const scope =
    "!cancelled() && (needs.changes.result != 'success' || needs.changes.outputs.collector != 'false')";
  // A draft's run skips the heavy jobs too (scripts/draft-skip.test.mjs);
  // compose runs on drafts, so it carries no draft term.
  const notDraft =
    " && (github.event_name != 'pull_request' || !github.event.pull_request.draft)";
  for (const name of collectorJobs) {
    assert.equal(collector.jobs[name].needs, "changes", name);
    assert.equal(
      collector.jobs[name].if,
      `\${{ ${scope}${name === "compose" ? "" : notDraft} }}`,
      name,
    );
  }
  // Collector merge groups are keyed per commit and never cancelled; only a pull
  // request push cancels its own run (scripts/merge-group-supersede.test.mjs).
  assert.equal(
    collector.concurrency["cancel-in-progress"],
    "${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' && github.run_attempt == '1' }}",
  );
  assert.equal(
    update.concurrency["cancel-in-progress"],
    "${{ github.event_name == 'pull_request' }}",
  );
  // A change to either workflow, or to what the collector input guard below
  // reads, starts this self-test.
  const harness = load("e2e-harness-selftest.yml");
  for (const { paths } of [harness.on.pull_request, harness.on.push]) {
    for (const file of [
      ".github/workflows/update-ci.yml",
      ".github/workflows/fi-collector-ci.yml",
      "fi-collector/**/*_test.go",
      "fi-collector/benchmark/ci-compose.yml",
      "fi-collector/test/observed-catalog/*.yml",
    ]) {
      assert.ok(paths.includes(file), file);
    }
  }
});

test("the landed base is the merge base of the queue target and the group head", async () => {
  const repo = { owner: "org", repo: "repo" };
  const github = (mergeBase = "landed-sha") => ({
    async request(route, params) {
      assert.equal(route, "GET /repos/{owner}/{repo}/compare/{basehead}");
      assert.deepEqual(
        [params.owner, params.repo, params.basehead],
        ["org", "repo", "dev...group-head"],
      );
      return {
        data: mergeBase ? { merge_base_commit: { sha: mergeBase } } : {},
      };
    },
  });
  const ctx = (base_ref) => ({
    repo,
    payload: {
      merge_group: {
        head_sha: "group-head",
        base_sha: "entry-ahead",
        base_ref,
      },
    },
  });
  for (const workflow of [collector]) {
    const run = AsyncFunction(
      "github",
      "context",
      step(workflow.jobs.changes, "landed").with.script,
    );
    assert.equal(await run(github(), ctx("refs/heads/dev")), "landed-sha");
    await assert.rejects(
      run(github(null), ctx("refs/heads/dev")),
      /Cannot resolve landed base/,
    );
    await assert.rejects(
      run(github("group-head"), ctx("refs/heads/dev")),
      /Empty merge group/,
    );
    for (const ref of ["dev", "refs/tags/dev", "refs/heads/"]) {
      await assert.rejects(
        run(github(), ctx(ref)),
        /Invalid merge group target ref/,
      );
    }
  }
});

test("a merge group runs the collector jobs for what it lands, and all of them when unsure", (t) => {
  const filter = step(collector.jobs.changes, "filter");
  const listed = [...filter.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(
    (match) => match[1],
  );
  assert.deepEqual(collector.on.pull_request.paths, collector.on.push.paths);
  assert.deepEqual(listed, [...collector.on.push.paths, ".github/**"]);
  // The collector bills from a byte copy of the gateway's price schedule and
  // tests that it still matches, so a change to the gateway's file must start
  // the collector's CI in all three places.
  const schedule = "agentcc-gateway/internal/modeldb/price_schedule.json";
  for (const [where, paths] of [
    ["pull_request.paths", collector.on.pull_request.paths],
    ["push.paths", collector.on.push.paths],
    ["the merge-group path list", listed],
  ]) {
    assert.ok(paths.includes(schedule), `${where} lacks ${schedule}`);
  }

  const dir = mkdtempSync(path.join(tmpdir(), "collector-queue-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const origin = path.join(dir, "origin");
  const checkout = path.join(dir, "candidate");
  const output = path.join(dir, "outputs");
  mkdirSync(origin);
  const git = (...args) =>
    execFileSync("git", ["-C", origin, ...args], { encoding: "utf8" }).trim();
  function commit(name) {
    mkdirSync(path.dirname(path.join(origin, name)), { recursive: true });
    writeFileSync(path.join(origin, name), name);
    git("add", "--", name);
    git(
      "-c",
      "user.name=Fixture",
      "-c",
      "user.email=fixture@example.invalid",
      "-c",
      "commit.gpgSign=false",
      "commit",
      "-qm",
      name,
    );
    return git("rev-parse", "HEAD");
  }
  git("init", "-q");
  // Oldest first; each later commit is a later queue entry.
  const root = commit("README.md");
  const go = commit("fi-collector/main.go");
  const workflowChange = commit(".github/workflows/e2e-ci.yml");
  const backend = commit("futureagi/accounts/views/user.py");
  const head = commit("frontend/src/app.jsx");
  execFileSync("git", [
    "clone",
    "--quiet",
    "--depth=1",
    `file://${origin}`,
    checkout,
  ]);
  function select(base, env = {}) {
    writeFileSync(output, "");
    // The runner's default shell.
    const result = spawnSync(
      "bash",
      ["--noprofile", "--norc", "-eo", "pipefail", "-c", filter.run],
      {
        cwd: checkout,
        encoding: "utf8",
        env: {
          ...process.env,
          BASE_SHA: base,
          HEAD_SHA: head,
          GITHUB_SHA: head,
          GITHUB_OUTPUT: output,
          ...env,
        },
      },
    );
    assert.equal(result.status, 0, result.stderr);
    return readFileSync(output, "utf8").trim();
  }
  // Landed at `backend`: the group lands frontend only.
  assert.equal(select(backend), "collector=false");
  // Landed at `workflowChange`: backend and frontend only.
  assert.equal(select(workflowChange), "collector=false");
  // Landed at `go`: a workflow under .github/ lands too.
  assert.equal(select(go), "collector=true");
  // Landed at `root`: a collector source lands too.
  assert.equal(select(root), "collector=true");
  // Unknown impact runs every job: no base, an unreadable one, a wrong head.
  for (const base of ["", "HEAD", "0".repeat(40), "a".repeat(40)]) {
    assert.equal(select(base), "collector=true", base);
  }
  assert.equal(select(backend, { GITHUB_SHA: backend }), "collector=true");
});

// A filter pattern as git --glob-pathspecs reads it: * stays within a directory.
function globRegExp(pattern) {
  const body = pattern
    .split(/(\/\*\*$|\*\*\/|\*|\?)/)
    .map((part) => {
      if (part === "/**") return "/.*";
      if (part === "**/") return "(?:.*/)?";
      if (part === "*") return "[^/]*";
      if (part === "?") return "[^/]";
      return part.replace(/[.+^$|()[\]{}\\]/g, "\\$&");
    })
    .join("");
  return new RegExp(`^${body}$`);
}

test("the collector path lists cover every file outside fi-collector/ that its Go tests and compose files read", () => {
  const root = fileURLToPath(new URL("../../", import.meta.url));
  const filter = step(collector.jobs.changes, "filter");
  const patterns = [...filter.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(
    (match) => globRegExp(match[1]),
  );
  const covered = (file) => patterns.some((pattern) => pattern.test(file));
  const outside = (file) =>
    file !== "fi-collector" && !file.startsWith("fi-collector/");
  // Repository path (a trailing / marks a directory) -> the file that reads it.
  const inputs = new Map();
  const add = (file, source) => {
    if (outside(file) && !inputs.has(file)) inputs.set(file, source);
  };
  // Positive controls for the matcher.
  assert.ok(covered("fi-collector/pkg/auth/x.go"));
  assert.ok(covered("docker-compose.standalone.yml"));
  assert.ok(!covered("docker-compose/x.yml"));
  assert.ok(!covered("futureagi/tracer/utils/other.py"));

  // Go tests run from their package directory and read the repository with
  // ../ paths, either as one literal or through filepath.Join.
  const walk = (dir) =>
    readdirSync(path.join(root, dir), { withFileTypes: true }).flatMap(
      (entry) => {
        const child = `${dir}/${entry.name}`;
        return entry.isDirectory()
          ? walk(child)
          : entry.isFile()
            ? [child]
            : [];
      },
    );
  // Joins with a computed tail, keyed by test file and the literal head: the
  // files they read. A new one outside fi-collector/ must be listed here.
  const computed = new Map([
    [
      "fi-collector/pkg/server/observed_integration_test.go futureagi/tracer/services/clickhouse/v2",
      [
        "futureagi/tracer/services/clickhouse/v2/schema/002_spans_v2.sql",
        "futureagi/tracer/services/clickhouse/v2/schema/040_trajectory_items.sql",
        "futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql",
      ],
    ],
    // trajectorycontract.FixtureDir.
    [
      "fi-collector/pkg/trajectory/contract_fixtures_test.go .",
      ["futureagi/tracer/tests/fixtures/trajectory_contract/"],
    ],
  ]);
  const unlisted = [];
  const tests = walk("fi-collector").filter((file) =>
    file.endsWith("_test.go"),
  );
  assert.ok(tests.length > 50, `${tests.length} Go test files`);
  for (const file of tests) {
    const dir = path.posix.dirname(file);
    const text = readFileSync(path.join(root, file), "utf8");
    for (const [, literal] of text.matchAll(/"((?:\.\.\/)+[^"]*)"/g))
      add(path.posix.join(dir, literal), file);
    for (const match of text.matchAll(
      /filepath\.Join\(((?:\s*"[^"]*"\s*,?)+)/g,
    )) {
      const parts = [...match[1].matchAll(/"([^"]*)"/g)].map((part) => part[1]);
      const target = path.posix.join(dir, ...parts);
      if (
        text
          .slice(match.index + match[0].length)
          .trimStart()
          .startsWith(")")
      ) {
        add(target, file);
      } else if (outside(target)) {
        const files = computed.get(`${file} ${target}`);
        if (files) for (const input of files) add(input, file);
        else unlisted.push(`${file} ${target}`);
      }
    }
  }
  assert.deepEqual(
    unlisted,
    [],
    "list the files these computed reads resolve to",
  );

  // Relative bind mounts in every compose file the workflow starts.
  const workflowText = readFileSync(
    path.join(root, ".github/workflows/fi-collector-ci.yml"),
    "utf8",
  );
  const composeFiles = [
    ...new Set(
      [...workflowText.matchAll(/-f (fi-collector\/[\w./-]+\.ya?ml)/g)].map(
        (match) => match[1],
      ),
    ),
  ];
  assert.ok(
    composeFiles.includes("fi-collector/benchmark/ci-compose.yml"),
    composeFiles.join(" "),
  );
  assert.ok(
    composeFiles.includes("fi-collector/test/observed-catalog/replicated.yml"),
    composeFiles.join(" "),
  );
  // Every volumes list anywhere in the file, x- anchors included.
  const sources = (node) => {
    if (Array.isArray(node)) return node.flatMap(sources);
    if (!node || typeof node !== "object") return [];
    return Object.entries(node).flatMap(([key, value]) =>
      key === "volumes" && Array.isArray(value)
        ? value.map((volume) =>
            typeof volume === "string" ? volume.split(":")[0] : volume?.source,
          )
        : sources(value),
    );
  };
  for (const file of composeFiles) {
    const dir = path.posix.dirname(file);
    for (const source of sources(
      parse(readFileSync(path.join(root, file), "utf8")),
    )) {
      if (typeof source === "string" && source.startsWith("."))
        add(path.posix.join(dir, source), file);
    }
  }

  // Positive controls: one input of each kind.
  assert.ok(inputs.has("futureagi/tracer/utils/helper.py"));
  assert.ok(inputs.has("futureagi/.ci/clickhouse-storage-policy.xml"));
  assert.ok(inputs.has("futureagi/tracer/utils/normalization/"));
  assert.ok(
    inputs.has(
      "futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql",
    ),
  );
  assert.ok(inputs.has("deploy/clickhouse/config.d/zz-access-control.xml"));
  for (const [file, source] of inputs) {
    // A directory is covered when a file inside it is.
    const probe = file.endsWith("/") ? `${file}x` : file;
    assert.ok(
      covered(probe),
      `${file} (read by ${source}) is not on the collector path lists`,
    );
  }
});
