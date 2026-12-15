import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ResourcesTab from "./ResourcesTab";
import PromptsTab from "../prompts/PromptsTab";

vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("../hooks/useMCPConfig", () => {
  const idleMutation = {
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
    data: undefined,
    error: null,
  };
  return {
    useMCPResources: () => ({
      isLoading: false,
      data: [
        {
          uri: "docs://handbook/refunds",
          name: "Refund policy",
          mimeType: "text/markdown",
          server_id: "support-tools",
        },
      ],
    }),
    useMCPPrompts: () => ({
      isLoading: false,
      data: [
        {
          name: "summarize",
          server_id: "support-tools",
          description: "Summarize a chat",
          arguments: [{ name: "chat_id", required: true }],
        },
      ],
    }),
    useReadMCPResource: () => idleMutation,
    useGetMCPPrompt: () => idleMutation,
  };
});

const original = window.matchMedia;
afterEach(() => {
  window.matchMedia = original;
});
function setNarrow() {
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

describe("Resources and Prompts below 640px", () => {
  it("renders resources as stacked cards, not a grid", () => {
    setNarrow();
    renderMcp(<ResourcesTab gatewayId="gw-1" />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.getByTestId("stacked-row-card")).toHaveTextContent(
      "Refund policy",
    );
    expect(screen.getByText("docs://handbook/refunds")).toBeInTheDocument();
    expect(screen.getByText(/Type: text\/markdown/)).toBeInTheDocument();
  });

  it("renders prompts as stacked cards and a tap opens the drawer", async () => {
    setNarrow();
    renderMcp(<PromptsTab gatewayId="gw-1" />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(screen.getByText("Arguments: chat_id*")).toBeInTheDocument();
    fireEvent.click(screen.getByText("summarize"));
    expect(await screen.findByText("MCP prompt")).toBeInTheDocument();
  });
});
