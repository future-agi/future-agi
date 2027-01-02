// The Jupyter notebook of a dataset experiment (nbformat 4.5): the same SDK
// calls as run_experiment.py (sdkShort.js), one step per cell. Pure.
//
// No key is ever written into it: the notebook asks for the two keys when the
// environment does not have them, so they are not saved with the file either.
import {
  PY_RUN_AGENT,
  PY_SDK_NEEDS,
  codeLit,
  pyBaseUrl,
  pyConstants,
  pyFetchRows,
  pyHarnessConstants,
  pyHarnessRunAgent,
  pyResultsUrl,
  pyRunRows,
  pyUpload,
  shortIds,
  shortName,
} from "./sdkShort";

export const NOTEBOOK_MIME = "application/x-ipynb+json";

const fileSlug = (v, max = 48) =>
  String(v ?? "")
    .normalize("NFKD")
    .toLowerCase()
    .replace(/\p{M}+/gu, "")
    .replace(/[^a-z0-9]+/g, "_")
    .slice(0, max)
    .replace(/^_+|_+$/g, "");

/** `run_experiment_support_tickets.ipynb`: a file name safe on every system. */
export function notebookFileName(datasetName, harness) {
  const prefix = harness?.name
    ? `run_${fileSlug(harness.id || harness.name, 24) || "harness"}`
    : "run_experiment";
  const slug = fileSlug(datasetName, 48);
  return `${prefix}${slug ? `_${slug}` : ""}.ipynb`;
}

/** A name as plain Markdown text: one line, no markup, no HTML. */
const mdText = (v) =>
  String(v ?? "")
    .replace(/[\p{Cc}\p{Cf}\u2028\u2029]+/gu, " ")
    .replace(/[\\`*_{}[\]<>()#+!|~&$-]/g, "\\$&")
    .trim();

// Notebook files keep a cell's text as its lines, each with its newline.
const sourceOf = (lines) =>
  lines.map((l, i) => (i < lines.length - 1 ? `${l}\n` : l));
const markdown = (id, lines) => ({
  cell_type: "markdown",
  id,
  metadata: {},
  source: sourceOf(lines),
});
const code = (id, lines) => ({
  cell_type: "code",
  execution_count: null,
  id,
  metadata: {},
  outputs: [],
  source: sourceOf(lines),
});

/** The trace collector, only when it is a plain http(s) address. */
function collectorLines(collectorUrl) {
  const url = String(collectorUrl ?? "").trim();
  return /^https?:\/\/[^\s"'\\]+$/.test(url)
    ? [
        `os.environ.setdefault("FI_TRACES_URL", ${codeLit(url)})  # for a traced agent`,
      ]
    : [];
}

/**
 * @param {{datasetId?: string, datasetName?: string, experimentId?: string,
 *   runId?: string, runLabel?: string, inputColumn?: string,
 *   evals?: string[], tries?: number, rowIds?: string[], baseUrl?: string,
 *   collectorUrl?: string}} p
 * @returns {string} the .ipynb file's text
 */
const mdCode = (v) =>
  String(v ?? "")
    .replace(/[\p{Cc}\p{Cf}\u2028\u2029`]+/gu, " ")
    .trim();

export function buildExperimentNotebook(p = {}) {
  const ids = shortIds(p);
  const harness = p.harness?.argv?.length ? p.harness : null;
  const withLabel =
    harness && !ids.runLabel ? { ...p, runLabel: harness.name } : p;
  const harnessTitle = harness
    ? harness.custom
      ? "your command"
      : mdText(harness.name)
    : null;
  const overviewLines = harness
    ? [
        `# Run ${harnessTitle} on ${mdText(shortName(ids.datasetName)) || "your dataset"}`,
        "",
        `This notebook runs ${harnessTitle} on every row of the dataset and uploads the results to Future AGI.`,
        "",
        ...(harness.install
          ? [
              `0. Make sure ${harnessTitle} is installed (\`${mdCode(harness.install)}\`) and signed in.`,
            ]
          : []),
        "1. Run the first two code cells. They install the SDK and ask for the API key and secret key of this workspace (**Keys** in the dashboard).",
        "2. Edit `COMMAND` or set `AGENT_WORKDIR` if you want a different model, flags or repository.",
        "3. Run the last two cells and open the run in Future AGI.",
        "",
        PY_SDK_NEEDS,
      ]
    : [
        `# Run an experiment on ${mdText(shortName(ids.datasetName)) || "your dataset"}`,
        "",
        "This notebook runs your agent on every row of the dataset and uploads the results to Future AGI.",
        "",
        "1. Run the first two code cells. They install the SDK and ask for the API key and secret key of this workspace (**Keys** in the dashboard).",
        "2. In the next cell, replace the body of `run_agent` with a call to your own agent.",
        "3. Run the last cell and open the run in Future AGI.",
        "",
        PY_SDK_NEEDS,
      ];
  const cells = [
    markdown("overview", overviewLines),
    code("install", ["%pip install -qU futureagi"]),
    code("settings", [
      "import os",
      "from getpass import getpass",
      "",
      'for name in ("FI_API_KEY", "FI_SECRET_KEY"):',
      "    if not os.environ.get(name):",
      '        os.environ[name] = getpass(f"{name}: ")  # not saved in the notebook',
      ...pyBaseUrl(withLabel),
      ...collectorLines(p.collectorUrl),
      "",
      ...pyConstants(withLabel),
      ...pyHarnessConstants(harness),
    ]),
    code("agent", [
      ...(harness
        ? [
            ...(harness.outputMode && harness.outputMode !== "stdout"
              ? ["import json"]
              : []),
            "import shutil",
            "import subprocess",
            "import tempfile",
          ]
        : []),
      "from fi.platform import Client",
      "",
      "client = Client()",
      ...pyFetchRows(withLabel),
      'print(len(rows), "rows. The first one:", rows[0]["values"] if rows else None)',
      "",
      "",
      ...(harness ? pyHarnessRunAgent(harness) : PY_RUN_AGENT),
    ]),
    code("run", [
      "items = []",
      ...pyRunRows(withLabel),
      ...pyUpload(withLabel, { wait: true }),
      pyResultsUrl(withLabel),
      'print("Run:", result["run_id"], "Status:", result.get("status"))',
      'print("Results:", url)',
    ]),
  ];
  return `${JSON.stringify(
    {
      cells,
      metadata: {
        kernelspec: {
          display_name: "Python 3",
          language: "python",
          name: "python3",
        },
        language_info: { name: "python" },
      },
      nbformat: 4,
      nbformat_minor: 5,
    },
    null,
    1,
  )}\n`;
}
