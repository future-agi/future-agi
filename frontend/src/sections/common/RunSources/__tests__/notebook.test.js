// The downloaded .ipynb: a valid nbformat 4.5 file whose code cells are valid
// Python, filled with the page's ids, with no key in it.
import { spawnSync } from "node:child_process";
import { describe, expect, it } from "vitest";
import {
  buildExperimentNotebook,
  notebookFileName,
} from "../snippets/notebook";
import { HARNESSES } from "../catalogEntries";
import { harnessShortSpec } from "../snippets/harnessAgent";

const IDS = {
  datasetId: "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06",
  datasetName: "Support tickets",
  experimentId: "e0000000-0000-4000-8000-000000000004",
  runLabel: "#4A",
  inputColumn: "question",
  evals: ["Tone"],
  baseUrl: "http://localhost:8000",
  collectorUrl: "http://localhost:4318",
};
const RUN = "a6000000-0000-4000-8000-00000000004a";
const DEFAULT_APP = globalThis.location?.origin || "https://app.futureagi.com";
const NASTY =
  'Ti"ck\\et\'s\n\u2028"""<img src=x onerror=alert(1)> [x](javascript:1) # `y` 日本';

const read = (ids) => JSON.parse(buildExperimentNotebook(ids));
const text = (cell) => cell.source.join("");
const cell = (nb, id) => text(nb.cells.find((c) => c.id === id));
/** The code cells as one file, without the `%pip` line Jupyter handles. */
const python = (nb) =>
  nb.cells
    .filter((c) => c.cell_type === "code")
    .map(text)
    .join("\n\n")
    .replace(/^%.*$/gm, "");
const compile = (source) =>
  spawnSync(
    "python3",
    ["-I", "-c", "import sys; compile(sys.stdin.read(), 'nb.py', 'exec')"],
    {
      input: source,
      encoding: "utf8",
    },
  );

describe("buildExperimentNotebook", () => {
  it("is nbformat 4.5 with one Markdown and four code cells", () => {
    const nb = read(IDS);
    expect(nb.nbformat).toBe(4);
    expect(nb.nbformat_minor).toBe(5);
    expect(nb.metadata.kernelspec).toEqual({
      display_name: "Python 3",
      language: "python",
      name: "python3",
    });
    expect(nb.cells.map((c) => c.cell_type)).toEqual([
      "markdown",
      "code",
      "code",
      "code",
      "code",
    ]);
    // 4.5 requires an id per cell: unique, 1-64 of these characters
    const cellIds = nb.cells.map((c) => c.id);
    expect(new Set(cellIds).size).toBe(5);
    cellIds.forEach((id) => expect(id).toMatch(/^[A-Za-z0-9_-]{1,64}$/));
    nb.cells.forEach((c) => {
      expect(c.metadata).toEqual({});
      expect(c.source.every((l) => typeof l === "string")).toBe(true);
      // every line but the last keeps its newline
      c.source.slice(0, -1).forEach((l) => expect(l.endsWith("\n")).toBe(true));
      if (c.cell_type === "code") {
        expect(c.outputs).toEqual([]);
        expect(c.execution_count).toBeNull();
      }
    });
  });

  it("installs the SDK, then runs the same steps as the short script", () => {
    const nb = read(IDS);
    expect(cell(nb, "overview")).toMatch(
      /^# Run an experiment on Support tickets\n/,
    );
    expect(cell(nb, "overview")).toContain("Needs futureagi newer than 0.9.0.");
    expect(cell(nb, "install")).toBe("%pip install -qU futureagi");
    expect(cell(nb, "agent")).toContain(
      "client.datasets.get_examples(DATASET_ID, limit=100",
    );
    expect(cell(nb, "agent")).toContain("def run_agent(row):");
    expect(cell(nb, "run")).toMatch(/^items = \[\]\n/);
    expect(cell(nb, "run")).toContain("client.experiments.upload_results(");
    expect(cell(nb, "run")).toContain("wait=True");
    expect(cell(nb, "run")).toContain('result["run_id"]');
    expect(cell(nb, "run")).toContain('result.get("app_url")');
    expect(cell(nb, "run")).toContain(
      `${DEFAULT_APP}/dashboard/develop/{DATASET_ID}?tab=experiments&run={result['run_id']}`,
    );
    expect(cell(nb, "run")).toContain('print("Results:", url)');
  });

  it("uses a valid appUrl origin for the fallback results link and rejects hostile origins", () => {
    const localNb = read({ ...IDS, appUrl: "http://localhost:3100/" });
    expect(cell(localNb, "run")).toContain(
      "http://localhost:3100/dashboard/develop/{DATASET_ID}?tab=experiments&run={result['run_id']}",
    );
    const badNb = read({ ...IDS, appUrl: 'http://x" + y' });
    expect(cell(badNb, "run")).toContain(
      `${DEFAULT_APP}/dashboard/develop/{DATASET_ID}?tab=experiments&run={result['run_id']}`,
    );
    expect(compile(python(badNb)).status).toBe(0);
  });

  it("is filled with the page's ids", () => {
    const settings = cell(read(IDS), "settings");
    expect(settings).toContain(`DATASET_ID = "${IDS.datasetId}"`);
    expect(settings).toContain(`EXPERIMENT_ID = "${IDS.experimentId}"`);
    expect(settings).toContain('RUN_LABEL = "#4A"');
    expect(settings).toContain('INPUT_COLUMN = "question"');
    expect(settings).toContain('EVALS = ["Tone"]');
    expect(settings).toContain(
      'os.environ.setdefault("FI_BASE_URL", "http://localhost:8000")',
    );
    expect(settings).toContain(
      'os.environ.setdefault("FI_TRACES_URL", "http://localhost:4318")',
    );
  });

  it("fills an existing run by its id alone", () => {
    const nb = read({ ...IDS, runId: RUN });
    expect(cell(nb, "settings")).toContain(`RUN_ID = "${RUN}"`);
    expect(cell(nb, "settings")).not.toContain("EXPERIMENT_ID");
    expect(cell(nb, "run")).toContain(
      "upload_results(items, run_id=RUN_ID, wait=True)",
    );
  });

  it("holds no key: it asks for the two when the environment has none", () => {
    const file = buildExperimentNotebook({
      ...IDS,
      keys: { apiKey: "fi_test_placeholder", secretKey: "fs_test_placeholder" },
      apiKey: "fi_test_placeholder",
    });
    expect(file).not.toMatch(/_test_placeholder/);
    const settings = cell(JSON.parse(file), "settings");
    expect(settings).toContain("getpass(");
    expect(settings).not.toMatch(/FI_(API|SECRET)_KEY"?\]? *=(?!=)/);
  });

  it.each([
    ["every id", IDS],
    ["no ids", {}],
    [
      "an existing run with tries and picked rows",
      { ...IDS, runId: RUN, tries: 3, rowIds: ["r1"] },
    ],
    [
      "hostile names",
      {
        ...IDS,
        datasetName: NASTY,
        runLabel: NASTY,
        inputColumn: NASTY,
        evals: [NASTY],
      },
    ],
  ])("is valid Python with %s", (_label, ids) => {
    const res = compile(python(read(ids)));
    expect(res.stderr).toBe("");
    expect(res.status).toBe(0);
  });

  it("shows a hostile dataset name as text, on the title's one line", () => {
    const [title, blank] = cell(
      read({ ...IDS, datasetName: NASTY }),
      "overview",
    ).split("\n");
    expect(blank).toBe("");
    expect(title).toContain("\\<img");
    expect(title).not.toMatch(/(^|[^\\])[<[`]/);
  });

  it.each(["YOUR_FI_TRACES_URL", "ftp://collector", 'http://x" + y'])(
    "leaves out %s as a collector address",
    (collectorUrl) => {
      expect(buildExperimentNotebook({ ...IDS, collectorUrl })).not.toContain(
        "FI_TRACES_URL",
      );
    },
  );
});

describe("notebookFileName", () => {
  it.each([
    ["Support tickets", "run_experiment_support_tickets.ipynb"],
    ["Café ☕ / ../../etc", "run_experiment_cafe_etc.ipynb"],
    ["日本", "run_experiment.ipynb"],
    ["", "run_experiment.ipynb"],
    [undefined, "run_experiment.ipynb"],
  ])("%s", (name, file) => expect(notebookFileName(name)).toBe(file));
  it("stays short and never ends in an underscore", () => {
    expect(notebookFileName(`${"a".repeat(47)} b`)).toBe(
      `run_experiment_${"a".repeat(47)}.ipynb`,
    );
  });
  it("names the harness when one is given", () => {
    expect(
      notebookFileName("Support tickets", {
        id: "claude_code",
        name: "Claude Code",
      }),
    ).toBe("run_claude_code_support_tickets.ipynb");
  });
});

describe("buildExperimentNotebook for all 8 agent harnesses", () => {
  it.each(HARNESSES.map((entry) => [entry.id, entry]))(
    "produces a valid nbformat 4.5 Python notebook for %s",
    (_id, entry) => {
      const harness = harnessShortSpec({ entry });
      const nb = read({ ...IDS, harness });
      expect(nb.nbformat).toBe(4);
      expect(nb.nbformat_minor).toBe(5);
      expect(nb.cells).toHaveLength(5);
      expect(cell(nb, "settings")).toContain("COMMAND = [");
      expect(cell(nb, "agent")).toContain("subprocess.run(");
      const res = compile(python(nb));
      expect(res.stderr).toBe("");
      expect(res.status).toBe(0);
    },
  );
});
