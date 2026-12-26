import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import AddMCPServerDialog from "./AddMCPServerDialog";

// The add form opened from a registry entry ("Use this server"): the entry's
// name, URL and transport are filled in, and its version is shown, so
// nothing is typed twice.

const mockMutate = vi.fn();
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
vi.mock("../hooks/useMCPConfig", () => ({
  useUpdateMCPServer: () => ({ mutate: mockMutate, isPending: false }),
}));
vi.mock("../hooks/useMCPProbe", () => ({
  useMCPProbe: () => ({
    reset: vi.fn(),
    mutateAsync: vi.fn(),
    isPending: false,
  }),
}));

const PREFILL = {
  serverId: "scores",
  url: "https://mcp.acme.com/scores/sse",
  transport: "sse",
  registryName: "io.github.acme/scores",
  version: "3.0.1",
};

function open(props = {}) {
  return renderMcp(
    <AddMCPServerDialog open onClose={vi.fn()} gatewayId="gw-1" {...props} />,
  );
}

beforeEach(() => {
  mockMutate.mockReset();
});

describe("AddMCPServerDialog from a registry entry", () => {
  it("fills in the server ID, URL and transport and shows the version", () => {
    open({ prefill: PREFILL });
    expect(screen.getByText("Add MCP server")).toBeInTheDocument();
    expect(screen.getByLabelText(/Server ID/)).toHaveValue("scores");
    expect(screen.getByLabelText(/URL/)).toHaveValue(
      "https://mcp.acme.com/scores/sse",
    );
    expect(screen.getByText(/MCP endpoint \(HTTP\+SSE\)/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "Filled in from the registry entry io.github.acme/scores, version 3.0.1.",
      ),
    ).toBeInTheDocument();
  });

  it("saves the entry as a server with its transport", () => {
    open({ prefill: PREFILL });
    fireEvent.click(screen.getByRole("button", { name: "Add server" }));
    expect(mockMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw-1",
      serverId: "scores",
      config: { transport: "sse", url: "https://mcp.acme.com/scores/sse" },
      addOnly: true,
    });
  });

  it("lets the filled-in values be changed before saving", () => {
    open({ prefill: PREFILL });
    fireEvent.change(screen.getByLabelText(/Server ID/), {
      target: { value: "acme-scores" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add server" }));
    expect(mockMutate.mock.calls[0][0].serverId).toBe("acme-scores");
  });

  it("ignores the registry values when editing a saved server", () => {
    open({
      prefill: PREFILL,
      editServer: {
        serverId: "github",
        config: {
          url: "https://mcp.example.com/github/mcp",
          transport: "http",
        },
      },
    });
    expect(screen.getByLabelText(/Server ID/)).toHaveValue("github");
    expect(screen.getByLabelText(/URL/)).toHaveValue(
      "https://mcp.example.com/github/mcp",
    );
    expect(screen.queryByText(/Filled in from the registry/)).toBeNull();
  });

  it("opens empty without registry values", () => {
    open();
    expect(screen.getByLabelText(/Server ID/)).toHaveValue("");
    expect(screen.getByLabelText(/URL/)).toHaveValue("");
    expect(screen.queryByText(/Filled in from the registry/)).toBeNull();
  });
});
