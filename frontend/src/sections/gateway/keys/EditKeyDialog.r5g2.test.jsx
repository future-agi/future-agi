import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import EditKeyDialog from "./EditKeyDialog";

const state = vi.hoisted(() => ({
  mutate: vi.fn(() => new Promise(() => {})),
  reset: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useUpdateApiKey: () => ({
    mutateAsync: (payload, options = {}) => state.mutate(payload, options),
    reset: state.reset,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));

const keyData = {
  id: "key-a",
  name: "CI key",
  expiresAt: "2099-06-01T10:20:30.000Z",
};
const show = (props = {}) =>
  render(
    <EditKeyDialog
      open
      onClose={vi.fn()}
      keyData={keyData}
      gatewayId="default"
      {...props}
    />,
  );

beforeEach(() => {
  state.mutate.mockReset();
  state.reset.mockReset();
});

describe("EditKeyDialog r5g2", () => {
  it("clears an earlier save failure when it opens", () => {
    show();
    expect(state.reset).toHaveBeenCalled();
  });

  it("clears the failure when Cancel is pressed", () => {
    const onClose = vi.fn();
    show({ onClose });
    state.reset.mockReset();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(state.reset).toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
  });

  it("reports a failed save once, inline, with no error toast", async () => {
    state.mutate.mockRejectedValueOnce({
      statusCode: 400,
      result: "Name refused",
    });
    show();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Name refused");
    const options = state.mutate.mock.calls[0][1];
    expect(options.onError).toBeUndefined();
  });

  it("uses sentence case for the save button", () => {
    show();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeVisible();
    expect(
      screen.getByRole("button", { name: /save changes/i }).textContent,
    ).toBe("Save changes");
  });

  it("shows a red error under Name once it is cleared and left", () => {
    show();
    const name = screen.getByRole("textbox", { name: /Name/ });
    fireEvent.change(name, { target: { value: "" } });
    fireEvent.blur(name);
    expect(
      screen.getByText(
        "A key with a name cannot go back to Unnamed key. Enter a name.",
      ),
    ).toBeVisible();
    expect(name).toHaveAttribute("aria-invalid", "true");
  });

  it("has a close button like the other key dialogs", () => {
    show();
    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
  });

  it("shows the expiry as a ruled absolute time, not a raw ISO instant", () => {
    show();
    expect(screen.queryByText(/Instant:/)).toBeNull();
    expect(screen.queryByText(/T10:20:30\.000Z/)).toBeNull();
    const time = document.querySelector("time");
    expect(time).not.toBeNull();
    expect(time.getAttribute("title")).toBeTruthy();
  });
});
