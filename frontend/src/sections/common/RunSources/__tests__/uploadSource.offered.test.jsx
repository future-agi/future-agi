// Upload results is offered in the New experiment picker (under Already
// running and in search) and adds an external upload run card when picked.
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SourcePicker from "../SourcePicker";
import {
  CATALOG,
  allEntries,
  catalogEntry,
  entriesFor,
  heldEntriesFor,
  isOffered,
  searchCatalog,
  searchHeldEntries,
  tileUnavailableReason,
} from "../catalog";
import { usePickerUi } from "../pickerUi";
import { availabilityOfReport } from "../runSourceAvailability";

const harness = vi.hoisted(() => ({
  url: {},
  setUrl: vi.fn(),
  availability: null,
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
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
const ready = () =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: {
        available: false,
        reason: "A2A experiments are not built in this release.",
      },
      mcp_tool: {
        available: false,
        reason: "MCP tool experiments are not built in this release.",
      },
      traces: YES,
    },
  });

beforeEach(() => {
  vi.useFakeTimers();
  harness.url = {};
  harness.availability = ready();
  harness.setUrl.mockReset();
  usePickerUi.setState({ deepEntry: null });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function mount() {
  const onAddCard = vi.fn();
  const onAddR4 = vi.fn();
  render(
    <div role="dialog" aria-label="New experiment" tabIndex={-1}>
      <SourcePicker
        datasetKind="rows"
        onAddCard={onAddCard}
        onAddR4={onAddR4}
      />
    </div>,
  );
  return { onAddCard, onAddR4 };
}

describe("Upload results in the run-source catalog and picker", () => {
  it("is offered in the catalog and no longer held", () => {
    expect(isOffered("upload")).toBe(true);
    expect(CATALOG.running.map((e) => e.id)).toContain("upload");
    expect(allEntries().map((e) => e.id)).toContain("upload");
    expect(entriesFor("running").map((e) => e.id)).toContain("upload");
    expect(heldEntriesFor("running").some((e) => e.id === "upload")).toBe(
      false,
    );
    expect(searchHeldEntries("upload")).toEqual([]);
    expect(searchCatalog("upload").map((e) => e.id)).toContain("upload");
    expect(tileUnavailableReason(catalogEntry("upload"), ready())).toBeNull();
  });

  it("appears enabled behind Already running and adds an external card on click", () => {
    harness.url = { src: "running" };
    const { onAddCard, onAddR4 } = mount();
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).toBeVisible();
    expect(within(tile).getByText("Upload results")).toBeVisible();
    expect(tile).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(tile);
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
    expect(onAddR4).not.toHaveBeenCalled();
  });

  it("is pickable from step-1 search with Enter", () => {
    const { onAddCard } = mount();
    const box = screen.getByRole("textbox", { name: "Search ways to run" });
    fireEvent.change(box, { target: { value: "upload" } });
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).toBeVisible();
    expect(tile).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
  });

  it("adds an external card from a deep link to entry=upload", () => {
    harness.url = { new_experiment: "1", entry: "upload" };
    const { onAddCard } = mount();
    act(() => vi.advanceTimersByTime(500));
    expect(onAddCard).toHaveBeenCalledExactlyOnceWith("external");
  });
});
