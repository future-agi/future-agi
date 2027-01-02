// Agent harness in a launch build: picking one opens the CLI | SDK flow
// (plus optional short script and Jupyter notebook downloads) with the full
// standalone runner collapsed, and never adds a run the server must start.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { availabilityOfReport } from "../runSourceAvailability";
import SourcePicker from "../SourcePicker";
import HarnessPaths from "../recipe/HarnessPaths";
import * as ScriptBlockMod from "../ScriptBlock";
import * as CopyButtonMod from "src/sections/common/ux/CopyButton";
import StartItBlock from "src/sections/develop-detail/Experiment/StartItBlock";
import { catalogEntry } from "../catalog";

const h = vi.hoisted(() => ({ availability: null }));
vi.mock("../useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => h.availability,
}));
vi.mock("../snippets/installCollector", () => ({
  useInstallCollectorUrl: () => "",
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const YES = { available: true, reason: null };
const props = {
  dataset: { id: "ds-1", name: "Tickets" },
  datasetKind: "rows",
  sdkContext: { dataset: { id: "ds-1", name: "Tickets", inputColumn: "body" } },
  onAddCard: vi.fn(),
  onAddR4: vi.fn(),
};
const open = (search = "") => {
  window.history.replaceState({}, "", `/dashboard/develop/ds-1${search}`);
  return render(<SourcePicker {...props} />);
};
const agentFile = () => screen.getByTestId("sdk-door-agent-file").textContent;

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  h.availability = availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: Object.fromEntries(
      ["prompt", "agent", "http", "a2a", "mcp_tool", "traces"].map((kind) => [
        kind,
        YES,
      ]),
    ),
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  setLaunchOverrideForTest(null);
});

describe("Agent harness", () => {
  it("opens on CLI | SDK with short script and notebook downloads, keeping the full runner collapsed", () => {
    open();
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-claude_code"));

    expect(screen.getByTestId("sdk-door-harness")).toHaveTextContent(
      "Future AGI does not start Claude Code",
    );
    expect(
      screen.getByTestId("sdk-door-way-cli").getAttribute("aria-pressed"),
    ).toBe("true");
    expect(screen.getByTestId("sdk-door-harness-install")).toHaveTextContent(
      "claude",
    );
    expect(screen.getByTestId("sdk-door-command")).toHaveTextContent(
      "fagi eval run --dataset-id ds-1 agent.py:target",
    );
    expect(screen.getByTestId("sdk-door-download-agent")).toBeInTheDocument();
    expect(screen.getByTestId("sdk-door-download-script")).toBeInTheDocument();
    expect(
      screen.getByTestId("sdk-door-download-notebook"),
    ).toBeInTheDocument();
    // No giant script wall on open; standalone runner stays collapsed.
    expect(document.body.textContent).not.toContain("run_and_upload");
    expect(document.querySelector("[data-lines]")).toBeNull();
    expect(props.onAddCard).not.toHaveBeenCalled();
    expect(props.onAddR4).not.toHaveBeenCalled();

    // SDK tab shows a short Python snippet (no TS toggle) using the harness CLI.
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    expect(screen.queryByTestId("sdk-door-lang")).toBeNull();
    const shortSdk = screen.getByTestId("sdk-door-script");
    expect(shortSdk.textContent).toContain('"claude"');
    expect(shortSdk.textContent).toContain('DATASET_ID = "ds-1"');
    expect(shortSdk.textContent).toContain('INPUT_COLUMN = "body"');
    expect(shortSdk.textContent).toContain("def _copy_workdir(src, dst):");
    expect(shortSdk.textContent).toContain(
      'tempfile.TemporaryDirectory(prefix="harness-")',
    );
    expect(shortSdk.textContent).toContain('not k.startswith("FI_")');
    expect(Number(shortSdk.getAttribute("data-lines"))).toBeLessThanOrEqual(80);
    expect(screen.getByTestId("sdk-door-command")).toHaveTextContent(
      "python run_experiment.py",
    );

    // Expanding the collapsed standalone disclosure reveals full agent.py + run_and_upload.py.
    const toggle = screen.getByTestId("sdk-door-standalone-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(agentFile()).toContain('"claude",');
    expect(agentFile()).toContain('INPUT_COLUMN = "body"');
    const standalone = screen.getByTestId("sdk-door-standalone-script").textContent;
    expect(standalone).toContain('DATASET_ID = "ds-1"');
    expect(standalone).toContain("set_global_tracer_provider=True");
    expect(screen.getByTestId("sdk-door-standalone-command")).toHaveTextContent(
      "python run_and_upload.py --agent agent.py:target",
    );
  });

  it("goes back to the list, and Your code itself stays as it was", () => {
    open();
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-codex_cli"));
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      '"codex"',
    );
    fireEvent.click(screen.getByTestId("sdk-door-back"));
    expect(screen.getByTestId("catalog-tile-codex_cli")).toBeInTheDocument();
    cleanup();

    open();
    fireEvent.click(screen.getByTestId("source-card-code"));
    fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
    expect(screen.getByTestId("sdk-door-lang")).toBeInTheDocument();
    expect(screen.queryByTestId("sdk-door-agent-file")).toBeNull();
    expect(screen.getByTestId("sdk-door-script").textContent).not.toContain(
      "set_global_tracer_provider",
    );
  });

  it("opens from a link that names the harness, and adds no run", async () => {
    open("?new_experiment=1&source=harness&entry=claude_code");
    await waitFor(() =>
      expect(screen.getByTestId("sdk-door-harness")).toHaveTextContent(
        "Future AGI does not start Claude Code",
      ),
    );
    expect(screen.getByTestId("sdk-door-harness-install")).toHaveTextContent(
      "claude",
    );
    expect(props.onAddCard).not.toHaveBeenCalled();
  });

  it("defaults to SDK when multiple tries are planned and warns if switched to CLI", () => {
    window.history.replaceState({}, "", "/dashboard/develop/ds-1");
    render(<SourcePicker {...props} tries={3} />);
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-claude_code"));
    expect(
      screen.getByTestId("sdk-door-way-sdk").getAttribute("aria-pressed"),
    ).toBe("true");
    expect(screen.getByTestId("sdk-door-script").textContent).toContain(
      "range(1, 4)",
    );
    fireEvent.click(screen.getByTestId("sdk-door-way-cli"));
    expect(screen.getByTestId("sdk-door-plan-note")).toBeInTheDocument();
  });

  it("reads per-card tries and picked rows from ids.run in HarnessPaths and blocks downloads on invalid custom commands", () => {
    render(
      <HarnessPaths
        entry={catalogEntry("claude_code")}
        form="upload"
        onForm={() => {}}
        ids={{
          datasetId: "ds-1",
          datasetName: "Tickets",
          rowIds: ["r1", "r2"],
          run: { trials: 3, rows: ["T1", "T2"] },
        }}
      />,
    );
    expect(
      screen.getByTestId("harness-paths-way-sdk").getAttribute("aria-pressed"),
    ).toBe("true");
    const code = screen.getByTestId("harness-paths-script").textContent;
    expect(code).toContain('ROW_IDS = ["r1", "r2"]');
    expect(code).toContain("range(1, 4)");
    fireEvent.click(screen.getByTestId("harness-paths-way-cli"));
    expect(screen.getByTestId("harness-paths-plan-note")).toBeInTheDocument();
    cleanup();

    render(
      <HarnessPaths
        entry={catalogEntry("custom_command")}
        form="upload"
        onForm={() => {}}
        ids={{ datasetId: "ds-1", datasetName: "Tickets" }}
        recipe={{ harness: "custom_command", command: '"" --task {task}' }}
      />,
    );
    expect(
      screen.getByTestId("harness-paths-invalid-command"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("harness-paths-download-agent")).toBeDisabled();
    expect(screen.getByTestId("harness-paths-download-script")).toBeDisabled();
    expect(
      screen.getByTestId("harness-paths-download-notebook"),
    ).toBeDisabled();
    fireEvent.click(screen.getByTestId("harness-paths-standalone-toggle"));
    expect(screen.getByTestId("copy-harness-script")).toBeDisabled();
  });

  it("picks custom input column like prompt_text, skips expected-role columns, and forwards rows/tries to standalone", () => {
    window.history.replaceState({}, "", "/dashboard/develop/ds-1");
    render(
      <SourcePicker
        {...props}
        tries={3}
        sdkContext={{
          dataset: {
            id: "ds-1",
            name: "Tickets",
            sample: {
              columns: [
                { name: "response_text", role: "expected" },
                { name: "ticket_ref" },
                { name: "prompt_text" },
                { name: "expected_output" },
              ],
              rows: [],
            },
          },
          experimentId: "exp-existing",
          rowIds: ["r1", "r2"],
          runName: "My custom exp",
        }}
      />,
    );
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-claude_code"));
    expect(
      screen.getByTestId("sdk-door-way-sdk").getAttribute("aria-pressed"),
    ).toBe("true");
    const sdk = screen.getByTestId("sdk-door-script").textContent;
    expect(sdk).toContain('INPUT_COLUMN = "prompt_text"');
    expect(sdk).toContain('EXPERIMENT_ID = "exp-existing"');
    expect(sdk).toContain('ROW_IDS = ["r1", "r2"]');
    expect(sdk).toContain('RUN_LABEL = "My custom exp"');
    fireEvent.click(screen.getByTestId("sdk-door-standalone-toggle"));
    expect(
      screen.getByTestId("sdk-door-standalone-command").textContent,
    ).toContain("--rows 'r1,r2' --trials 3");
    expect(screen.getByTestId("sdk-door-help").textContent).toContain(
      "--rows r1",
    );
    cleanup();

    // A dataset whose only column has role "expected" (even named "input" or "prompt")
    // must never leak that column into INPUT_COLUMN in CLI agent.py, SDK script, or standalone agent.py.
    for (const colName of ["input", "prompt"]) {
      const dlSpy = vi
        .spyOn(ScriptBlockMod, "downloadText")
        .mockImplementation(() => {});
      try {
        window.history.replaceState({}, "", "/dashboard/develop/ds-1");
        render(
          <SourcePicker
            {...props}
            sdkContext={{
              dataset: {
                id: "ds-1",
                name: "RefOnly",
                sample: {
                  columns: [{ name: colName, role: "expected" }],
                  rows: [],
                },
              },
            }}
          />,
        );
        fireEvent.click(screen.getByTestId("source-card-harness"));
        fireEvent.click(screen.getByTestId("catalog-tile-claude_code"));
        fireEvent.click(screen.getByTestId("sdk-door-download-agent"));
        const [, cliAgent] = dlSpy.mock.calls.at(-1);
        expect(cliAgent).toContain('INPUT_COLUMN = "YOUR_INPUT_COLUMN"');
        expect(cliAgent).not.toContain(`INPUT_COLUMN = "${colName}"`);
        fireEvent.click(screen.getByTestId("sdk-door-way-sdk"));
        const sdkScript = screen.getByTestId("sdk-door-script").textContent;
        expect(sdkScript).toContain('INPUT_COLUMN = "YOUR_INPUT_COLUMN"');
        expect(sdkScript).not.toContain(`INPUT_COLUMN = "${colName}"`);
        fireEvent.click(screen.getByTestId("sdk-door-standalone-toggle"));
        const standaloneAgent = agentFile();
        expect(standaloneAgent).toContain('INPUT_COLUMN = "YOUR_INPUT_COLUMN"');
        expect(standaloneAgent).not.toContain(`INPUT_COLUMN = "${colName}"`);
      } finally {
        dlSpy.mockRestore();
        cleanup();
      }
    }
  });

  it("StartItBlock never falls back to an excluded input column in Review", () => {
    const copySpy = vi
      .spyOn(CopyButtonMod, "copyText")
      .mockResolvedValue(true);
    try {
      const cards = [
        {
          r4: {
            kind: "harness",
            entryId: "claude_code",
            runName: "Claude Code",
            mode: "local",
            limits: { tries: 1 },
            reserved: { experimentId: "exp-1", runId: "run-1" },
            config: { harness: { id: "claude_code" } },
          },
        },
      ];
      const runs = [{ letter: "A", configIndex: 0, name: "Claude Code" }];
      render(
        <StartItBlock
          cards={cards}
          runs={runs}
          ordinal={1}
          ctx={{
            datasetId: "ds-1",
            datasetName: "RefOnly",
            inputColumn: null,
            columns: [{ name: "input", role: "expected" }],
          }}
        />,
      );
      fireEvent.click(screen.getByTestId("start-it-copy-script"));
      const [copied] = copySpy.mock.calls.at(-1);
      expect(copied).toContain('INPUT_COLUMN = "YOUR_INPUT_COLUMN"');
      expect(copied).not.toContain('INPUT_COLUMN = "input"');
    } finally {
      copySpy.mockRestore();
    }
  });
});
