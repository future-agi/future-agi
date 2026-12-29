import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import AddMCPServerDialog from "./AddMCPServerDialog";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useMCPConfig", () => ({
  useUpdateMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useMCPProbe", () => ({
  useMCPProbe: () => ({
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isPending: false,
  }),
}));

const open = () =>
  renderMcp(
    <AddMCPServerDialog open onClose={() => {}} gatewayId="gw" canEdit />,
  );

describe("Add MCP server (G24c words)", () => {
  it("shows an inline Server ID error on an empty submit", () => {
    open();
    expect(screen.queryByText("Server ID is required")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add server" }));
    expect(screen.getByText("Server ID is required")).toBeInTheDocument();
    expect(screen.getByLabelText(/Server ID/)).toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });
  it("shows an inline URL error when only the URL is missing", () => {
    open();
    fireEvent.change(screen.getByLabelText(/Server ID/), {
      target: { value: "github" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add server" }));
    expect(screen.getByText("URL is required")).toBeInTheDocument();
  });
  it("says why Test connection is disabled", () => {
    open();
    expect(
      screen.getByRole("button", { name: "Test connection" }),
    ).toBeDisabled();
    expect(
      screen.getByText("Enter the server's URL to test the connection."),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^URL/), {
      target: { value: "https://mcp.example.test/mcp" },
    });
    expect(
      screen.queryByText("Enter the server's URL to test the connection."),
    ).toBeNull();
  });
});
