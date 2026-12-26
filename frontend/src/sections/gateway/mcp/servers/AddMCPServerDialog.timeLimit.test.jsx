// How long one call of a server's tool may take: timeout_ms, which the dialog sets
// in seconds. An edit that leaves it alone sends it back as it is stored.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import AddMCPServerDialog from "./AddMCPServerDialog";

const mockMutate = vi.fn();
const { snackbars } = vi.hoisted(() => ({ snackbars: [] }));

vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useUpdateMCPServer: () => ({ mutate: mockMutate, isPending: false }),
}));

const LIMIT = /Time limit for one tool call/;

function open(props = {}) {
  return renderMcp(
    <AddMCPServerDialog
      open
      onClose={vi.fn()}
      gatewayId="default"
      {...props}
    />,
  );
}

function openStored(config) {
  return open({
    editServer: {
      serverId: "crm-tools",
      config: { url: "https://example.test/mcp", transport: "http", ...config },
    },
  });
}

function fillNewServer() {
  fireEvent.change(screen.getByLabelText(/Server ID/), {
    target: { value: "github" },
  });
  fireEvent.change(screen.getByLabelText(/URL/), {
    target: { value: "https://mcp.example.test/mcp" },
  });
}

const save = (name) => fireEvent.click(screen.getByRole("button", { name }));
const saved = () => mockMutate.mock.calls[0][0].config;

beforeEach(() => {
  mockMutate.mockReset();
  snackbars.length = 0;
});

const type = (value) =>
  fireEvent.change(screen.getByLabelText(LIMIT), { target: { value } });

describe("MCP server time limit for one call", () => {
  it("saves the seconds as timeout_ms", () => {
    open();
    fillNewServer();
    type("600");
    save("Add server");
    expect(saved().timeout_ms).toBe(600000);
  });

  it("empty is the gateway's own time, and sends none", () => {
    open();
    expect(screen.getByLabelText(LIMIT)).toHaveValue("");
    expect(screen.getByText(/Empty is 290 seconds/)).toBeInTheDocument();
    fillNewServer();
    save("Add server");
    expect(saved()).not.toHaveProperty("timeout_ms");
  });

  it.each(["0", "-5", "1.5", "5m", "00"])("does not save %s", (value) => {
    open();
    fillNewServer();
    type(value);
    save("Add server");
    expect(mockMutate).not.toHaveBeenCalled();
    expect(
      screen.getByText(
        "The time limit is a whole number of seconds, 1 or more.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [{ timeout_ms: 1500 }, "1.5"],
    [{ timeoutMs: 45000 }, "45"],
  ])("sends %j back as it is when it was not changed", (stored, shown) => {
    openStored(stored);
    expect(screen.getByLabelText(LIMIT)).toHaveValue(shown);
    save("Save");
    expect(saved()).toMatchObject(stored);
  });

  it("a changed limit replaces the stored one under each of its names", () => {
    openStored({ timeoutMs: 45000 });
    type("90");
    save("Save");
    expect(saved().timeout_ms).toBe(90000);
    expect(saved()).not.toHaveProperty("timeoutMs");
  });

  it("an emptied limit goes back to the gateway's own time", () => {
    openStored({ timeout_ms: 45000 });
    type("");
    save("Save");
    expect(saved()).not.toHaveProperty("timeout_ms");
  });
});
