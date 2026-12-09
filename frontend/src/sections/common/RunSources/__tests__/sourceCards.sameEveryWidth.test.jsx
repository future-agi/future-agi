// Step 1 of New experiment reads the same at 390 px and at 1440 px: one
// search placeholder with no count of ways (a count of every way behind the
// cards read as wrong next to the five cards shown), and the cards in the
// same order and the same two-column grid.
import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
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
// A workspace that runs prompts, agent graphs, endpoints and traces.
const ready = () =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: { available: false, reason: "A2A experiments are not built." },
      mcp_tool: {
        available: false,
        reason: "MCP tool experiments are not built.",
      },
      traces: YES,
    },
  });

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: max ? width <= Number(max[1]) : false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};
afterEach(() => {
  cleanup();
  setViewport(1440);
});

// What step 1 shows at `width` (the picker passes `wide` from its own width).
const stepOneAt = (width) => {
  setViewport(width);
  render(
    <SourceCards
      datasetKind="rows"
      wide={width >= 600}
      sameColumns
      query=""
      onQuery={vi.fn()}
      onPickCard={vi.fn()}
      onPickEntry={vi.fn()}
      availability={ready()}
    />,
  );
  const grid = screen.getByTestId("source-card-grid");
  const seen = {
    placeholder: screen
      .getByTestId("source-search")
      .getAttribute("placeholder"),
    cards: [
      ...grid.querySelectorAll('[role="button"][data-testid^="source-card-"]'),
    ].map((el) => el.getAttribute("data-testid")),
  };
  cleanup();
  return seen;
};

describe("step 1 at 390 px and 1440 px", () => {
  it("shows one search placeholder with no count of ways", () => {
    const wide = stepOneAt(1440);
    const phone = stepOneAt(390);
    expect(wide.placeholder).toBe("Search ways to run, prompts, models");
    expect(phone.placeholder).toBe(wide.placeholder);
    expect(wide.placeholder).not.toMatch(/\d/);
  });

  it("shows the cards in the same order", () => {
    const wide = stepOneAt(1440);
    const phone = stepOneAt(390);
    expect(wide.cards.length).toBeGreaterThan(0);
    expect(phone.cards).toEqual(wide.cards);
  });
});
