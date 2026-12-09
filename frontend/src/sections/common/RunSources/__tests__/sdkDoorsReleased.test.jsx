// OME-403: the Your code and Upload results doors open through the single
// release switch (SDK_RUN_COMMANDS_PUBLISHED = true) and present the working
// run_and_upload.py / run_and_upload.ts script flows with published installs.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SourcePicker from "../SourcePicker";
import SourceCards from "../SourceCards";
import { usePickerUi } from "../pickerUi";
import { heldEntriesFor, tileUnavailableReason } from "../catalog";
import * as sdkRunner from "src/sections/develop-detail/Experiment/sdkRunner";

const harness = vi.hoisted(() => ({ url: {}, setUrl: vi.fn() }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("../useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => undefined,
}));
vi.mock("src/sections/common/ux/viewState", async (importOriginal) => ({
  ...(await importOriginal()),
  useViewUrlState: () => [harness.url, harness.setUrl],
}));
vi.mock("src/sections/common/ux/useShortcuts", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => {},
  openShortcutSheet: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../BundledIcon", () => ({ default: () => null }));
vi.mock("../SourceLogo", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/common/Connect/ConnectionPill",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) => (
    <span data-tooltip-title={typeof title === "string" ? title : undefined}>
      {children}
    </span>
  ),
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ children }) => children,
}));
/* eslint-enable react/prop-types */
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("../graphModels-g2", async (importOriginal) => ({
  ...(await importOriginal()),
  useGraphModels: () => ({ data: {}, isLoading: false }),
  withGraphModels: (graphs) => graphs,
}));
vi.mock("../SourceConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="source-config">Continue</div>,
}));

const CTX = {
  dataset: { id: "0b6f3f1e-1111-4222-8333-444455556666", name: "Tickets" },
  evals: ["Tone"],
  experimentId: "7d1c2b3a-aaaa-4bbb-8ccc-ddddeeeeffff",
  runName: "Support bot",
};

beforeEach(() => {
  harness.url = {};
  harness.setUrl.mockReset();
  usePickerUi.setState({ deepEntry: null });
});
afterEach(() => {
  cleanup();
  delete window.__FUTURE_AGI_CONFIG__;
});

function mountPicker() {
  const onAddCard = vi.fn();
  const onAddR4 = vi.fn();
  render(
    <div role="dialog" aria-label="New experiment" tabIndex={-1}>
      <SourcePicker
        datasetKind="rows"
        runLabel="#1A"
        onAddCard={onAddCard}
        onAddR4={onAddR4}
        sdkContext={CTX}
      />
    </div>,
  );
  return { onAddCard, onAddR4 };
}

describe("OME-403: released script doors in Run Sources", () => {
  it("enables the publish switch and offers Your code and Upload results by default", () => {
    expect(sdkRunner.SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    expect(heldEntriesFor("running")).toEqual([]);
  });

  it("Your code opens SdkDoorPanel with the published install line, run_and_upload.py script and runnable command", () => {
    const { onAddCard, onAddR4 } = mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));

    const panel = screen.getByTestId("sdk-door-code");
    expect(screen.queryByTestId("your-code-runner")).toBeNull();
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      "pip install -U futureagi fi-instrumentation-otel requests",
    );
    expect(screen.getByTestId("sdk-door-credentials").textContent).toMatch(
      /FI_API_KEY.*FI_SECRET_KEY.*the script/i,
    );
    expect(screen.getByTestId("sdk-door-command").textContent).toBe(
      "python run_and_upload.py --agent agent.py:target",
    );

    const script = screen.getByTestId("sdk-door-script");
    expect(script.textContent).toContain(`DATASET_ID = "${CTX.dataset.id}"`);
    expect(script.textContent).toContain(
      `EXPERIMENT_ID = "${CTX.experimentId}"`,
    );
    expect(script.textContent).toContain("/model-hub/experiment-runs/");
    expect(
      within(panel).getByRole("button", { name: "Download run_and_upload.py" }),
    ).toBeInTheDocument();
    expect(onAddCard).not.toHaveBeenCalled();
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("Upload results is offered directly and adds an external run card", () => {
    harness.url = { src: "running" };
    const { onAddCard, onAddR4 } = mountPicker();

    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).not.toHaveAttribute("aria-disabled");
    fireEvent.click(tile);

    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("switches to TypeScript with @traceai/fi-core and run_and_upload.ts without @future-agi/sdk", () => {
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));

    fireEvent.click(screen.getByTestId("sdk-door-lang-typescript"));
    expect(screen.getByTestId("sdk-door-install").textContent).toBe(
      "npm i @traceai/fi-core @opentelemetry/api tsx",
    );
    expect(screen.getByTestId("sdk-door-command").textContent).toBe(
      "npx tsx run_and_upload.ts --agent src/app.ts:target",
    );
    const script = screen.getByTestId("sdk-door-script").textContent;
    expect(script).toContain("@traceai/fi-core");
    expect(script).toContain("/model-hub/experiment-runs/");
    expect(script).not.toContain("@future-agi/sdk");
    expect(script).not.toContain("0.4.0");
  });

  it("describes the Your code door tooltip as the script rather than a CLI command", () => {
    render(
      <SourceCards
        datasetKind="rows"
        recommended={null}
        wide
        query=""
        onQuery={() => {}}
        searchRef={{ current: null }}
        onPickCard={() => {}}
        onPickEntry={() => {}}
        availability={undefined}
      />,
    );
    const card = screen.getByTestId("source-card-code");
    const tip = card
      .closest("[data-tooltip-title]")
      ?.getAttribute("data-tooltip-title");
    expect(tip).toMatch(/the script/i);
    expect(tip).not.toMatch(/futureagi-py|futureagi run/i);
  });

  it("never names 0.9.0, 0.4.0, futureagi[experiments] or futureagi-py in open door flows", () => {
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));
    const pyText = screen.getByTestId("sdk-door-code").textContent;
    fireEvent.click(screen.getByTestId("sdk-door-lang-typescript"));
    const tsText = screen.getByTestId("sdk-door-code").textContent;

    for (const text of [pyText, tsText]) {
      expect(text).not.toContain("0.9.0");
      expect(text).not.toContain("0.4.0");
      expect(text).not.toContain("futureagi[experiments]");
      expect(text).not.toContain("futureagi-py");
      expect(text).not.toMatch(/\bfutureagi run\b/);
    }
  });
});
