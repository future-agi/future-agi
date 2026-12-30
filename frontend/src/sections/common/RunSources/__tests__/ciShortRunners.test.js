// CI and Start it without the full runner: the job runs `fagi` on your agent
// file, or the short SDK script. The generated shell is executed here with
// stand-ins for fagi and python, and every agent file is compiled.
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it } from "vitest";
import { parse } from "yaml";
import { catalogEntry } from "../catalog";
import { FRAMEWORKS } from "../catalogEntries";
import {
  ciCommitFiles,
  ciExperimentWorkflow,
  ciRunnerOf,
  ciRunnersOf,
  ciWorkflow,
} from "../snippets/ci";
import { cliAgentFile, cliTargetOf } from "../snippets/cliAgent";
import { fileLinksOf, startItPlan } from "../snippets/startIt";

const RUN = "a6000000-0000-4000-8000-00000000004a";
const IDS = {
  datasetId: "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06",
  datasetName: "Support tickets",
  runLabel: "#4A",
  runId: RUN,
  inputColumn: "question",
  baseUrl: "http://localhost:8000",
};
const dirs = [];
afterEach(() => dirs.splice(0).forEach((d) => rmSync(d, { recursive: true })));

const compile = (source) =>
  spawnSync(
    "python3",
    ["-I", "-c", "import sys; compile(sys.stdin.read(), 'agent.py', 'exec')"],
    { input: source, encoding: "utf8" },
  );

describe("the agent file fagi runs", () => {
  const python = FRAMEWORKS.filter((e) => e.languages.includes("python"));
  it.each(python.map((e) => [e.id, e]))(
    "%s: valid Python with a target(row) that returns the answer",
    (_id, entry) => {
      const file = cliAgentFile({ entry, ids: IDS });
      const res = compile(file.text);
      expect(res.stderr).toBe("");
      expect(file.target).toBe(`${file.fileName}:target`);
      expect(file.target).toBe(cliTargetOf(entry));
      expect(file.text).toMatch(/^def target\(row\):$/m);
      expect(file.text).toContain('"question"');
      expect(file.text).not.toContain("run_and_upload");
    },
  );
  it("calls the framework's own object, by the name the file gives it", () => {
    const { text } = cliAgentFile({
      entry: catalogEntry("langgraph"),
      ids: IDS,
    });
    expect(text).toMatch(/^graph = /m);
    expect(text).toContain(
      'out = graph.invoke({"messages": [("user", text)]})',
    );
  });
});

describe("which runner a job uses", () => {
  it("is the picked one when the entry has it, else the shortest", () => {
    const ids = (id) => ciRunnersOf(catalogEntry(id)).map((r) => r.id);
    expect(ids("langgraph")).toEqual(["cli", "sdk", "standalone"]);
    expect(ids("mastra")).toEqual(["sdk", "standalone"]);
    expect(ids("claude_code")).toEqual(["standalone"]);
    expect(ciRunnerOf(catalogEntry("langgraph"))).toBe("cli");
    expect(ciRunnerOf(catalogEntry("mastra"), "cli")).toBe("sdk");
    expect(ciRunnerOf(catalogEntry("langgraph"), "standalone")).toBe(
      "standalone",
    );
  });
});

describe("the CI job", () => {
  const job = (runner, id = "langgraph") =>
    parse(ciWorkflow({ entry: catalogEntry(id), ids: IDS, runner })).jobs
      .experiment;
  const runs = (j) => j.steps.map((s) => s.run).filter(Boolean);

  it("installs fagi and the SDK, and points both at this install", () => {
    const j = job("cli");
    expect(runs(j)).toContain("npm i -g @future-agi/cli");
    expect(runs(j)).toContain(
      "pip install -U futureagi langgraph langchain-openai",
    );
    expect(j.env.FI_BASE_URL).toBe("http://localhost:8000");
    expect(j.steps.map((s) => s.uses).filter(Boolean)).toEqual([
      "actions/checkout@v4",
      "actions/setup-python@v5",
      "actions/setup-node@v4",
    ]);
  });
  it("commits the agent file or the short script, never the full runner", () => {
    const files = (runner, id = "langgraph") =>
      ciCommitFiles({ entry: catalogEntry(id), ids: IDS, runner });
    expect(files("cli").map((f) => f.fileName)).toEqual(["agent.py"]);
    const [py] = files("sdk");
    expect(py.fileName).toBe("run_experiment.py");
    expect(py.text.trimEnd().split("\n").length).toBeLessThanOrEqual(35);
    // one committed file serves every run: its id comes from the workflow
    expect(py.text).toContain('RUN_ID = os.environ["FI_EVALUATION_RUN_ID"]');
    expect(py.text).not.toContain(RUN);
    expect(compile(py.text).stderr).toBe("");
    expect(files("sdk", "mastra")[0].fileName).toBe("run_experiment.ts");
  });

  // Runs the job's own shell with a fagi that prints `report`.
  function execute(runner, { report, exit = 0 } = {}) {
    const dir = mkdtempSync(join(tmpdir(), "ci-short-"));
    dirs.push(dir);
    const output = join(dir, "output");
    writeFileSync(output, "");
    const step = job(runner).steps.find((s) => s.id === "fi_evaluation");
    const stubs = `
fagi() { printf 'fagi:%s\\n' "$*" >&2; printf '%s' "$FAGI_PRINTS"; return "$EXIT"; }
python() { printf 'python:%s\\n' "$*" >&2; return "$EXIT"; }
jq() { python3 -I -c '
import json, sys
a = sys.argv[1:]
run = a[a.index("--arg") + 2]
ok = json.load(open(a[-1]))["runs"][0]["run_id"] == run
sys.exit(0 if ok else 1)
' "$@"; }
`;
    const res = spawnSync("bash", ["-c", `${stubs}\n${step.run}`], {
      cwd: dir,
      encoding: "utf8",
      env: {
        ...process.env,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: output,
        FI_EVALUATION_RUN_ID: RUN,
        FAGI_PRINTS: JSON.stringify(report ?? {}),
        EXIT: String(exit),
      },
    });
    return { ...res, published: readFileSync(output, "utf8") };
  }

  it("runs fagi on this run and publishes its id once the results are saved", () => {
    const res = execute("cli", { report: { runs: [{ run_id: RUN }] } });
    expect(res.stderr).toBe(
      `fagi:eval run --json --dataset-id ${IDS.datasetId} --run-id ${RUN} agent.py:target --fail-under 0.85\n`,
    );
    expect(res.status).toBe(0);
    expect(res.published).toBe(`run_id=${RUN}\n`);
  });
  it("fails when fagi passed but did not save the results in the run", () => {
    const res = execute("cli", { report: { runs: [{ run_id: "local-1" }] } });
    expect(res.status).toBe(1);
    expect(res.stdout).toContain("::error::The results were not saved");
    expect(res.published).toBe("");
  });
  it("fails with fagi's own exit code when the gate fails", () => {
    const res = execute("cli", {
      report: { runs: [{ run_id: RUN }] },
      exit: 5,
    });
    expect(res.status).toBe(5);
    expect(res.published).toBe("");
  });
  it("runs the short script, and publishes nothing when it fails", () => {
    const ok = execute("sdk");
    expect(ok.stderr).toBe("python:run_experiment.py\n");
    expect(ok.published).toBe(`run_id=${RUN}\n`);
    const bad = execute("sdk", { exit: 1 });
    expect(bad.status).toBe(1);
    expect(bad.published).toBe("");
  });
  it("gives each run of an experiment its own runner", () => {
    const doc = parse(
      ciExperimentWorkflow({
        ordinal: 4,
        runs: [
          {
            label: "#4A",
            entry: catalogEntry("langgraph"),
            datasetId: IDS.datasetId,
            runId: RUN,
            folder: "run-4A",
            runner: "cli",
          },
          {
            label: "#4B",
            entry: catalogEntry("claude_code"),
            runId: RUN,
            folder: "run-4B",
            runner: "standalone",
          },
        ],
      }),
    );
    const last = (id) => doc.jobs[id].steps.at(-1).run;
    expect(last("run-4a")).toContain(
      `fagi eval run --json --dataset-id ${IDS.datasetId}`,
    );
    expect(last("run-4b")).toContain("python run_harness_and_upload.py");
  });
});

describe("Start it", () => {
  const run = (over = {}) => ({
    label: "#4A",
    name: "LangGraph",
    kind: "code",
    entryId: "langgraph",
    ids: { ...IDS, runLabel: undefined },
    ...over,
  });
  it("starts one Python run with one fagi command and no script to save", () => {
    const plan = startItPlan({ ordinal: 4, runs: [run()], short: true });
    const [r] = plan.runs;
    expect(r.command).toBe(
      `fagi eval run --dataset-id ${IDS.datasetId} --run-id ${RUN} agent.py:target`,
    );
    expect(plan.shell).toContain(r.command);
    expect(plan.shell).not.toMatch(/run_and_upload|Save the run's script/);
    expect(plan.ci).toContain("- run: npm i -g @future-agi/cli");
    expect(plan.ci).toContain("actions/setup-node@v4");
    expect(fileLinksOf(r).map((f) => f.label)).toEqual([
      "Copy an example agent.py",
      "Standalone script without SDK: copy run_and_upload.py",
    ]);
  });
  it("says which of the run's limits the short command leaves out", () => {
    const [r] = startItPlan({
      short: true,
      runs: [run({ limits: { maxCostUsd: 2 } })],
    }).runs;
    expect(r.gaps).toMatch(/cost cap apply only with the standalone script/);
  });
  it("keeps the full runner for a run on a suite's tool sandbox", () => {
    const sandbox = {
      name: "acme-support-sandbox",
      envVar: "ACME_SANDBOX_URL",
      org: "Acme",
      tools: ["lookup_order"],
      tables: ["orders"],
    };
    const on = run({ ids: { ...IDS, sandbox } });
    const command = (over) =>
      startItPlan({ short: true, runs: [{ ...on, ...over }] }).runs[0].command;
    expect(command()).toMatch(/^python run_and_upload\.py /);
    expect(command({ flags: { noSandbox: true } })).toMatch(/^fagi eval run /);
  });
  it("uses the short script for TypeScript and for several tries", () => {
    const plan = startItPlan({
      ordinal: 4,
      short: true,
      runs: [
        run({ limits: { tries: 3 } }),
        run({ label: "#4B", name: "Mastra", entryId: "mastra" }),
        run({ label: "#4C", kind: "harness", entryId: "claude_code" }),
      ],
    });
    expect(plan.runs.map((r) => r.command.split(" --")[0])).toEqual([
      "python run-4A/run_experiment.py",
      "npx tsx run-4B/run_experiment.ts",
      "python run-4C/run_harness_and_upload.py",
    ]);
    expect(plan.runs[0].script).toContain("range(1, 4)");
    expect(plan.runs[1].standalone.scriptName).toBe("run_and_upload.ts");
    expect(plan.runs[2].standalone).toBeUndefined();
    expect(
      spawnSync("bash", ["-n"], { input: plan.shell, encoding: "utf8" }).stderr,
    ).toBe("");
  });
});
