import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import CreateEditWebhookDialog from "../CreateEditWebhookDialog";

vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [{ name: "checkout-prod", gatewayKeyId: "gk-checkout" }],
  }),
}));
vi.mock("../../logs/hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: ["checkout"], service: [] } }),
}));

// TH-15429: a webhook routes only the keys, metadata and status classes its
// filters name.
describe("Webhook dialog: filters", () => {
  it("sends the filter with a new webhook", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    render(
      <CreateEditWebhookDialog open onClose={vi.fn()} onSubmit={onSubmit} />,
    );
    await user.type(screen.getByLabelText(/^Name/), "checkout-team");
    await user.type(
      screen.getByLabelText(/^URL/),
      "https://example.webhook.office.com/checkout",
    );
    await user.click(screen.getByRole("checkbox", { name: /Error occurred/ }));
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.type(screen.getByLabelText("Application"), "checkout{Enter}");
    await user.click(
      screen.getByRole("checkbox", { name: "Status class 5xx" }),
    );
    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "checkout-team",
        events: ["error.occurred"],
        filters: {
          metadata: { application: ["checkout"] },
          status_classes: ["5xx"],
        },
      }),
    );
  });

  it("shows a saved webhook's filter and keeps it on save", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    const filters = {
      api_keys: ["gk-checkout"],
      status_classes: ["provider"],
    };
    render(
      <CreateEditWebhookDialog
        open
        onClose={vi.fn()}
        onSubmit={onSubmit}
        webhook={{
          id: "wh-1",
          name: "checkout-team",
          url: "https://example.webhook.office.com/checkout",
          events: ["error.occurred"],
          is_active: true,
          headers: {},
          filters,
        }}
      />,
    );
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent("Keys checkout-prod · Status Provider");
    expect(
      screen.getByRole("checkbox", { name: "Status class Provider" }),
    ).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ id: "wh-1", filters }),
    );
  });
});
