/* global process -- the test pins the viewer's time zone */
import React from "react";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import EditKeyDialog from "./EditKeyDialog";
import { timeZoneLabel } from "../logs/explorerFilters";

// The Edit key dialog's expiry was the browser's datetime-local input (the
// OS calendar icon, "mm/dd/yyyy, --:-- --"), its fields stood at different
// heights, and a three-clause hedging note sat under the expiry. The expiry
// is now the gateway's own date and time field, every field is 32 px high,
// the note is one plain line, and emptying a named key's name says in one
// line why it cannot go back to Unnamed key.

const zone = vi.hoisted(() => {
  const before = process.env.TZ;
  process.env.TZ = "America/Los_Angeles";
  return { before };
});
afterAll(() => {
  if (zone.before === undefined) delete process.env.TZ;
  else process.env.TZ = zone.before;
});

const state = vi.hoisted(() => ({
  mutate: vi.fn(() => new Promise(() => {})),
  reset: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({
    mutateAsync: state.mutate,
    reset: state.reset,
    error: null,
    isError: false,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({ options: ["openai"], labelFor: (id) => id }),
}));

const named = {
  id: "key-a",
  name: "CI key",
  owner: "ci-service",
  expiresAt: "2099-06-01T10:20:30.000Z",
};
const unnamed = { id: "key-u", name: "", owner: "ops", expiresAt: null };
const show = (keyData) =>
  render(
    <EditKeyDialog open onClose={vi.fn()} keyData={keyData} gatewayId="gw" />,
  );
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

beforeEach(() => {
  state.mutate.mockReset();
});

describe.each([
  ["a named key", named],
  ["an unnamed key", unnamed],
])("Edit key dialog expiry for %s", (_label, keyData) => {
  it("uses the gateway date and time field, never the browser's datetime input", () => {
    show(keyData);
    expect(document.querySelector('input[type="datetime-local"]')).toBeNull();
    const field = screen.getByLabelText("Expiry");
    expect(field).toHaveAttribute("type", "text");
    expect(
      screen.getByRole("button", { name: "Choose expiry" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear expiry" })).toBeVisible();
  });

  it("gives every field the same 32 px height", () => {
    show(keyData);
    const roots = [
      screen.getByRole("textbox", { name: /^Name/ }),
      screen.getByRole("textbox", { name: "Owner" }),
      screen.getByRole("combobox", { name: "Allowed models" }),
      screen.getByRole("combobox", { name: "Allowed providers" }),
      screen.getByLabelText("Expiry"),
    ].map((input) => input.closest(".MuiInputBase-root"));
    for (const root of roots) {
      const style = window.getComputedStyle(root);
      expect(style.height === "32px" || style.minHeight === "32px").toBe(true);
    }
  });

  it("keeps the note under the expiry to one plain line", () => {
    show(keyData);
    expect(screen.queryByText(/enforcement is not confirmed/)).toBeNull();
    expect(screen.queryByText(/may refuse changes/)).toBeNull();
    expect(
      screen.getByText(
        keyData.expiresAt
          ? `Times are in ${timeZoneLabel(new Date(keyData.expiresAt))}.`
          : `Times are in ${timeZoneLabel(new Date())}.`,
      ),
    ).toBeInTheDocument();
  });
});

describe("Edit key dialog expiry values", () => {
  it("fills the stored expiry as a readable local time and saves a typed one", async () => {
    const user = userEvent.setup();
    show(named);
    const field = screen.getByLabelText("Expiry");
    expect(field).toHaveValue("Jun 01, 2099 03:20 AM");
    await user.click(field);
    await user.keyboard("070220991122AM");
    save();
    expect(state.mutate.mock.calls[0][0].expires_at).toBe(
      "2099-07-02T18:22:00.000Z",
    );
  });

  it("clears the expiry on Clear expiry", () => {
    show(named);
    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    expect(screen.getByLabelText("Expiry")).toHaveValue("");
    expect(screen.getByText("No expiry.")).toBeInTheDocument();
    save();
    expect(state.mutate.mock.calls[0][0]).toHaveProperty("expires_at", null);
  });
});

describe("Edit key dialog name", () => {
  it("says in one line why a named key cannot go back to unnamed", () => {
    show(named);
    const name = screen.getByRole("textbox", { name: /^Name/ });
    fireEvent.change(name, { target: { value: "" } });
    fireEvent.blur(name);
    expect(
      screen.getByText(
        "A key with a name cannot go back to Unnamed key. Enter a name.",
      ),
    ).toBeVisible();
    save();
    expect(state.mutate).not.toHaveBeenCalled();
  });
});
