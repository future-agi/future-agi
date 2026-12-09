// E756-6: The source picker card reads "Agent" and unavailable cards visibly
// explain why they cannot be picked (with aria-disabled and aria-describedby).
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
import { RUN_SOURCE_CARDS, searchStepCards, stepWayNames } from "../catalog";
import {
  LOADING_AVAILABILITY,
  availabilityOfReport,
} from "../runSourceAvailability";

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
const NO = (reason) => ({ available: false, reason });
const WORKSPACE = "00000000-0000-4000-8000-000000000001";

const READY = availabilityOfReport({
  workspace_id: WORKSPACE,
  sources: {
    prompt: YES,
    agent: YES,
    http: YES,
    a2a: NO("A2A experiments are not built in this release."),
    mcp_tool: NO("MCP tool experiments are not built in this release."),
  },
});

afterEach(cleanup);

function mountCards(availability = READY, onPickCard = vi.fn()) {
  render(
    <SourceCards
      datasetKind="rows"
      query=""
      onQuery={vi.fn()}
      onPickCard={onPickCard}
      onPickEntry={vi.fn()}
      availability={availability}
    />,
  );
  return { onPickCard };
}

describe("source picker Agent card title and unavailable card reasons", () => {
  it("labels the agent source card 'Agent' while preserving 'agent graph' search alias", () => {
    const agentMeta = RUN_SOURCE_CARDS.find((c) => c.id === "agent");
    expect(agentMeta.title).toBe("Agent");
    expect(stepWayNames(READY)).toContain("Agent");
    expect(stepWayNames(READY)).not.toContain("Agent graph");
    expect(searchStepCards("agent graph", {}, READY).map((h) => h.card)).toEqual(
      ["agent"],
    );

    const { onPickCard } = mountCards(READY);
    const card = screen.getByTestId("source-card-agent");
    expect(within(card).getByText("Agent")).toBeVisible();
    expect(within(card).queryByText("Agent graph")).toBeNull();
    expect(card).not.toHaveAttribute("aria-disabled");
    fireEvent.click(card);
    expect(onPickCard).toHaveBeenCalledWith("agent", card);
  });

  it("shows a visible, accessible reason on every unavailable card and keeps it inert", () => {
    const agentReason = "Agent experiments are disabled in this workspace.";
    const promptReason = "Select a workspace to create an experiment.";
    const voiceReason = "Voice agent experiments are unavailable on this server.";
    const availability = availabilityOfReport({
      workspace_id: WORKSPACE,
      sources: {
        prompt: NO(promptReason),
        agent: NO(agentReason),
        http: NO("HTTP endpoint experiments are unavailable."),
        a2a: NO("A2A experiments are not built in this release."),
        mcp_tool: NO("MCP tool experiments are not built in this release."),
        traces: NO("Trace runs are unavailable."),
        voice: NO(voiceReason),
      },
    });
    const { onPickCard } = mountCards(availability);

    for (const [id, name, reason] of [
      ["prompt", "Prompt", promptReason],
      ["agent", "Agent", agentReason],
      ["running", "Already running", "Not available in this deployment"],
      ["voice", "Voice agent", voiceReason],
    ]) {
      const card = screen.getByTestId(`source-card-${id}`);
      expect(card).toHaveAttribute("aria-disabled", "true");
      expect(card).toHaveAttribute("data-disabled", "true");
      expect(card).toHaveAccessibleName(name);
      expect(card).toHaveAccessibleDescription(reason);
      expect(within(card).getByText(reason)).toBeVisible();
      fireEvent.click(card);
      fireEvent.keyDown(card, { key: "Enter" });
      fireEvent.keyDown(card, { key: " " });
    }
    expect(onPickCard).not.toHaveBeenCalled();
  });

  it("explains unreported cards while capabilities are loading", () => {
    const { onPickCard } = mountCards(LOADING_AVAILABILITY);
    for (const id of ["running", "voice"]) {
      const card = screen.getByTestId(`source-card-${id}`);
      expect(card).toHaveAttribute("aria-disabled", "true");
      expect(
        within(card).getByText("Not available in this deployment"),
      ).toBeVisible();
      fireEvent.click(card);
    }
    expect(onPickCard).not.toHaveBeenCalled();
  });
});
