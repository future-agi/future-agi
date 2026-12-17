import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ResourcesTab from "./ResourcesTab";
import PromptsTab from "../prompts/PromptsTab";

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
const state = vi.hoisted(() => ({ loading: false }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPResources: () =>
    state.loading
      ? { isLoading: true, data: undefined }
      : {
          isLoading: false,
          data: [
            {
              uri: "docs://handbook/refunds",
              name: "Refund policy",
              mimeType: "text/markdown",
              server_id: "support-tools",
              description: "How refunds work",
            },
          ],
        },
  useMCPPrompts: () =>
    state.loading
      ? { isLoading: true, data: undefined }
      : { isLoading: false, data: [] },
  // Read and render actions (#9912): idle here.
  useReadMCPResource: () => ({
    mutate: () => {},
    reset: () => {},
    isPending: false,
    isError: false,
    data: undefined,
  }),
  useGetMCPPrompt: () => ({
    mutate: () => {},
    reset: () => {},
    isPending: false,
    isError: false,
    data: undefined,
  }),
}));

const original = window.matchMedia;
beforeEach(() => {
  state.loading = false;
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
});
afterEach(() => {
  window.matchMedia = original;
});

// Shell contract 5: below 640 px a table is stacked cards, loading too, with
// two or three meta lines and no sideways scroll.
describe("Resources and Prompts at 390 (r6b)", () => {
  it.each([
    ["Resources", ResourcesTab],
    ["Prompts", PromptsTab],
  ])("%s shows card skeletons, not a grid, while loading", (_, Tab) => {
    state.loading = true;
    renderMcp(<Tab gatewayId="gw-1" />);
    expect(screen.getByTestId("stacked-cards-skeleton")).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("gives a resource card at most three meta lines", () => {
    renderMcp(<ResourcesTab gatewayId="gw-1" />);
    const card = screen.getByTestId("stacked-row-card");
    const title = within(card).getByText("Refund policy");
    const lines = Array.from(title.parentElement.children).slice(1);
    expect(lines.length).toBeLessThanOrEqual(3);
    expect(card).toHaveTextContent("support-tools");
    expect(card).toHaveTextContent("text/markdown");
    expect(card).toHaveTextContent("How refunds work");
  });
});
