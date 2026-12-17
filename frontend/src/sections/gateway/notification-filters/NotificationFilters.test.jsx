import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import NotificationFilters from "./NotificationFilters";

vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [{ name: "checkout-prod" }, { name: "billing-prod" }],
  }),
}));
vi.mock("../logs/hooks/useMetadataValues", () => ({
  default: () => ({
    data: { application: ["checkout", "search"], service: ["cart"] },
  }),
}));

function Harness({ initial = {}, onChange }) {
  const [value, setValue] = useState(initial);
  return (
    <NotificationFilters
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
      subject="this webhook's events"
      statusNote="Narrows Error occurred only."
    />
  );
}

describe("NotificationFilters", () => {
  it("starts closed with no filter and says every request is sent", () => {
    render(<Harness onChange={vi.fn()} />);
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent(/Every request of the organization/);
    expect(screen.queryByTestId("notification-filter-fields")).toBeNull();
    expect(screen.getByRole("button", { name: "Add filters" })).toBeVisible();
  });

  it("builds a key, metadata and status filter", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    await user.click(screen.getByRole("button", { name: "Add filters" }));

    await user.click(screen.getByLabelText("API keys"));
    await user.click(screen.getByRole("option", { name: "checkout-prod" }));
    await user.type(screen.getByLabelText("Application"), "checkout{Enter}");
    await user.click(
      screen.getByRole("button", { name: "Add metadata filter" }),
    );
    await user.type(
      screen.getByLabelText("Metadata filter 1 key"),
      "featureId",
    );
    await user.type(
      screen.getByLabelText("Metadata filter 1 values"),
      "f-1, f-2",
    );
    await user.click(
      screen.getByRole("checkbox", { name: "Status class 5xx" }),
    );

    expect(onChange).toHaveBeenLastCalledWith({
      api_keys: ["checkout-prod"],
      metadata: { application: ["checkout"], featureId: ["f-1", "f-2"] },
      status_classes: ["5xx"],
    });
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent(
      "Only requests matching: Keys checkout-prod · application checkout · featureId f-1, f-2 · Status 5xx",
    );
  });

  it("opens on a saved filter and can clear it back to every request", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <Harness
        initial={{ metadata: { service: ["cart"] }, status_classes: ["4xx"] }}
        onChange={onChange}
      />,
    );
    expect(screen.getByTestId("notification-filter-fields")).toBeVisible();
    expect(screen.getByText("cart")).toBeVisible();
    await user.click(
      screen.getByRole("checkbox", { name: "Status class 4xx" }),
    );
    await user.click(screen.getByTestId("CancelIcon"));
    expect(onChange).toHaveBeenLastCalledWith({});
  });
});
