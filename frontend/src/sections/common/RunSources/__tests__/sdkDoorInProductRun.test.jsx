// OME-403: SDK door texts omit "isn't on PyPI yet", open SdkDoorPanel when
// SDK_RUN_COMMANDS_PUBLISHED is true (default), offer the in-product run via
// inAppCardFor (following stepCardShown + availability and omitting the action
// when no in-app card is available), and keep the publish switch and prerelease
// gate intact when turned off.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({ published: undefined }));
vi.mock(
  "src/sections/develop-detail/Experiment/sdkRunner",
  async (importOriginal) => {
    const real = await importOriginal();
    const opts = () =>
      gate.published === undefined ? undefined : { published: gate.published };
    return {
      ...real,
      sdkCommandsAvailable: (o) => real.sdkCommandsAvailable(o ?? opts()),
      sdkInstallInfo: (o) => real.sdkInstallInfo(o ?? opts()),
    };
  },
);

import SourcePicker from "../SourcePicker";
import YourCodeRunnerPanel from "../YourCodeRunnerPanel";
import { usePickerUi } from "../pickerUi";
import { availabilityOfReport } from "../runSourceAvailability";
import * as sdkRunner from "src/sections/develop-detail/Experiment/sdkRunner";

const harness = vi.hoisted(() => ({
  url: {},
  setUrl: vi.fn(),
  kindMenuShown: true,
  availability: undefined,
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) =>
    id === "exp.new.kindMenu" ? harness.kindMenuShown : true,
}));
vi.mock("../useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => harness.availability,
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
  default: ({ children }) => children,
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

const YES = { available: true, reason: null };
const NO = (reason) => ({ available: false, reason });
const ready = (sources = {}) =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: NO("A2A experiments are not built in this release."),
      mcp_tool: NO("MCP tool experiments are not built in this release."),
      ...sources,
    },
  });

const CTX = {
  dataset: { id: "0b6f3f1e-1111-4222-8333-444455556666", name: "Tickets" },
  evals: ["Tone"],
  experimentId: "7d1c2b3a-aaaa-4bbb-8ccc-ddddeeeeffff",
  runName: "Support bot",
};
const HEX = "0123456789abcdef".repeat(4);
const WHEEL = `https://staging.example/sdk/futureagi-0.8.0rc1-py3-none-any.whl#sha256=${HEX}`;

beforeEach(() => {
  gate.published = undefined;
  harness.url = {};
  harness.setUrl.mockReset();
  harness.kindMenuShown = true;
  harness.availability = undefined;
  usePickerUi.setState({ deepEntry: null });
});
afterEach(() => {
  cleanup();
  delete window.__FUTURE_AGI_CONFIG__;
});

function mountPicker(datasetKind = "rows") {
  const onAddCard = vi.fn();
  const onAddR4 = vi.fn();
  render(
    <div role="dialog" aria-label="New experiment" tabIndex={-1}>
      <SourcePicker
        datasetKind={datasetKind}
        runLabel="#1A"
        onAddCard={onAddCard}
        onAddR4={onAddR4}
        sdkContext={CTX}
      />
    </div>,
  );
  return { onAddCard, onAddR4 };
}

describe("SDK door copy and in-product run handoff", () => {
  it("omits PyPI wording, keeps fallback guidance wording clean, and preserves the publish switch and prerelease gate", () => {
    for (const line of [
      sdkRunner.SDK_NOT_PUBLISHED_LINE,
      sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE,
    ]) {
      expect(line).not.toMatch(/isn't on PyPI yet/i);
      expect(line).not.toMatch(/\bPyPI\b/i);
      expect(line).toMatch(/Your code/);
      expect(line).toMatch(/script/);
      expect(line).toMatch(/Python 3/);
      expect(line).toMatch(/packages in its install line/);
      expect(line).toMatch(/uploads the results itself/);
    }
    expect(sdkRunner.SDK_NOT_PUBLISHED_LINE).toMatch(
      /Run an experiment here in Future AGI/,
    );
    expect(
      sdkRunner.SDK_NOT_PUBLISHED_LINE.indexOf("Run an experiment here"),
    ).toBeLessThan(sdkRunner.SDK_NOT_PUBLISHED_LINE.indexOf("Your code"));
    expect(sdkRunner.SDK_UPLOAD_NEEDS_CLI_LINE).not.toMatch(
      /Run an experiment here/i,
    );
    // OME-403: default switch is on; turning it off still gates on RC wheel.
    expect(sdkRunner.SDK_RUN_COMMANDS_PUBLISHED).toBe(true);
    expect(sdkRunner.sdkCommandsAvailable()).toBe(true);
    expect(sdkRunner.sdkCommandsAvailable({ published: false })).toBe(false);
    window.__FUTURE_AGI_CONFIG__ = { VITE_SDK_PRERELEASE_INSTALL: WHEEL };
    expect(sdkRunner.sdkCommandsAvailable({ published: false })).toBe(true);
  });

  it("offers a Run an experiment here button in SdkDoorPanel that starts the in-product run", () => {
    const { onAddCard, onAddR4 } = mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));

    const panel = screen.getByTestId("sdk-door-code");
    expect(panel.textContent).not.toMatch(/isn't on PyPI yet/i);

    const runInApp = within(panel).getByTestId("sdk-door-run-in-app");
    expect(runInApp).toHaveTextContent("Run an experiment here");
    fireEvent.click(runInApp);

    expect(screen.queryByTestId("sdk-door-code")).toBeNull();
    expect(onAddCard).toHaveBeenCalledTimes(1);
    expect(onAddCard.mock.calls[0][0]).toBe("prompt");
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("opens Upload results in Already running and keeps Run an experiment here when the gate is off", () => {
    harness.url = { src: "running" };
    const released = mountPicker();
    const openTile = screen.getByTestId("catalog-tile-upload");
    expect(openTile).not.toHaveAttribute("aria-disabled");
    fireEvent.click(openTile);
    const panel = screen.getByTestId("sdk-door-upload");
    fireEvent.click(within(panel).getByTestId("sdk-door-run-in-app"));
    expect(released.onAddCard).toHaveBeenCalledTimes(1);
    expect(released.onAddCard.mock.calls[0][0]).toBe("prompt");

    cleanup();
    gate.published = false;
    harness.url = { src: "running" };
    const { onAddCard } = mountPicker();
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile.textContent).not.toMatch(/isn't on PyPI yet/i);
    expect(tile.textContent.match(/Run an experiment here/g)).toHaveLength(1);

    const runInApp = within(tile).getByTestId("catalog-tile-run-in-app-upload");
    expect(runInApp).toHaveTextContent("Run an experiment here");
    fireEvent.click(runInApp);

    expect(harness.setUrl).toHaveBeenCalledWith(
      expect.objectContaining({ src: null }),
    );
    expect(onAddCard).toHaveBeenCalledTimes(1);
    expect(onAddCard.mock.calls[0][0]).toBe("prompt");
  });

  it("falls back to prompt on a task suite when the agent card is hidden", () => {
    harness.kindMenuShown = false;
    const { onAddCard } = mountPicker("task_suite");
    fireEvent.click(screen.getByTestId("source-card-code"));
    fireEvent.click(screen.getByTestId("sdk-door-run-in-app"));

    expect(onAddCard).toHaveBeenCalledTimes(1);
    expect(onAddCard.mock.calls[0][0]).toBe("prompt");

    cleanup();
    gate.published = false;
    harness.url = { src: "running" };
    const upload = mountPicker("task_suite");
    fireEvent.click(screen.getByTestId("catalog-tile-run-in-app-upload"));
    expect(upload.onAddCard).toHaveBeenCalledTimes(1);
    expect(upload.onAddCard.mock.calls[0][0]).toBe("prompt");
  });

  it("omits the Run an experiment here action when no in-app card is available", () => {
    harness.availability = ready({
      prompt: NO("Prompt runs are unavailable on this server."),
      agent: NO("Agent graph runs are unavailable on this server."),
    });
    mountPicker();
    fireEvent.click(screen.getByTestId("source-card-code"));

    expect(screen.getByTestId("sdk-door-code")).toBeInTheDocument();
    expect(screen.queryByTestId("sdk-door-run-in-app")).toBeNull();

    cleanup();
    gate.published = false;
    harness.url = { src: "running" };
    mountPicker();
    expect(screen.getByTestId("catalog-tile-upload")).toBeInTheDocument();
    expect(screen.queryByTestId("catalog-tile-run-in-app-upload")).toBeNull();
  });

  it("links Run an experiment here to the dataset experiment entry when rendered standalone", () => {
    render(<YourCodeRunnerPanel context={CTX} />);

    const link = screen.getByTestId("your-code-run-in-app");
    expect(link).toHaveTextContent("Run an experiment here");
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/develop/${CTX.dataset.id}?tab=experiments&new_experiment=1`,
    );
  });
});
