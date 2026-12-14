import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

import CreateKeyDialog from "./CreateKeyDialog";

vi.mock("./hooks/useApiKeys", () => ({
  useCreateApiKey: () => vi.fn(),
}));
vi.mock("./useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("./hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({ options: [], labelFor: (id) => id }),
}));

describe("CreateKeyDialog g24c words", () => {
  it("has an X that closes, and says why Create is blocked", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <CreateKeyDialog
        open
        onClose={onClose}
        onCreated={vi.fn()}
        gatewayId="g"
      />,
    );
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(screen.getByText("Enter a name to continue")).toBeVisible();
    await user.type(screen.getByLabelText(/Name/), "checkout");
    expect(screen.getByRole("button", { name: "Create key" })).toBeEnabled();
    expect(screen.queryByText("Enter a name to continue")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });
});
