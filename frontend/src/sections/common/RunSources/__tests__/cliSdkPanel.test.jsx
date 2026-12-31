// Your code never hands over a script first: it opens on one-line CLI commands,
// the SDK snippet is one click away, the short script and the notebook are
// optional, and the full runner stays closed until someone opens it.
import React from "react";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SdkDoorPanel from "../SdkDoorPanel";
import YourCodeRunnerPanel from "../YourCodeRunnerPanel";
import PathTabs from "../PathTabs";
import CiConfig from "../CiConfig";
import { catalogEntry } from "../catalog";
import { SDK_INSTALL_LINE } from "src/sections/develop-detail/Experiment/sdkRunner";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../recipe/useScriptIds", () => ({
  default: (dataset, ids) => ({
    datasetId: dataset?.id,
    datasetName: dataset?.name,
    inputColumn: "question",
    ...ids,
  }),
}));

const CTX = {
  dataset: { id: "ds-1", name: "Support tickets", inputColumn: "question" },
  experimentId: "exp-1",
  runLabel: "#1A",
  evals: ["Tone"],
};
const text = (id) => screen.getByTestId(id).textContent;
const click = (id) => fireEvent.click(screen.getByTestId(id));

/** What a click on a download button saves: [{name, type, text}]. */
function catchDownloads() {
  const saved = [];
  let blob;
  vi.spyOn(URL, "createObjectURL").mockImplementation((b) => {
    blob = b;
    return "blob:test";
  });
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
    function clickLink() {
      saved.push({ name: this.download, type: blob.type, blob });
    },
  );
  return saved;
}
const textOf = (blob) =>
  new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.readAsText(blob);
  });

URL.createObjectURL ??= () => "";
URL.revokeObjectURL ??= () => {};
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe.each([
  [
    "SdkDoorPanel",
    "sdk-door",
    () => <SdkDoorPanel door="code" context={CTX} />,
  ],
  [
    "YourCodeRunnerPanel",
    "your-code",
    () => <YourCodeRunnerPanel context={CTX} />,
  ],
])("%s", (_name, id, panel) => {
  it("opens on the CLI with commands filled in and no script on the page", () => {
    render(panel());
    expect(
      screen.getByTestId(`${id}-way-cli`).getAttribute("aria-pressed"),
    ).toBe("true");
    expect(text(`${id}-install`)).toBe("npm i -g @future-agi/cli");
    expect(text(`${id}-sign-in`)).toMatch(/^fagi auth login/);
    expect(text(`${id}-credentials`)).toMatch(/newer than 0\.3\.1/);
    expect(text(`${id}-credentials`)).toContain(
      "On an older release, use the standalone script below.",
    );
    expect(text(`${id}-command`)).toBe(
      "fagi eval run --dataset-id ds-1 --experiment-id exp-1 agent.py:target",
    );
    expect(text(`${id}-cli-python-install`)).toBe("pip install -U futureagi");
    expect(text(`${id}-cli-platform`)).toMatch(
      /^fagi experiments run --dataset ds-1 --name '#1A' .*--eval Tone --wait$/,
    );
    expect(text(`${id}-cli-upload`)).toBe(
      "fagi experiments upload --file results.jsonl --dataset ds-1 --experiment-id exp-1 --wait",
    );
    expect(document.body.textContent).not.toMatch(
      /run_and_upload|import requests/,
    );
    expect(document.querySelector("[data-lines]")).toBeNull();
  });

  it("shows the short snippet one click away, in Python and TypeScript", () => {
    render(panel());
    click(`${id}-way-sdk`);
    expect(text(`${id}-install`)).toBe("pip install -U futureagi");
    const lines = () =>
      Number(screen.getByTestId(`${id}-script`).getAttribute("data-lines"));
    expect(text(`${id}-script`)).toContain('DATASET_ID = "ds-1"');
    expect(lines()).toBeLessThanOrEqual(35);
    expect(text(`${id}-command`)).toBe("python run_experiment.py");
    click(`${id}-lang-typescript`);
    expect(text(`${id}-install`)).toBe("npm i @future-agi/sdk@latest");
    expect(text(`${id}-script`)).toContain('const DATASET_ID = "ds-1";');
    expect(lines()).toBeLessThanOrEqual(45);
    expect(text(`${id}-command`)).toBe("npx tsx run_experiment.ts");
    expect(document.body.textContent).not.toContain("run_and_upload");
  });

  it("offers the short script and the notebook as files", async () => {
    const saved = catchDownloads();
    render(panel());
    click(`${id}-download-script`);
    click(`${id}-download-notebook`);
    click(`${id}-way-sdk`);
    click(`${id}-lang-typescript`);
    click(`${id}-download-script`);
    expect(saved.map((f) => f.name)).toEqual([
      "run_experiment.py",
      "run_experiment_support_tickets.ipynb",
      "run_experiment.ts",
    ]);
    expect(saved[1].type).toBe("application/x-ipynb+json");
    expect(await textOf(saved[0].blob)).toContain(
      "from fi.platform import Client",
    );
    const nb = JSON.parse(await textOf(saved[1].blob));
    expect([nb.nbformat, nb.nbformat_minor]).toEqual([4, 5]);
    expect(await textOf(saved[1].blob)).toContain("ds-1");
  });

  it("keeps the full runner behind a closed section", () => {
    render(panel());
    const toggle = screen.getByTestId(`${id}-standalone-toggle`);
    expect(toggle).toHaveTextContent("Need a standalone script without SDK?");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(text(`${id}-standalone`)).toContain("/model-hub/experiment-runs/");
    expect(text(`${id}-standalone`)).toContain("python run_and_upload.py");
  });
});

describe("SdkDoorPanel", () => {
  it("gives the full runner its own install line, collector hint and TypeScript file", () => {
    render(
      <SdkDoorPanel
        door="code"
        context={{ ...CTX, collectorUrl: "http://localhost:4318" }}
      />,
    );
    click("sdk-door-standalone-toggle");
    expect(text("sdk-door-standalone-install")).toBe(SDK_INSTALL_LINE);
    expect(text("sdk-door-standalone-traces")).toContain(
      "Traces go to http://localhost:4318",
    );
    click("sdk-door-way-sdk");
    click("sdk-door-lang-typescript");
    expect(text("sdk-door-standalone-command")).toBe(
      "npx tsx run_and_upload.ts --agent src/app.ts:target",
    );
    expect(text("sdk-door-standalone-traces")).toContain(
      "Traces go to http://localhost:4318",
    );
  });
  it("puts the upload command first for Upload results", () => {
    render(<SdkDoorPanel door="upload" context={CTX} />);
    const upload = screen.getByTestId("sdk-door-cli-upload");
    const run = screen.getByTestId("sdk-door-command");
    expect(
      upload.compareDocumentPosition(run) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(text("sdk-door-cli-results-format")).toMatch(/row_id/);
  });
});

describe("PathTabs", () => {
  const tabs = (entryId, props = {}) => (
    <PathTabs
      entry={catalogEntry(entryId)}
      form="upload"
      lang={catalogEntry(entryId).languages[0]}
      onLang={() => {}}
      ids={{
        datasetId: "ds-1",
        datasetName: "Support tickets",
        runId: "run-1",
      }}
      status={<div data-testid="status" />}
      {...props}
    />
  );
  it("offers CLI and SDK, says which was picked and keeps the live status in view", () => {
    const onView = vi.fn();
    render(tabs("langgraph", { onView }));
    expect(screen.getByTestId("run-way-cli")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(text("path-command")).toBe(
      "fagi eval run --dataset-id ds-1 --run-id run-1 agent.py:target",
    );
    expect(screen.getByTestId("status")).toBeInTheDocument();
    expect(screen.queryByTestId("run-script-steps")).toBeNull();
    click("run-way-sdk");
    expect(onView).toHaveBeenCalledWith("code");
    expect(text("path-script")).toContain('RUN_ID = "run-1"');
    expect(screen.getByTestId("status")).toBeInTheDocument();
  });
  it("opens a TypeScript-only agent on the SDK (the CLI runs Python)", () => {
    render(tabs("mastra"));
    expect(screen.getByTestId("run-way-sdk")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(text("path-install")).toBe("npm i @future-agi/sdk@latest");
  });
  it("opens the full runner's steps for the footer, but not for the run status", () => {
    const { rerender } = render(tabs("langgraph"));
    rerender(tabs("langgraph", { reveal: { id: "run", nonce: 1 } }));
    expect(screen.queryByTestId("run-script-steps")).toBeNull();
    rerender(tabs("langgraph", { reveal: { id: "save", nonce: 2 } }));
    expect(screen.getByTestId("run-script-steps")).toBeInTheDocument();
    expect(screen.getByTestId("download-runner")).toBeInTheDocument();
  });
  it("says which settings the short ways leave out", () => {
    render(
      tabs("langgraph", {
        ids: {
          datasetId: "ds-1",
          tries: 3,
          run: { limits: { maxCostUsd: 2 } },
        },
      }),
    );
    expect(text("short-way-gaps")).toMatch(/tries and cost cap/);
  });
});

describe("CiConfig", () => {
  const ci = (entryId, props = {}) => (
    <CiConfig
      entry={catalogEntry(entryId)}
      dataset={{ id: "ds-1", name: "Support tickets" }}
      ids={{ runLabel: "#4A", runId: "run-1" }}
      {...props}
    />
  );
  // a file over 40 lines is folded: open it first
  const yaml = () => {
    const more = screen.queryByRole("button", { name: /^Show all \d+ lines$/ });
    if (more) fireEvent.click(more);
    return text("ci-yaml");
  };
  it("runs fagi by default and asks for the agent file alone", () => {
    render(ci("langgraph"));
    expect(yaml()).toContain("fagi eval run --json --dataset-id ds-1");
    expect(yaml()).not.toContain("run_and_upload");
    expect(
      screen.getAllByTestId("ci-commit-download").map((b) => b.textContent),
    ).toEqual(["Download agent.py"]);
    expect(text("ci-platform-command")).toMatch(/^fagi experiments run /);
  });
  it("starts on the short script where fagi cannot run the agent", () => {
    render(ci("mastra"));
    expect(yaml()).toContain("npx tsx run_experiment.ts");
    expect(
      screen.getAllByTestId("ci-commit-download").map((b) => b.textContent),
    ).toEqual(["Download run_experiment.ts"]);
    cleanup();
    render(ci("langgraph", { limits: { tries: 3 } }));
    expect(yaml()).toContain("python run_experiment.py");
  });
  it("keeps the full runner for who picks it, and for a harness", () => {
    render(ci("langgraph", { value: { ci: { runner: "standalone" } } }));
    expect(yaml()).toContain("python run_and_upload.py --agent");
    cleanup();
    render(ci("claude_code"));
    expect(screen.queryByTestId("ci-runner")).toBeNull();
    expect(yaml()).toContain("python run_harness_and_upload.py");
    expect(text("ci-harness-upload-command")).toBe(
      "fagi experiments upload --file results.jsonl --run-id run-1 --wait",
    );
    expect(screen.getByTestId("ci-harness-download-script")).toBeEnabled();
    expect(screen.getByTestId("ci-harness-download-notebook")).toBeEnabled();
    expect(screen.queryByTestId("ci-commit-download")).toBeNull();
    click("ci-harness-standalone-toggle");
    expect(
      screen.getAllByTestId("ci-commit-download").map((b) => b.textContent),
    ).toEqual(["Download run_harness_and_upload.py"]);
  });
  it("never starts a second run from a harness's own CI step", async () => {
    render(ci("claude_code", { ids: { runLabel: "#4A" } }));
    expect(text("ci-harness-upload-command")).toBe(
      'fagi experiments upload --file results.jsonl --run-id "$FI_RUN_ID" --wait',
    );
    expect(text("ci-harness-run-id")).toContain(
      "FI_RUN_ID: ${{ vars.FI_RUN_ID }}",
    );
    const { shortScript } = await import("../snippets/sdkShort");
    const code = shortScript({ datasetId: "ds-1", runIdEnv: "FI_RUN_ID" }).code;
    expect(code).toContain('RUN_ID = os.environ["FI_RUN_ID"]');
    cleanup();
    render(ci("claude_code"));
    expect(screen.queryByTestId("ci-harness-run-id")).toBeNull();
  });
});
