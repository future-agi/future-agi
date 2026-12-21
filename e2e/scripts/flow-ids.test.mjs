import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  FLOW_ID_PATTERN,
  annotationIds,
  duplicateFlowIds,
  flowIdsAndAreas,
  readFlowSpecFiles,
} from "./flow-ids.mjs";

test("reads flow ids and areas from annotation literals", () => {
  const text = `test('OBS-E2E-001: x', { annotation: flowAnnotation({ id: 'OBS-E2E-001', area: "observe" }) });`;
  assert.deepEqual(flowIdsAndAreas([text]), {
    ids: ["OBS-E2E-001"],
    areas: ["observe"],
  });
});

test("reads ids from a table that builds several flows", () => {
  const text = `for (const [entry, id] of [['dataset', 'DATA-E2E-003'], ['experiment', 'DATA-E2E-004']] as const) {}`;
  assert.deepEqual(flowIdsAndAreas([text]).ids, [
    "DATA-E2E-003",
    "DATA-E2E-004",
  ]);
});

test("ignores an id mentioned in prose or a comment", () => {
  assert.deepEqual(
    flowIdsAndAreas(["// same setup as OBS-E2E-007, see its spec"]).ids,
    [],
  );
});

test("reads suffixed, DSX-WALK, and dotted journey leg ids in literals and annotations", () => {
  const ids = [
    "AUTH-E2E-022b",
    "DSX-WALK-COLLAB-02",
    "DSX-WALK-IN-01",
    "JRN-E2E-000.L11",
    "JRN-E2E-003.L1-legacy",
    "JRN-E2E-004.L1.baseline",
    "JRN-E2E-017.L-A",
  ];
  const spec = ids
    .map((id) => `test('${id}: x', { annotation: flowAnnotation({ id: '${id}', area: "journeys" }) });`)
    .join("\n");
  assert.deepEqual(flowIdsAndAreas([spec]).ids, [...ids].sort());
  assert.deepEqual(annotationIds(spec), ids);
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/a.spec.ts", spec],
      ["flows/b.spec.ts", annotated("DSX-WALK-COLLAB-02")],
    ]),
    [["DSX-WALK-COLLAB-02", ["flows/a.spec.ts", "flows/b.spec.ts"]]],
  );
});

const annotated = (id) =>
  `test('${id}: x', { annotation: flowAnnotation({ id: '${id}', area: "simulate" }) });`;

test("two spec files claiming one flow id are a duplicate", () => {
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/simulate/agent-connections-tab.spec.ts", annotated("SIM-E2E-068")],
      ["flows/simulate/run-all-but-unticked.spec.ts", annotated("SIM-E2E-068")],
      ["flows/simulate/public-benchmarks.spec.ts", annotated("SIM-E2E-067")],
    ]),
    [
      [
        "SIM-E2E-068",
        [
          "flows/simulate/agent-connections-tab.spec.ts",
          "flows/simulate/run-all-but-unticked.spec.ts",
        ],
      ],
    ],
  );
});

test("only a flowAnnotation call claims an id; mentions, tables and other objects do not", () => {
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/a.spec.ts", `${annotated("OBS-E2E-001")}\n// id: 'OBS-E2E-001' again`],
      ["flows/b.spec.ts", `const same = ['OBS-E2E-001'];\n${annotated("OBS-E2E-002")}`],
      ["flows/c.spec.ts", `for (const [entry, id] of [['dataset', 'DATA-E2E-003']]) {}`],
      // A table row that builds a flow, and a reference to another flow.
      ["flows/d.spec.ts", `for (const surface of [{ id: 'OBS-E2E-001', noun: 'trace' }]) {}`],
      ["flows/e.spec.ts", `report.prerequisite_flow = { id: 'OBS-E2E-002', available: 39 };`],
    ]),
    [],
  );
});

test("only the top-level id of the annotation object claims; strings, comments, regexes and nested objects do not", () => {
  // The real id comes after every decoy and after a stray bracket in a comment,
  // two strings, a template and a regex. Every stray bracket opens, so none can
  // cancel another: a reader that counts any one of them, or reads an id in a
  // string or comment, gets it wrong.
  const spec = `const ACK = /^I've checked the (changes|files)$/;
  test('x', { annotation: flowAnnotation({
    // id: 'OBS-E2E-900', and a stray ( bracket
    note: "id: 'OBS-E2E-901' [", extra: { id: 'OBS-E2E-902' }, steps: ['open (the dialog', "don't"],
    hint: \`id: 'OBS-E2E-904' { \${count}\`, match: /\\(/,
    id: 'OBS-E2E-010', area: "observe",
  }) });
  // annotation: flowAnnotation({ id: 'OBS-E2E-903' })
  const later = { id: 'OBS-E2E-011' };`;
  assert.deepEqual(annotationIds(spec), ["OBS-E2E-010"]);
  assert.deepEqual(
    duplicateFlowIds([
      ["flows/a.spec.ts", spec],
      ["flows/b.spec.ts", annotated("OBS-E2E-010")],
      ...["OBS-E2E-900", "OBS-E2E-901", "OBS-E2E-902", "OBS-E2E-903", "OBS-E2E-904", "OBS-E2E-011"].map(
        (id, i) => [`flows/decoy-${i}.spec.ts`, annotated(id)],
      ),
    ]),
    [["OBS-E2E-010", ["flows/a.spec.ts", "flows/b.spec.ts"]]],
  );
});

test("a template nested in a ${...} is masked on its own, even with an odd quote in it", () => {
  // Read as one template up to the next backtick, the quote in it's would open
  // a string and blank the flowAnnotation call below.
  const spec = [
    'const label = `${done ? `it\'s ${count} done` : "open"}`;',
    // An object inside ${...}: its } must not end the substitution early.
    "const tag = `${fmt({ n: count }, `it's`)} done`;",
    "test('x', { annotation: flowAnnotation({",
    "  hint: `{ ${kind} [`, title: `${ready ? `id: 'OBS-E2E-905'` : `later`}`,",
    "  id: 'OBS-E2E-021', area: \"observe\",",
    "}) });",
  ].join("\n");
  assert.deepEqual(annotationIds(spec), ["OBS-E2E-021"]);
});

test("a slash after a postfix ++ or -- divides, and after a lone + or - opens a regex", () => {
  // Misread, the slash pair would blank the quote that opens 'a/b', or the
  // quote in don't would open a string, and either one hides the call below.
  for (const [line, id] of [
    ["const half = steps++ / 2, path = 'a/b';", "OBS-E2E-022"],
    ["const half = steps-- / 2, path = 'a/b';", "OBS-E2E-023"],
    ["const size = total + /don't/.source.length;", "OBS-E2E-024"],
    ["const size = total - /don't/.source.length;", "OBS-E2E-025"],
  ])
    assert.deepEqual(annotationIds(`${line}\n${annotated(id)}`), [id], line);
});

test("the --duplicates mode exits 1 on a clash and 0 without one", () => {
  const script = fileURLToPath(new URL("./flow-ids.mjs", import.meta.url));
  const root = mkdtempSync(path.join(os.tmpdir(), "flow-ids-"));
  try {
    mkdirSync(path.join(root, "flows/simulate"), { recursive: true });
    const spec = (name, id) =>
      writeFileSync(path.join(root, "flows/simulate", name), annotated(id));
    spec("one.spec.ts", "SIM-E2E-068");
    spec("two.spec.ts", "SIM-E2E-069");
    const run = () =>
      execFileSync(process.execPath, [script, "--duplicates", root], {
        encoding: "utf8",
      });
    assert.match(run(), /one spec file/);
    spec("two.spec.ts", "SIM-E2E-068");
    assert.throws(run, (err) => {
      assert.equal(err.status, 1);
      assert.match(
        err.stdout,
        /SIM-E2E-068 is claimed by flows\/simulate\/one\.spec\.ts and flows\/simulate\/two\.spec\.ts/,
      );
      return true;
    });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("no two specs in this tree claim one flow id", () => {
  // The fixture tests above are the red control; this is the green one, over
  // the real specs, so the planning-job check cannot fail every run once live.
  const script = fileURLToPath(new URL("./flow-ids.mjs", import.meta.url));
  const e2e = fileURLToPath(new URL("..", import.meta.url));
  const out = execFileSync(process.execPath, [script, "--duplicates", e2e], {
    encoding: "utf8",
  });
  assert.match(out, /Every flow id is claimed by one spec file\./);
  // An independent count from the raw text: every flowAnnotation({ id: '...'
  // call with the id written first, on a line with no slash or backtick before
  // it that does not start like a block-comment line (" * "), so a call quoted
  // in a comment or in template text is not counted. The reader must claim
  // each one, so a masking slip that drops a claim fails here instead of
  // passing as no clash.
  const direct = new RegExp(
    `^(?![ \\t]*\\*)[^\\n/\`]*\\bflowAnnotation\\(\\{\\s*id:\\s*['"](${FLOW_ID_PATTERN.source})['"]`,
    "gm",
  );
  let counted = 0;
  for (const [file, text] of readFlowSpecFiles(e2e)) {
    const claimed = annotationIds(text);
    const ids = [...text.matchAll(direct)].map((m) => m[1]);
    counted += ids.length;
    assert.deepEqual(ids.filter((id) => !claimed.includes(id)), [], file);
  }
  assert.ok(counted > 0, "the independent count read no flowAnnotation calls");
});

test("the planning job runs the base commit's reader over the candidate's specs as text", () => {
  // The same trust shape as the migration check before it (see
  // futureagi/.ci/test_migration_leaves.py): nothing of the candidate runs.
  const ci = readFileSync(
    new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
    "utf8",
  );
  const changes = ci.slice(ci.indexOf("\n  changes:\n"), ci.indexOf("\n  skill-packages:\n"));
  const at = changes.indexOf("      - name: One spec per flow id\n");
  assert.ok(at > changes.indexOf("      - name: One latest migration per app\n"));
  assert.ok(at < changes.indexOf("      - name: Plan from the event base"));
  const step = changes.slice(at, changes.indexOf("\n      - ", at + 1));
  assert.match(step, /BASE_SHA: \$\{\{ github\.event\.merge_group\.base_sha \}\}\n/);
  assert.ok(step.includes("policy=${BASE_SHA:-$GITHUB_SHA}\n"));
  assert.ok(
    step.includes(
      "if [[ $GITHUB_EVENT_NAME == pull_request ]]; then\n" +
        "            policy=$(git rev-parse --verify --quiet 'HEAD^1^{commit}') || policy=\n",
    ),
  );
  assert.ok(!step.includes("pull_request.base.sha"));
  assert.ok(!step.includes("policy=HEAD"));
  assert.ok(step.includes("script=e2e/scripts/flow-ids.mjs\n"));
  assert.ok(step.includes('git show "$policy:$script" > "$RUNNER_TEMP/flow-ids/flow-ids.mjs"'));
  assert.ok(step.includes("! all_paths || ! git archive HEAD ':(glob)e2e/flows/**/*.spec.ts'"));
  // git archive leaves out a spec the candidate marks export-ignore, unless
  // info/attributes (which outranks .gitattributes) turns that off.
  assert.ok(step.includes("git rev-parse --git-path info/attributes"));
  assert.ok(step.includes("'* -export-ignore -export-subst'"));
  // A doubt passes: no reader, an old reader, or a failed read of the specs.
  assert.match(step, /::warning[^\n]*\n\s+exit 0\n/);
  assert.equal((step.match(/::notice[^\n]*\n\s+exit 0\n/g) ?? []).length, 2);
  // The only program run is the base commit's copy, never the candidate's.
  assert.deepEqual(step.match(/\bnode .*/g), [
    'node "$RUNNER_TEMP/flow-ids/flow-ids.mjs" --duplicates "$RUNNER_TEMP/flow-ids/e2e"',
  ]);
  assert.ok(!/\b(yarn|npm|npx|python3?)\b/.test(step));
});

test("the planning job still reads a spec the candidate marks export-ignore", () => {
  const ci = readFileSync(
    new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
    "utf8",
  );
  const changes = ci.slice(ci.indexOf("\n  changes:\n"), ci.indexOf("\n  skill-packages:\n"));
  const at = changes.indexOf("      - name: One spec per flow id\n");
  const step = changes.slice(at, changes.indexOf("\n      - ", at + 1));
  const lines = [];
  for (const line of step.split("\n        run: |\n")[1].split("\n")) {
    if (line.trim() && !line.startsWith(" ".repeat(10))) break;
    lines.push(line.slice(10));
  }
  // Real paths: the reader runs only when its own path matches argv exactly,
  // and a temporary directory can sit behind a symlink (macOS).
  const repo = realpathSync(mkdtempSync(path.join(os.tmpdir(), "flow-ids-repo-")));
  const runnerTemp = realpathSync(mkdtempSync(path.join(os.tmpdir(), "flow-ids-runner-")));
  const env = {
    ...process.env,
    GIT_CONFIG_GLOBAL: os.devnull,
    GIT_CONFIG_NOSYSTEM: "1",
    PATH: `${path.dirname(process.execPath)}${path.delimiter}${process.env.PATH}`,
  };
  const identity = ["-c", "user.name=ci", "-c", "user.email=ci@example.invalid"];
  const git = (...args) =>
    execFileSync("git", ["-C", repo, ...identity, "-c", "commit.gpgsign=false", ...args], {
      encoding: "utf8",
      env,
    });
  try {
    // Two specs claim one id and .gitattributes marks one export-ignore; the
    // base commit's reader sits at its path, as in a real candidate.
    mkdirSync(path.join(repo, "e2e/scripts"), { recursive: true });
    mkdirSync(path.join(repo, "e2e/flows/simulate"), { recursive: true });
    writeFileSync(
      path.join(repo, "e2e/scripts/flow-ids.mjs"),
      readFileSync(new URL("./flow-ids.mjs", import.meta.url)),
    );
    for (const name of ["one.spec.ts", "two.spec.ts"])
      writeFileSync(path.join(repo, "e2e/flows/simulate", name), annotated("SIM-E2E-068"));
    writeFileSync(
      path.join(repo, ".gitattributes"),
      "e2e/flows/simulate/two.spec.ts export-ignore\n",
    );
    git("init", "-q", "-b", "dev");
    git("add", "-A");
    git("commit", "-q", "-m", "both");
    const head = git("rev-parse", "HEAD").trim();
    // The control: git archive leaves the marked spec out, so a check that
    // read the specs with it would see one claim and pass.
    const archived = git("archive", "--format=tar", "HEAD", "e2e/flows");
    assert.ok(archived.includes("one.spec.ts"));
    assert.ok(!archived.includes("two.spec.ts"));
    const shell = ["--noprofile", "--norc", "-eo", "pipefail", "-c", `${lines.join("\n")}\n`];
    assert.throws(
      () =>
        execFileSync("bash", shell, {
          cwd: repo,
          encoding: "utf8",
          env: {
            ...env,
            GITHUB_EVENT_NAME: "push",
            GITHUB_SHA: head,
            BASE_SHA: "",
            RUNNER_TEMP: runnerTemp,
          },
        }),
      (err) => {
        assert.equal(err.status, 1, `${err.stdout}${err.stderr}`);
        assert.match(
          err.stdout,
          /SIM-E2E-068 is claimed by flows\/simulate\/one\.spec\.ts and flows\/simulate\/two\.spec\.ts/,
        );
        return true;
      },
    );
  } finally {
    rmSync(repo, { recursive: true, force: true });
    rmSync(runnerTemp, { recursive: true, force: true });
  }
});

test("the --duplicates annotation escapes its paths, and an empty tree is a notice, not a pass", () => {
  const script = fileURLToPath(new URL("./flow-ids.mjs", import.meta.url));
  const root = mkdtempSync(path.join(os.tmpdir(), "flow-ids-"));
  const run = () =>
    execFileSync(process.execPath, [script, "--duplicates", root], {
      encoding: "utf8",
    });
  try {
    assert.match(run(), /^::notice title=Flow id check::No flow specs read/);
    mkdirSync(path.join(root, "flows"), { recursive: true });
    for (const name of ["100%.spec.ts", "other.spec.ts"])
      writeFileSync(path.join(root, "flows", name), annotated("SIM-E2E-070"));
    assert.throws(run, (err) => {
      assert.match(err.stdout, /flows\/100%25\.spec\.ts and flows\/other\.spec\.ts/);
      return true;
    });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
