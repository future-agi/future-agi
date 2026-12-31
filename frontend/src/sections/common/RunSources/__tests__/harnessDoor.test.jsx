// Agent harness in a launch build: picking one opens the script that runs it on
// the customer's machine, and never adds a run the server would have to start.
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
  it("opens a harness's agent.py beside the runner that uploads its answers", () => {
    open();
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-claude_code"));

    expect(screen.getByTestId("sdk-door-harness")).toHaveTextContent(
      "Future AGI does not start Claude Code",
    );
    expect(agentFile()).toContain('"claude",');
    expect(agentFile()).toContain('INPUT_COLUMN = "body"');
    const script = screen.getByTestId("sdk-door-script").textContent;
    expect(script).toContain('DATASET_ID = "ds-1"');
    // agent.py records the CLI's steps through the runner's tracer.
    expect(script).toContain("set_global_tracer_provider=True");
    expect(screen.getByTestId("sdk-door-command")).toHaveTextContent(
      "python run_and_upload.py --agent agent.py:target",
    );
    expect(screen.getByTestId("sdk-door-harness-install")).toHaveTextContent(
      "claude",
    );
    // Its agent.py is Python: there is no language to choose.
    expect(screen.queryByTestId("sdk-door-lang")).toBeNull();
    expect(props.onAddCard).not.toHaveBeenCalled();
    expect(props.onAddR4).not.toHaveBeenCalled();
  });

  it("goes back to the list, and Your code itself stays as it was", () => {
    open();
    fireEvent.click(screen.getByTestId("source-card-harness"));
    fireEvent.click(screen.getByTestId("catalog-tile-codex_cli"));
    expect(agentFile()).toContain('"codex",');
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
    await waitFor(() => expect(agentFile()).toContain('"claude",'));
    expect(props.onAddCard).not.toHaveBeenCalled();
  });
});
