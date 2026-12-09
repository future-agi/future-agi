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
    mutateAsync: state.mutate,
    reset: state.reset,
    error: null,
    isError: false,
  }),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./AllowedProvidersField", () => ({ default: () => null }));

const keyData = { id: "key-a", name: "CI key" };
const dialog = (data) => (
  <EditKeyDialog open onClose={vi.fn()} keyData={data} gatewayId="gw" />
);

beforeEach(() => {
  state.mutate.mockReset();
  state.reset.mockReset();
});

describe("EditKeyDialog (r5g2b)", () => {
  it("renders the DS close button", () => {
    render(dialog(keyData));
    expect(screen.getByRole("button", { name: "Close" })).toHaveClass(
      "MuiIconButton-sizeSmall",
    );
  });

  it("does not reset the failure when the key refetches while open", () => {
    const { rerender } = render(dialog(keyData));
    state.reset.mockReset();
    rerender(dialog({ ...keyData }));
    expect(state.reset).not.toHaveBeenCalled();
  });

  it("does not overwrite typed edits when the key refetches while open", () => {
    const { rerender } = render(dialog(keyData));
    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "Typed" },
    });
    rerender(dialog({ ...keyData }));
    expect(screen.getByRole("textbox", { name: /Name/ })).toHaveValue("Typed");
  });

  it("shows the name error when Save is pressed with the name empty", () => {
    render(dialog(keyData));
    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(
      screen.getByText(
        "A key with a name cannot go back to Unnamed key. Enter a name.",
      ),
    ).toBeVisible();
    expect(state.mutate).not.toHaveBeenCalled();
  });
});
