// The short ways to run your own code: `fagi` commands and the two short SDK
// scripts. The scripts are compiled and run here (Python against a stand-in
// `fi` package, TypeScript through node against a stand-in SDK), because a
// snippet that only looks right is what people paste.
import { spawnSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import {
  CLI_RESULTS_LINE,
  cliCommands,
  cliSignIn,
  codeLit,
  shellArg,
  shortScript,
  shortWayFor,
  shortWayGapsLine,
} from "../snippets/sdkShort";
import { HARNESSES } from "../catalogEntries";
import {
  harnessAgentFile,
  harnessShortGapsLine,
  harnessShortSpec,
  shortHarnessAgentFile,
  tokenizeCommand,
} from "../snippets/harnessAgent";
import { harnessScript } from "../snippets/harness";

const IDS = {
  datasetId: "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06",
  datasetName: "Support tickets",
  experimentId: "e0000000-0000-4000-8000-000000000004",
  runLabel: "#4A",
  inputColumn: "question",
  evals: ["Tone", "Is it correct"],
  baseUrl: "http://localhost:8000",
};
const RUN = "a6000000-0000-4000-8000-00000000004a";
const DEFAULT_APP = globalThis.location?.origin || "https://app.futureagi.com";
// Quotes, a backslash, newlines, the line separators that end a `//` comment,
// a direction override, shell syntax, and text that must survive as it is.
const NASTY =
  "Ti\"ck\\et's\n\u2028process.exit(9)//\u202e $(touch pwned) `id` #{x} 日本 👩‍💻";
const EVIL = {
  ...IDS,
  datasetName: NASTY,
  experimentId: NASTY,
  runLabel: NASTY,
  inputColumn: NASTY,
  evals: [NASTY],
};

const lines = (code) => code.replace(/\n$/, "").split("\n");

let dir;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "sdk-short-"));
  // 150 rows, at most 100 a page, as the SDK serves them
  mkdirSync(join(dir, "fi/platform"), { recursive: true });
  writeFileSync(join(dir, "fi/__init__.py"), "");
  writeFileSync(
    join(dir, "fi/platform/__init__.py"),
    `import json, os

COLUMN = json.loads(os.environ["TEST_COLUMN"])


class _Datasets:
    def get_examples(self, dataset_id, *, limit=20, offset=0):
        assert 1 <= limit <= 200
        ids = [f"r{i}" for i in range(150)][offset:offset + limit]
        return {
            "examples": [{"row_id": i, "values": {} if i == "r2" else {COLUMN: i}} for i in ids],
            "has_more": offset + len(ids) < 150,
        }


class _Experiments:
    def upload_results(self, items, **kwargs):
        with open(os.environ["TEST_OUT"], "w", encoding="utf8") as f:
            json.dump({"items": items, "kwargs": kwargs, "base": os.environ.get("FI_BASE_URL")}, f)
        res = {"run_id": kwargs.get("run_id") or "new-run", "uploaded_count": len(items)}
        if os.environ.get("TEST_APP_URL"):
            res["app_url"] = os.environ["TEST_APP_URL"]
        return res


class Client:
    def __init__(self):
        self.datasets, self.experiments = _Datasets(), _Experiments()
`,
  );
  const sdk = join(dir, "node_modules/@future-agi/sdk");
  mkdirSync(sdk, { recursive: true });
  writeFileSync(
    join(sdk, "package.json"),
    '{"name":"@future-agi/sdk","type":"module","main":"index.js"}',
  );
  writeFileSync(
    join(sdk, "index.js"),
    `import { writeFileSync } from "node:fs";
const column = JSON.parse(process.env.TEST_COLUMN);
export class Client {
  datasets = {
    getExamples: async () => ({
      examples: Array.from({ length: 150 }, (_, i) => ({ row_id: "r" + i, values: { [column]: "r" + i } })),
    }),
  };
  experiments = {
    uploadResults: async (items, kwargs) => {
      writeFileSync(process.env.TEST_OUT, JSON.stringify({ items, kwargs, base: process.env.FI_BASE_URL }));
      return {
        run_id: kwargs.runId ?? "new-run",
        ...(process.env.TEST_APP_URL ? { app_url: process.env.TEST_APP_URL } : {}),
      };
    },
  };
}
`,
  );
});
afterAll(() => rmSync(dir, { recursive: true, force: true }));

/** Run a generated script and give back what it uploaded. */
function runScript(script, column = IDS.inputColumn, env = {}) {
  const file = join(dir, script.fileName);
  const out = join(dir, "out.json");
  rmSync(out, { force: true });
  writeFileSync(file, script.code);
  const ts = script.lang === "typescript";
  const { FI_BASE_URL: _unset, ...shell } = process.env;
  const res = spawnSync(
    ts ? process.execPath : "python3",
    ts ? ["--no-warnings", "--experimental-strip-types", file] : [file],
    {
      cwd: dir,
      encoding: "utf8",
      env: {
        ...shell,
        NODE_OPTIONS: "",
        TEST_COLUMN: JSON.stringify(column),
        TEST_OUT: out,
        ...env,
      },
    },
  );
  expect(res.stderr).toBe("");
  expect(res.status).toBe(0);
  return {
    stdout: res.stdout,
    ...JSON.parse(
      spawnSync("cat", [out], { encoding: "utf8", maxBuffer: 1 << 24 }).stdout,
    ),
  };
}

describe("run_experiment.py and run_experiment.ts stay short", () => {
  const worst = { ...IDS, tries: 3, collectorUrl: "http://localhost:4318" };
  const everyShape = [
    {},
    IDS,
    worst,
    EVIL,
    { ...worst, runId: RUN, rowIds: ["r1", "r2"] },
    { ...worst, runIdEnv: "FI_EVALUATION_RUN_ID" },
  ];
  it("Python is at most 35 lines and TypeScript at most 45, whatever is filled in", () => {
    everyShape.forEach((ids) => {
      expect(lines(shortScript({ ...ids }).code).length).toBeLessThanOrEqual(
        35,
      );
      expect(
        lines(shortScript({ lang: "typescript", ...ids }).code).length,
      ).toBeLessThanOrEqual(45);
    });
  });
  it("uses the SDK client, never raw HTTP", () => {
    const py = shortScript(IDS).code;
    expect(py).toContain("from fi.platform import Client");
    expect(py).toContain("client.datasets.get_examples(DATASET_ID, limit=100");
    expect(py).toContain("client.experiments.upload_results(");
    expect(py).toContain("def run_agent(row):");
    expect(py).not.toMatch(/requests|urllib|http\.client|X-Api-Key/);
    const ts = shortScript({ lang: "typescript", ...IDS }).code;
    expect(ts).toContain('import { Client } from "@future-agi/sdk";');
    expect(ts).toContain("client.datasets.getExamples(DATASET_ID)");
    expect(ts).toContain("client.experiments.uploadResults(");
    expect(ts).not.toMatch(/fetch\(|axios|X-Api-Key/);
  });
  it("names the install line, the run command and the version it needs", () => {
    expect(shortScript(IDS)).toMatchObject({
      fileName: "run_experiment.py",
      install: "pip install -U futureagi",
      runCommand: "python run_experiment.py",
      needs: "Needs futureagi newer than 0.9.0.",
    });
    expect(shortScript({ lang: "typescript", ...IDS })).toMatchObject({
      fileName: "run_experiment.ts",
      install: "npm i @future-agi/sdk@latest",
      runCommand: "npx tsx run_experiment.ts",
      needs: "Needs @future-agi/sdk newer than 0.4.0.",
    });
    expect(shortScript(IDS).code).toContain("(newer than 0.9.0)");
    expect(shortScript({ lang: "typescript", ...IDS }).code).toContain(
      "(newer than 0.4.0)",
    );
  });
  it("never carries a key", () => {
    const keys = {
      apiKey: "fi_test_placeholder",
      secretKey: "fs_test_placeholder",
    };
    ["python", "typescript"].forEach((lang) =>
      expect(shortScript({ lang, ...IDS, ...keys, keys }).code).not.toMatch(
        /_test_placeholder/,
      ),
    );
  });
  it("sets FI_BASE_URL only when the install is not the SDK's default", () => {
    const at = (baseUrl) => shortScript({ ...IDS, baseUrl }).code;
    expect(at("http://localhost:8000/")).toContain(
      'os.environ.setdefault("FI_BASE_URL", "http://localhost:8000")',
    );
    expect(at("https://api.futureagi.com")).not.toContain("FI_BASE_URL");
    expect(at("")).not.toContain("FI_BASE_URL");
  });
  it("sets FI_TRACES_URL default for traced agents when collectorUrl is a valid http(s) origin", () => {
    const ts = shortScript({
      lang: "typescript",
      ...IDS,
      collectorUrl: "http://localhost:4318/",
    }).code;
    expect(ts).toContain(
      'process.env.FI_TRACES_URL ??= "http://localhost:4318"; // for a traced agent',
    );
    const py = shortScript({
      ...IDS,
      collectorUrl: "http://localhost:4318/",
    }).code;
    expect(py).toContain(
      'os.environ.setdefault("FI_TRACES_URL", "http://localhost:4318")  # for a traced agent',
    );
    ["YOUR_FI_TRACES_URL", "ftp://collector:4318", ""].forEach((bad) => {
      expect(
        shortScript({ lang: "typescript", ...IDS, collectorUrl: bad }).code,
      ).not.toContain("FI_TRACES_URL");
      expect(shortScript({ ...IDS, collectorUrl: bad }).code).not.toContain(
        "FI_TRACES_URL",
      );
    });
  });
});

describe.each(["python", "typescript"])("the %s script runs", (lang) => {
  const ts = lang === "typescript";
  const arg = (snake) =>
    ts ? snake.replace(/_(\w)/g, (_, c) => c.toUpperCase()) : snake;

  it("sends every row of the dataset to a new run in the experiment", () => {
    const out = runScript(shortScript({ lang, ...IDS }));
    expect(out.items).toHaveLength(150);
    expect(out.items[149]).toEqual({ row_id: "r149", output: "Echo: r149" });
    expect(out.kwargs).toEqual({
      [arg("dataset_id")]: IDS.datasetId,
      [arg("experiment_id")]: IDS.experimentId,
      name: "#4A",
      metadata: { evals: IDS.evals },
    });
    expect(out.base).toBe("http://localhost:8000");
    expect(out.stdout).toBe(
      `Uploaded 150 results to run new-run\nResults: ${DEFAULT_APP}/dashboard/develop/${IDS.datasetId}?tab=experiments&run=new-run\n`,
    );
  });
  it("prints the server's app_url when returned, or falls back to the configured appUrl origin", () => {
    const serverUrl =
      "http://localhost:3100/dashboard/develop/ds-9?tab=experiments&run=new-run";
    const fromServer = runScript(
      shortScript({ lang, ...IDS }),
      IDS.inputColumn,
      { TEST_APP_URL: serverUrl },
    );
    expect(fromServer.stdout).toBe(
      `Uploaded 150 results to run new-run\nResults: ${serverUrl}\n`,
    );
    const customOrigin = runScript(
      shortScript({ lang, ...IDS, appUrl: "http://localhost:3100/" }),
    );
    expect(customOrigin.stdout).toBe(
      `Uploaded 150 results to run new-run\nResults: http://localhost:3100/dashboard/develop/${IDS.datasetId}?tab=experiments&run=new-run\n`,
    );
    const badOrigin = runScript(
      shortScript({ lang, ...IDS, appUrl: 'http://evil" + pwned' }),
    );
    expect(badOrigin.stdout).toBe(
      `Uploaded 150 results to run new-run\nResults: ${DEFAULT_APP}/dashboard/develop/${IDS.datasetId}?tab=experiments&run=new-run\n`,
    );
  });
  it("leaves an address set in the shell alone", () => {
    const env = { FI_BASE_URL: "https://eval.example" };
    expect(
      runScript(shortScript({ lang, ...IDS }), IDS.inputColumn, env).base,
    ).toBe("https://eval.example");
  });
  it("fills an existing run by its id alone (the dataset id would create it again)", () => {
    const out = runScript(shortScript({ lang, ...IDS, runId: RUN }));
    expect(out.kwargs).toEqual({ [arg("run_id")]: RUN });
  });
  it("makes every try, on the picked rows only", () => {
    const out = runScript(
      shortScript({
        lang,
        ...IDS,
        runId: RUN,
        tries: 2,
        rowIds: ["r1", "r120"],
      }),
    );
    expect(out.items.map((i) => [i.row_id, i.trial_number])).toEqual([
      ["r1", 1],
      ["r1", 2],
      ["r120", 1],
      ["r120", 2],
    ]);
  });
  it("reads the run's id from the environment in CI", () => {
    const out = runScript(
      shortScript({ lang, ...IDS, runIdEnv: "FI_EVALUATION_RUN_ID" }),
      IDS.inputColumn,
      { FI_EVALUATION_RUN_ID: RUN },
    );
    expect(out.kwargs).toEqual({ [arg("run_id")]: RUN });
  });
  it("keeps a hostile name as data: it neither breaks nor adds code", () => {
    const out = runScript(shortScript({ lang, ...EVIL }), NASTY);
    expect(out.items[0]).toEqual({ row_id: "r0", output: "Echo: r0" });
    expect(out.kwargs.name).toBe(NASTY);
    expect(out.kwargs.metadata).toEqual({ evals: [NASTY] });
    expect(out.kwargs[arg("experiment_id")]).toBe(NASTY);
  });
});

it("a row whose agent raises is uploaded with its error (Python)", () => {
  const { items } = runScript(shortScript(IDS));
  expect(items[2]).toEqual({ row_id: "r2", error: "KeyError('question')" });
  expect(items[3]).toEqual({ row_id: "r3", output: "Echo: r3" });
});

describe("codeLit and shellArg", () => {
  it("leaves no raw control, separator or direction character in code", () => {
    expect(codeLit(NASTY)).not.toMatch(/[\n\u2028\u2029\u202e]/);
    expect(JSON.parse(codeLit(NASTY))).toBe(NASTY);
  });
  it("is one literal shell word on one line", () => {
    ["#4A", "a b", "it's", "$HOME", "`id`", "$(id)", "a;b", "=x", "~", ""]
      .concat(NASTY)
      .forEach((v) => {
        const word = shellArg(v);
        expect(word).not.toMatch(/[\n\u202e]/);
        const res = spawnSync("sh", ["-c", `printf '%s|' ${word} end`], {
          encoding: "utf8",
        });
        const seen = v
          .replace(/\u202e/g, "")
          .replace(/[\n\u2028]+/g, " ")
          .trim();
        expect(res.stdout).toBe(`${seen}|end|`);
      });
    expect(shellArg("agent.py:target")).toBe("agent.py:target");
  });
});

describe("cliCommands", () => {
  it("fills the ids the page knows", () => {
    expect(cliCommands({ ...IDS, baseUrl: "https://api.futureagi.com" })).toEqual({
      local: `fagi eval run --dataset-id ${IDS.datasetId} --experiment-id ${IDS.experimentId} agent.py:target`,
      localPython: `python -m fi.experiments run agent.py:target --dataset-id ${IDS.datasetId} --experiment-id ${IDS.experimentId} --upload`,
      platform: `fagi experiments run --dataset ${IDS.datasetId} --name '#4A' --source prompt:PROMPT_ID@VERSION:MODEL --eval Tone --eval 'Is it correct' --wait`,
      upload: `fagi experiments upload --file results.jsonl --dataset ${IDS.datasetId} --experiment-id ${IDS.experimentId} --wait`,
    });
  });
  it("without ids it prints words to replace, and always an --eval (fagi requires one)", () => {
    const c = cliCommands();
    expect(c.local).toBe(
      "fagi eval run --dataset-id DATASET_ID agent.py:target",
    );
    expect(c.platform).toContain("--eval EVAL_NAME");
    Object.values(c).forEach((line) => {
      expect(line).not.toMatch(/[<>]|undefined|null/);
      expect(line).not.toContain("\n");
    });
  });
  it("names an existing run by its id alone, and offers no command that creates it again", () => {
    const c = cliCommands({ ...IDS, runId: RUN });
    expect(c.local).toBe(
      `fagi eval run --dataset-id ${IDS.datasetId} --run-id ${RUN} agent.py:target`,
    );
    expect(c.upload).toBe(
      `fagi experiments upload --file results.jsonl --run-id ${RUN} --wait`,
    );
    expect(c.localPython).toBeNull();
  });
  it("passes an evaluator name fagi would misread as JSON", () => {
    expect(cliCommands({ evals: ["a=b, c"] }).platform).toContain(
      `--eval '{"template":"a=b, c","name":"a=b, c"}'`,
    );
  });
  it("signs in at this install's address", () => {
    expect(cliSignIn({ baseUrl: "https://api.futureagi.com" })).toBe(
      "fagi auth login",
    );
    expect(cliSignIn({ baseUrl: "http://localhost:8000" })).toBe(
      "fagi auth login --base-url http://localhost:8000",
    );
  });
});

describe("which short way starts a run", () => {
  it("is the CLI for one Python try on every row, else the script", () => {
    expect(shortWayFor()).toBe("cli");
    expect(shortWayFor({ lang: "python", tries: 1, rowIds: [] })).toBe("cli");
    expect(shortWayFor({ lang: "typescript" })).toBe("script");
    expect(shortWayFor({ tries: 3 })).toBe("script");
    expect(shortWayFor({ rowIds: ["r1"] })).toBe("script");
  });
  it("says which settings of the form it leaves out", () => {
    const limits = { concurrency: 4, maxCostUsd: 2, timeoutS: 90 };
    expect(shortWayGapsLine({ way: "cli", tries: 3, limits })).toBe(
      "This run's settings for tries, rows at a time, cost cap and time limit apply only with the standalone script.",
    );
    expect(shortWayGapsLine({ way: "sdk", tries: 3 })).toBeNull();
    expect(
      shortWayGapsLine({ way: "sdk", params: { model: "gpt-4.1-mini" } }),
    ).toBe(
      "This run's settings for changed params apply only with the standalone script.",
    );
  });
});

describe("short CLI/SDK/agent scripts for all 8 agent harnesses", () => {
  const compilePy = (code) =>
    spawnSync(
      "python3",
      ["-I", "-c", "import sys; compile(sys.stdin.read(), 't.py', 'exec')"],
      { input: code, encoding: "utf8" },
    );

  it.each(HARNESSES.map((entry) => [entry.id, entry]))(
    "produces short, valid Python with safe isolated copy and credential stripping for %s",
    (_id, entry) => {
      const harness = harnessShortSpec({ entry });
      expect(harness.argv).not.toContain("--json");
      expect(harness.argv).not.toContain("stream-json");
      expect(
        harness.argv.some((a) => typeof a === "string" && a.startsWith(".fi/")),
      ).toBe(false);
      expect(
        Object.values(harness.env).some(
          (v) => typeof v === "string" && v.startsWith(".fi/"),
        ),
      ).toBe(false);

      const agent = shortHarnessAgentFile({
        entry,
        inputColumn: IDS.inputColumn,
      });
      expect(lines(agent).length).toBeLessThanOrEqual(
        harness.outputMode === "stdout" ? 65 : 90,
      );
      expect(agent).toContain("def target(row):");
      expect(agent).toContain("def _copy_workdir(src, dst):");
      expect(agent).toContain('tempfile.TemporaryDirectory(prefix="harness-")');
      expect(agent).toContain('not k.startswith("FI_")');
      const agentRes = compilePy(agent);
      expect(agentRes.stderr).toBe("");
      expect(agentRes.status).toBe(0);

      const script = shortScript({ ...IDS, harness });
      expect(lines(script.code).length).toBeLessThanOrEqual(
        harness.outputMode === "stdout" ? 85 : 110,
      );
      expect(script.code).toContain("from fi.platform import Client");
      expect(script.code).toContain("subprocess.run(");
      expect(script.code).toContain("def _copy_workdir(src, dst):");
      expect(script.code).toContain(
        'tempfile.TemporaryDirectory(prefix="harness-")',
      );
      expect(script.code).toContain('not k.startswith("FI_")');
      const pyRes = compilePy(script.code);
      expect(pyRes.stderr).toBe("");
      expect(pyRes.status).toBe(0);
    },
  );

  it("applies harness-specific CLI flags, env defaults, POSIX quoting, and recipe gap checks", () => {
    const aider = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "aider"),
    });
    expect(aider.argv).toContain("--no-analytics");

    const goose = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "goose"),
    });
    expect(goose.argv).toContain("--quiet");

    const codex = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "codex_cli"),
    });
    expect(codex.argv).toContain("--skip-git-repo-check");

    const mini = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "mini_swe_agent"),
    });
    expect(mini.argv).not.toContain("-c");
    expect(mini.argv).toContain("-o");
    expect(mini.argv).toContain("{traj}");
    expect(mini.env.MSWEA_CONFIGURED).toBe("true");
    expect(mini.outputMode).toBe("mini_traj");
    expect(
      harnessScript({
        entry: HARNESSES.find((e) => e.id === "mini_swe_agent"),
        ids: IDS,
      }),
    ).not.toContain("agent.step_limit=");

    // Non-default API base URL prefixes FI_BASE_URL on python -m fi.experiments run.
    expect(
      cliCommands({ ...IDS, baseUrl: "https://dev.api.futureagi.com" })
        .localPython,
    ).toMatch(/^FI_BASE_URL=https:\/\/dev\.api\.futureagi\.com python -m /);
    expect(CLI_RESULTS_LINE).toContain('status: "failed"');

    const openhands = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "openhands"),
    });
    expect(openhands.env.RUNTIME).toBe("local");
    expect(openhands.env.MAX_ITERATIONS).toBeTruthy();
    expect(openhands.outputMode).toBe("openhands_traj");

    const openhandsV1 = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "openhands"),
      recipe: {
        harness: "openhands",
        version: "1.0.0",
        budget: { max_turns: 12 },
      },
    });
    expect(openhandsV1.outputMode).toBe("stdout");
    expect(openhandsV1.env.MAX_ITERATIONS).toBe("12");
    expect(openhandsV1.env.RUNTIME).toBeUndefined();

    // POSIX double-quoting preserves literal backslashes like \d+ and rejects unterminated quotes.
    expect(
      tokenizeCommand(
        String.raw`my-agent --json --regex "\d+" --prompt "say \"hi\"" --task {task}`,
      ),
    ).toEqual([
      "my-agent",
      "--json",
      "--regex",
      String.raw`\d+`,
      "--prompt",
      'say "hi"',
      "--task",
      "{task}",
    ]);
    expect(() => tokenizeCommand('my-agent --prompt "unterminated')).toThrow(
      SyntaxError,
    );
    expect(() => tokenizeCommand("my-agent --trailing \\")).toThrow(
      SyntaxError,
    );

    const custom = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "custom_command"),
      recipe: {
        harness: "custom_command",
        command: String.raw`my-agent --json --regex "\d+" {task}`,
      },
    });
    expect(custom.argv).toEqual([
      "my-agent",
      "--json",
      "--regex",
      String.raw`\d+`,
      "{task}",
    ]);
    expect(custom.invalidCommand).toBe(false);

    // Standalone harness runner also tokenizes quoted custom commands without leaving literal quotes.
    const standaloneCustom = harnessScript({
      entry: HARNESSES.find((e) => e.id === "custom_command"),
      ids: IDS,
      recipe: {
        harness: "custom_command",
        command: 'my-agent --task "{task}"',
      },
    });
    expect(standaloneCustom).toContain('"{task}"');
    expect(standaloneCustom).not.toContain('\\"{task}\\"');

    // Blank / whitespace-only or invalid-quoted custom commands mark invalidCommand and never fall back to Echo.
    const blankCustom = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "custom_command"),
      recipe: { harness: "custom_command", command: "   " },
    });
    expect(blankCustom.invalidCommand).toBe(true);
    expect(blankCustom.argv.length).toBeGreaterThan(0);
    expect(shortScript({ ...IDS, harness: blankCustom }).code).not.toContain(
      "Echo:",
    );

    const badQuoteCustom = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "custom_command"),
      recipe: { harness: "custom_command", command: 'my-agent "unterminated' },
    });
    expect(badQuoteCustom.invalidCommand).toBe(true);
    expect(badQuoteCustom.invalidReason).toMatch(/Unterminated/i);

    const emptyQuotedExec = harnessShortSpec({
      entry: HARNESSES.find((e) => e.id === "custom_command"),
      recipe: { harness: "custom_command", command: '"" --task {task}' },
    });
    expect(emptyQuotedExec.invalidCommand).toBe(true);
    expect(emptyQuotedExec.invalidReason).toMatch(/executable/i);

    // Picked rowIds stay enforced even before a runId is reserved.
    expect(
      shortScript({ ...IDS, rowIds: ["r1", "r2"], harness: custom }).code,
    ).toContain('ROW_IDS = ["r1", "r2"]');

    // Recipe gap checks use normalized asRecipe + builtin_tools + max turns.
    const geminiGap = harnessShortGapsLine({
      entry: HARNESSES.find((e) => e.id === "gemini_cli"),
      recipe: {
        harness: "gemini_cli",
        builtin_tools: { shell: false },
        budget: { max_turns: 10 },
      },
    });
    expect(geminiGap).toContain("built-in tool restrictions");
    expect(geminiGap).toContain("max turns");

    const miniReadOnlyGap = harnessShortGapsLine({
      entry: HARNESSES.find((e) => e.id === "mini_swe_agent"),
      recipe: { harness: "mini_swe_agent", permissions: "read_only" },
    });
    expect(miniReadOnlyGap).toContain("read-only isolation");
  });

  it("isolates workdir copies from .env, .git, escaping symlinks, in-repo symlinks, and FI_ env", () => {
    const parent = mkdtempSync(join(tmpdir(), "fi-harness-iso-"));
    const repoDir = join(parent, "repo");
    const outsideFile = join(parent, "outside_secret.txt");
    try {
      mkdirSync(join(repoDir, "sub"), { recursive: true });
      writeFileSync(outsideFile, "TOP_SECRET");
      writeFileSync(join(repoDir, "marker.txt"), "original");
      writeFileSync(join(repoDir, ".env"), "FI_API_KEY=leaked_from_dotenv\n");
      writeFileSync(join(repoDir, ".envrc"), "export SECRET_RC=1\n");
      writeFileSync(join(repoDir, "sub", ".env.local"), "SECRET=1\n");
      mkdirSync(join(repoDir, ".git"), { recursive: true });
      writeFileSync(join(repoDir, ".git", "config"), "[core]\n");
      symlinkSync(outsideFile, join(repoDir, "escape_link.txt"));
      symlinkSync(join(repoDir, "marker.txt"), join(repoDir, "inrepo_link.txt"));
      symlinkSync(join(repoDir, "does_not_exist"), join(repoDir, "broken_link"));
      symlinkSync(join(repoDir, ".env"), join(repoDir, "env_alias.txt"));
      symlinkSync(join(repoDir, ".envrc"), join(repoDir, "envrc_alias.txt"));
      symlinkSync(
        join(repoDir, "sub", ".env.local"),
        join(repoDir, "sub_env_alias.txt"),
      );
      symlinkSync(
        join(repoDir, ".git", "config"),
        join(repoDir, "git_cfg_alias.txt"),
      );

      const harness = {
        id: "custom_command",
        name: "Custom command",
        custom: true,
        install: null,
        argv: [
          "python3",
          "-c",
          [
            "import os, pathlib, sys",
            "pathlib.Path('marker.txt').write_text('mutated')",
            "pathlib.Path('inrepo_link.txt').write_text('mutated_via_link')",
            "bad = [p for p in ('.env', '.envrc', 'sub/.env.local', '.git', 'escape_link.txt', 'broken_link', 'env_alias.txt', 'envrc_alias.txt', 'sub_env_alias.txt', 'git_cfg_alias.txt') if os.path.lexists(p)]",
            "leaked = [k for k in os.environ if k.startswith('FI_')]",
            "print(f'HARNESS:{sys.argv[1]}:bad={len(bad)}:leaked={len(leaked)}')",
          ].join("\n"),
          "{task}",
        ],
        env: {},
        outputMode: "stdout",
        timeoutS: 30,
      };
      // In this test fixture r2 has empty values {} and r1/r3 have question values.
      const out = runScript(
        shortScript({
          ...IDS,
          runId: RUN,
          rowIds: ["r1", "r2", "r3"],
          harness,
        }),
        IDS.inputColumn,
        {
          AGENT_WORKDIR: repoDir,
          FI_API_KEY: "fi_secret_do_not_leak",
          FI_SECRET_KEY: "fs_secret_do_not_leak",
        },
      );
      expect(out.items).toEqual([
        { row_id: "r1", output: "HARNESS:r1:bad=0:leaked=0" },
        { row_id: "r2", error: "ValueError('missing question')" },
        { row_id: "r3", output: "HARNESS:r3:bad=0:leaked=0" },
      ]);
      // Original repo file must remain untouched even after writing via copied symlink.
      expect(
        spawnSync("cat", [join(repoDir, "marker.txt")], { encoding: "utf8" })
          .stdout,
      ).toBe("original");
    } finally {
      rmSync(parent, { recursive: true, force: true });
    }
  });

  it("validates mini-SWE-agent exit_status, marker-only empty submission, and failures from its trajectory", () => {
    const okHarness = {
      id: "mini_swe_agent",
      name: "mini-SWE-agent",
      custom: false,
      install: "pip install mini-swe-agent",
      argv: [
        "python3",
        "-c",
        [
          "import json, sys",
          "t = sys.argv[2]",
          "if t == 'r1': payload = {'info': {'exit_status': 'Submitted', 'submission': 'PATCH_OK'}}",
          "elif t == 'r3': payload = {'info': {'exit_status': 'Submitted', 'submission': ''}, 'messages': [{'role': 'assistant', 'content': 'Fixed via marker-only submit'}]}",
          "elif t == 'r4': payload = {'info': {'exit_status': 'Submitted', 'submission': ''}, 'messages': []}",
          "elif t == 'r5': payload = {'info': {'exit_status': 'LimitsExceeded', 'submission': ''}}",
          "else: payload = {'info': {'exit_status': None, 'submission': ''}}",
          "open(sys.argv[1], 'w').write(json.dumps(payload))",
          "print('noisy transcript stdout')",
        ].join("\n"),
        "{traj}",
        "{task}",
      ],
      env: {},
      outputMode: "mini_traj",
      timeoutS: 30,
    };
    const out = runScript(
      shortScript({
        ...IDS,
        runId: RUN,
        rowIds: ["r1", "r3", "r4", "r5", "r6"],
        harness: okHarness,
      }),
    );
    expect(out.items).toEqual([
      { row_id: "r1", output: "PATCH_OK" },
      { row_id: "r3", output: "Fixed via marker-only submit" },
      { row_id: "r4", output: "Submitted" },
      { row_id: "r5", error: "RuntimeError('mini exit_status LimitsExceeded')" },
      { row_id: "r6", error: "RuntimeError('finished without an answer')" },
    ]);
  });

  it("binds OpenHands 0.x WORKSPACE_BASE and rejects error/paused/unfinished trajectories with intermediate messages", () => {
    const ohHarness = {
      id: "openhands",
      name: "OpenHands",
      custom: false,
      install: "pip install openhands-ai",
      argv: [
        "python3",
        "-c",
        [
          "import json, os, sys",
          "assert os.environ['RUNTIME'] == 'local'",
          "assert os.path.realpath(os.environ['WORKSPACE_BASE']) == os.path.realpath(os.getcwd())",
          "t = sys.argv[1]",
          "if t == 'r1': events = [{'source': 'agent', 'action': 'finish', 'args': {'final_thought': 'OH:' + t}}]",
          "elif t == 'r3': events = [{'source': 'agent', 'action': 'message', 'args': {'content': 'Final via message'}}, {'observation': 'agent_state_changed', 'extras': {'agent_state': 'finished'}}]",
          "elif t == 'r4': events = [{'source': 'agent', 'action': 'message', 'args': {'content': 'Intermediate step'}}, {'observation': 'agent_state_changed', 'extras': {'agent_state': 'error'}}]",
          "elif t == 'r5': events = [{'source': 'agent', 'action': 'message', 'args': {'content': 'Paused step'}}, {'observation': 'agent_state_changed', 'extras': {'agent_state': 'paused'}}]",
          "else: events = [{'source': 'agent', 'action': 'message', 'args': {'content': 'Never finished'}}]",
          "open(os.environ['SAVE_TRAJECTORY_PATH'], 'w').write(json.dumps(events))",
          "print('noisy openhands runtime logs')",
        ].join("\n"),
        "{task}",
      ],
      env: { RUNTIME: "local", MAX_ITERATIONS: "40" },
      outputMode: "openhands_traj",
      timeoutS: 30,
    };
    const out = runScript(
      shortScript({
        ...IDS,
        runId: RUN,
        rowIds: ["r1", "r3", "r4", "r5", "r6"],
        harness: ohHarness,
      }),
    );
    expect(out.items).toEqual([
      { row_id: "r1", output: "OH:r1" },
      { row_id: "r3", output: "Final via message" },
      { row_id: "r4", error: "RuntimeError('OpenHands ended in state error')" },
      { row_id: "r5", error: "RuntimeError('OpenHands ended in state paused')" },
      {
        row_id: "r6",
        error: "RuntimeError('OpenHands did not finish (state=unknown)')",
      },
    ]);
  });

  it("surfaces stdout error text when a harness exits non-zero with empty stderr, and fails on empty stdout", () => {
    const emptyHarness = {
      id: "custom_command",
      name: "Custom command",
      custom: true,
      install: null,
      argv: ["python3", "-c", "pass", "{task}"],
      env: {},
      outputMode: "stdout",
      timeoutS: 30,
    };
    expect(
      runScript(
        shortScript({ ...IDS, runId: RUN, rowIds: ["r1"], harness: emptyHarness }),
      ).items,
    ).toEqual([
      { row_id: "r1", error: "RuntimeError('finished without an answer')" },
    ]);

    const stdoutErrHarness = {
      ...emptyHarness,
      argv: [
        "python3",
        "-c",
        "import sys; print('Invalid API key'); sys.exit(1)",
        "{task}",
      ],
    };
    expect(
      runScript(
        shortScript({
          ...IDS,
          runId: RUN,
          rowIds: ["r1"],
          harness: stdoutErrHarness,
        }),
      ).items,
    ).toEqual([{ row_id: "r1", error: "RuntimeError('Invalid API key')" }]);

    // Standalone harness parsers also validate OpenHands terminal state and mini marker-only submit.
    const standaloneOh = harnessAgentFile({
      entry: HARNESSES.find((e) => e.id === "openhands"),
      inputColumn: IDS.inputColumn,
    });
    expect(standaloneOh).toContain("OpenHands ended in state");
    expect(standaloneOh).toContain("OpenHands did not finish");
    const standaloneMini = harnessAgentFile({
      entry: HARNESSES.find((e) => e.id === "mini_swe_agent"),
      inputColumn: IDS.inputColumn,
    });
    expect(standaloneMini).not.toContain("agent.step_limit=");
    expect(standaloneMini).toContain('MSWEA_CONFIGURED": "true"');
    expect(standaloneMini).toContain('if not submission and status == "Submitted":');
  });
});
