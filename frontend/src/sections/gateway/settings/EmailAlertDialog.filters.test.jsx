import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import EmailAlertDialog from "./EmailAlertDialog";

const mockUpdateMutate = vi.fn();

vi.mock("./hooks/useEmailAlerts", () => ({
  useCreateEmailAlert: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateEmailAlert: () => ({ mutate: mockUpdateMutate, isPending: false }),
  useTestEmailAlert: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("../logs/hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: ["cart"] } }),
}));

const SAVED_ALERT = {
  id: "alert-1",
  name: "cart-oncall",
  recipients: ["cart@example.com"],
  events: ["error.occurred"],
  provider: "sendgrid",
  provider_config: { api_key: "****", from_email: "alerts@example.com" },
  cooldown_minutes: 5,
  is_active: true,
  filters: {},
};

// An email alert emails only about the requests its filters name.
describe("EmailAlertDialog: filters", () => {
  it("sends the alert's filter on save", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} alert={SAVED_ALERT} />);
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.click(screen.getByLabelText("Service"));
    await user.click(screen.getByRole("option", { name: "cart" }));
    await user.click(screen.getByRole("button", { name: "Update" }));

    expect(mockUpdateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "alert-1",
        filters: { metadata: { service: ["cart"] } },
      }),
      expect.any(Object),
    );
  });

  it("blocks saving while a metadata filter has a key but no values", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} alert={SAVED_ALERT} />);
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.click(
      screen.getByRole("button", { name: "Add metadata filter" }),
    );
    await user.type(
      screen.getByLabelText("Metadata filter 1 key"),
      "featureId",
    );
    await user.tab();

    expect(
      screen.getByText("Add at least one value or remove this filter"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();

    await user.click(
      screen.getByRole("button", { name: "Remove metadata filter 1" }),
    );

    expect(screen.getByRole("button", { name: "Update" })).toBeEnabled();
  });
});
