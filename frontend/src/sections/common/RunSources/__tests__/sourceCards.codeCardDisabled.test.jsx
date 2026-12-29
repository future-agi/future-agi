// OME-403: Step 1 · Where does the run come from: Your code stays in the grid
// as an offered card that opens the script door panel (its Python or TypeScript
// line inside it, no loose sentence under the grid), and every offered card
// keeps its number key.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SourceCards from "../SourceCards";
import { availabilityOfReport } from "../runSourceAvailability";

vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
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

const YES = { available: true, reason: null };
const READY = availabilityOfReport({
  workspace_id: "00000000-0000-4000-8000-000000000001",
  sources: {
    prompt: YES,
    agent: YES,
    http: YES,
    traces: YES,
    a2a: {
      available: false,
      reason: "A2A experiments are not built in this release.",
    },
    mcp_tool: {
      available: false,
      reason: "MCP tool experiments are not built in this release.",
    },
  },
});

afterEach(cleanup);

const renderCards = (onPickCard = vi.fn()) =>
  render(
    <SourceCards
      datasetKind="rows"
      query=""
      onQuery={vi.fn()}
      onPickCard={onPickCard}
      onPickEntry={vi.fn()}
      availability={READY}
    />,
  );

describe("step 1 Your code card (OME-403 released script door)", () => {
  it("is an offered card in the grid with its line inside it", () => {
    const onPickCard = vi.fn();
    renderCards(onPickCard);
    const grid = screen.getByTestId("source-card-grid");
    const card = within(grid).getByTestId("source-card-code");
    expect(card).toHaveAccessibleName(/^Your code \(SDK \/ CLI\)/);
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(card).toHaveAttribute("tabindex", "0");
    expect(card).toHaveAttribute("aria-keyshortcuts", "6");
    expect(
      within(card).getByText("Your Python or TypeScript agent, any framework."),
    ).toBeVisible();
    expect(screen.queryByTestId("code-unavailable-line")).toBeNull();
    fireEvent.click(card);
    expect(onPickCard).toHaveBeenCalledWith("code", card);
  });

  it("leaves no loose line under the grid", () => {
    renderCards();
    const grid = screen.getByTestId("source-card-grid");
    expect(grid.nextElementSibling).toBeNull();
    expect(screen.getByTestId("source-cards")).not.toHaveTextContent(
      /isn.t available on this deployment/,
    );
  });

  it("keeps the number keys of the offered cards", () => {
    renderCards();
    const keys = [
      ...screen
        .getByTestId("source-card-grid")
        .querySelectorAll('[role="button"][aria-keyshortcuts]'),
    ].map((el) => [
      el.getAttribute("data-testid"),
      el.getAttribute("aria-keyshortcuts"),
    ]);
    expect(keys).toEqual([
      ["source-card-prompt", "1"],
      ["source-card-agent", "2"],
      ["source-card-running", "3"],
      ["source-card-harness", "4"],
      ["source-card-code", "6"],
    ]);
  });
});
