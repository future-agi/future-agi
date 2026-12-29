import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import CreateKeyDialog from "./CreateKeyDialog";

const mutate = vi.fn();
vi.mock("./hooks/useApiKeys", () => ({
  useCreateApiKey: () => mutate,
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({ options: [], labelFor: (id) => id }),
}));

const open = () =>
  render(
    <CreateKeyDialog
      open
      onClose={vi.fn()}
      onCreated={vi.fn()}
      gatewayId="g"
    />,
  );

describe("Create key dialog name validation (g24d)", () => {
  it("shows no error before the field is touched and labels the button Create key", () => {
    open();
    expect(screen.getByRole("button", { name: "Create key" })).toBeEnabled();
    expect(screen.queryByText("Enter a name to continue")).toBeNull();
    expect(screen.getByLabelText(/Name/)).not.toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });

  it("shows a red inline error after blur on an empty name", async () => {
    const user = userEvent.setup();
    open();
    await user.click(screen.getByLabelText(/Name/));
    await user.tab();
    expect(screen.getByText("Enter a name to continue")).toBeVisible();
    expect(screen.getByLabelText(/Name/)).toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });

  it("shows the error on a submit attempt and does not create", async () => {
    const user = userEvent.setup();
    open();
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(screen.getByText("Enter a name to continue")).toBeVisible();
    expect(mutate).not.toHaveBeenCalled();
  });
});
