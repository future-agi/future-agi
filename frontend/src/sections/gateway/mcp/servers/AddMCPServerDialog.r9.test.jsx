import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../testing/renderMcp";
import AddMCPServerDialog from "./AddMCPServerDialog";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useMCPConfig", () => ({
  useUpdateMCPServer: () => ({ mutate: vi.fn(), isPending: false }),
}));

const originalMatchMedia = window.matchMedia;

function setPhone(phone) {
  window.matchMedia = vi.fn((query) => ({
    matches: phone && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

function open(props = {}) {
  const onClose = vi.fn();
  renderMcp(
    <AddMCPServerDialog
      open
      onClose={onClose}
      gatewayId="default"
      {...props}
    />,
  );
  return { onClose };
}

beforeEach(() => setPhone(false));
afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("Add MCP server dialog chrome", () => {
  it("titles the dialog with the theme dialog title, no size override", () => {
    open();
    const dialog = screen.getByRole("dialog", { name: "Add MCP server" });
    const title = within(dialog).getByText("Add MCP server");
    expect(title.className).toMatch(/MuiDialogTitle-root/);
    expect(title.getAttribute("style") || "").not.toMatch(/font-size/);
  });

  it("has an X that closes the dialog", async () => {
    const { onClose } = open();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("Add MCP server required fields", () => {
  it("says Server ID is required as soon as the empty field is left", () => {
    open();
    const field = screen.getByRole("textbox", { name: /Server ID/ });
    expect(screen.queryByText("Server ID is required")).toBeNull();
    fireEvent.focus(field);
    fireEvent.blur(field);
    expect(screen.getByText("Server ID is required")).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByText("URL is required")).toBeNull();
  });

  it("says URL is required as soon as the empty field is left", () => {
    open();
    const field = screen.getByRole("textbox", { name: /URL/ });
    fireEvent.focus(field);
    fireEvent.blur(field);
    expect(screen.getByText("URL is required")).toBeInTheDocument();
    expect(field).toHaveAttribute("aria-invalid", "true");
  });

  it("clears the error once the field is filled", async () => {
    open();
    const field = screen.getByRole("textbox", { name: /URL/ });
    fireEvent.blur(field);
    await userEvent.type(field, "https://mcp.example.com/mcp");
    expect(screen.queryByText("URL is required")).toBeNull();
  });
});

describe("Add MCP server footer on a phone", () => {
  it("keeps Cancel and Add server together on one row", () => {
    setPhone(true);
    open();
    const cancel = screen.getByRole("button", { name: "Cancel" });
    const add = screen.getByRole("button", { name: "Add server" });
    const test = screen.getByRole("button", { name: "Test connection" });
    const row = cancel.parentElement;
    expect(add.parentElement).toBe(row);
    expect(row.contains(test)).toBe(false);
    expect(window.getComputedStyle(row).flexWrap).not.toBe("wrap");
  });
});

describe("Add MCP server dismissal", () => {
  it("does not flag an empty field when focus leaves it for Cancel", () => {
    open();
    const field = screen.getByRole("textbox", { name: /Server ID/ });
    fireEvent.blur(field, {
      relatedTarget: screen.getByRole("button", { name: "Cancel" }),
    });
    expect(screen.queryByText("Server ID is required")).toBeNull();
  });
});
