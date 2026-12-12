// Accessibility of the held ways to run with the real tooltip (every other
// picker test mocks it): a screen reader hears each greyed card or tile by
// its own name, hears "Not available in this release" as its description,
// and cannot start anything from it with the keyboard. A greyed card is out
// of the tab order; a greyed tile stays in it, as every greyed tile does, so
// its reason can be read. MUI's Tooltip names its child by a text title
// unless the child names itself, so this is checked with the real one.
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
import CatalogTile from "../CatalogTile";
import { catalogEntry } from "../catalog";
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

const LINE = "Not available in this release";
const UPLOAD_LINE =
  "To run from your own code now, pick Your code: its script needs Python 3 and the packages in its install line and uploads the results itself.";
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

describe("held ways to run, with the real tooltip", () => {
  it("step 1 offers Your code as a card that can be picked, with no unavailable line", () => {
    const onPick = vi.fn();
    render(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={vi.fn()}
        availability={READY}
      />,
    );
    const card = screen.getByTestId("source-card-code");
    expect(card).toHaveAttribute("role", "button");
    expect(card).toHaveAccessibleName(/Your code \(SDK \/ CLI\)/);
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(card).toHaveAttribute("tabindex", "0");
    expect(card).toHaveTextContent("Your code (SDK / CLI)");
    expect(screen.queryByTestId("code-unavailable-line")).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenNthCalledWith(1, "code", card);
    fireEvent.keyDown(card, { key: "Enter" });
    expect(onPick).toHaveBeenNthCalledWith(2, "code", card);
    fireEvent.keyDown(card, { key: " " });
    expect(onPick).toHaveBeenNthCalledWith(3, "code", card);
  });

  it("step 1 offers Agent harness as a card that can be picked, with no release line", () => {
    const onPick = vi.fn();
    render(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={onPick}
        availability={READY}
      />,
    );
    const card = screen.getByRole("button", { name: /Agent harness/ });
    expect(card).not.toHaveAttribute("aria-disabled", "true");
    expect(within(card).queryByText(LINE)).toBeNull();
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledTimes(1);
  });

  // The Voice agent is offered now: greyed with the server's reason until
  // the server runs it, then picked like any other card.
  it.each([
    ["the server's reason", "Voice agent experiments are unavailable."],
    ["no answer yet", null],
  ])("step 1 greys Voice agent with %s, by its title", (_, reason) => {
    const onPick = vi.fn();
    const availability = reason
      ? availabilityOfReport({
          workspace_id: "00000000-0000-4000-8000-000000000001",
          sources: { prompt: YES, voice: { available: false, reason } },
        })
      : READY;
    const text = reason ?? "Not available in this deployment";
    render(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={onPick}
        availability={availability}
      />,
    );
    const card = screen.getByRole("button", { name: "Voice agent" });
    expect(card).toHaveAttribute("aria-disabled", "true");
    expect(card).toHaveAttribute("tabindex", "-1");
    expect(card).toHaveAttribute("data-disabled", "true");
    expect(within(card).getByTestId("card-icon-voice")).toHaveStyle({
      opacity: "0.5",
    });
    expect(within(card).getByTestId("card-logos-voice")).toHaveStyle({
      opacity: "0.5",
    });
    expect(card).toHaveAccessibleDescription(text);
    fireEvent.click(card);
    fireEvent.keyDown(card, { key: "Enter" });
    fireEvent.keyDown(card, { key: " " });
    expect(onPick).not.toHaveBeenCalled();
  });

  it("step 1 offers Voice agent when the server runs it", () => {
    const onPick = vi.fn();
    render(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={onPick}
        availability={availabilityOfReport({
          workspace_id: "00000000-0000-4000-8000-000000000001",
          sources: { prompt: YES, voice: YES },
        })}
      />,
    );
    const card = screen.getByTestId("source-card-voice");
    expect(card).not.toHaveAttribute("aria-disabled");
    fireEvent.click(card);
    expect(onPick).toHaveBeenCalledWith("voice", card);
  });

  it("offers Upload results as a pickable tile in the Already running list", () => {
    const onPick = vi.fn();
    render(
      <CatalogTile
        entry={catalogEntry("upload")}
        onPick={onPick}
        availability={READY}
      />,
    );
    const tile = screen.getByTestId("catalog-tile-upload");
    expect(tile).not.toHaveAttribute("aria-disabled");
    expect(tile).toHaveAttribute("tabindex", "0");
    expect(tile).not.toHaveTextContent(UPLOAD_LINE);
    fireEvent.click(tile);
    expect(onPick).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["a2a", "A2A agent card", "A2A experiments are not built in this release."],
    [
      "mcp_tool",
      "MCP server tool",
      "MCP tool experiments are not built in this release.",
    ],
  ])(
    "the Already running list names %s and describes its unavailable reason",
    (id, name, reason) => {
      const onPick = vi.fn();
      render(
        <CatalogTile
          entry={catalogEntry(id)}
          onPick={onPick}
          availability={READY}
        />,
      );
      const tile = screen.getByRole("button", { name });
      expect(tile).toHaveAttribute("aria-disabled", "true");
      expect(tile).toHaveAttribute("tabindex", "0");
      expect(tile).toHaveAccessibleDescription(reason);
      fireEvent.click(tile);
      fireEvent.keyDown(tile, { key: "Enter" });
      fireEvent.keyDown(tile, { key: " " });
      expect(onPick).not.toHaveBeenCalled();
    },
  );
});
