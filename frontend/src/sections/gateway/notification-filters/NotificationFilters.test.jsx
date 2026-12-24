import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import NotificationFilters from "./NotificationFilters";

vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [
      { name: "checkout-prod", gatewayKeyId: "gk-checkout" },
      { name: "billing-prod", gatewayKeyId: "gk-billing-a" },
      // Another workspace's key of the same name.
      { name: "billing-prod", gatewayKeyId: "gk-billing-b" },
    ],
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

Harness.propTypes = {
  initial: PropTypes.object,
  onChange: PropTypes.func.isRequired,
};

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
    await user.click(screen.getByRole("option", { name: /checkout-prod/ }));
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
      // Stored by gateway key id, shown by name.
      api_keys: ["gk-checkout"],
      metadata: { application: ["checkout"], featureId: ["f-1", "f-2"] },
      status_classes: ["5xx"],
    });
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent(
      "Only requests matching: Keys checkout-prod · application checkout · featureId f-1, f-2 · Status 5xx",
    );
  });

  it("tells two keys of one name apart by their gateway key ids", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.click(screen.getByLabelText("API keys"));

    const options = screen.getAllByRole("option", { name: /billing-prod/ });
    expect(options.map((o) => o.textContent)).toEqual([
      "billing-prodgk-billing-a",
      "billing-prodgk-billing-b",
    ]);
    await user.click(options[1]);
    expect(onChange).toHaveBeenLastCalledWith({ api_keys: ["gk-billing-b"] });
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent("Only requests matching: Keys billing-prod");
  });

  it("stores a typed key name as that key's id, and a typed id as it is", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    await user.click(screen.getByRole("button", { name: "Add filters" }));
    await user.type(
      screen.getByRole("combobox", { name: "API keys" }),
      "checkout-prod{Enter}",
    );
    expect(onChange).toHaveBeenLastCalledWith({ api_keys: ["gk-checkout"] });
    await user.type(
      screen.getByRole("combobox", { name: "API keys" }),
      "gk-config-7{Enter}",
    );
    expect(onChange).toHaveBeenLastCalledWith({
      api_keys: ["gk-checkout", "gk-config-7"],
    });
  });

  it("keeps a filter saved by key name, shown as that name", () => {
    render(
      <Harness initial={{ api_keys: ["billing-prod"] }} onChange={vi.fn()} />,
    );
    expect(
      screen.getByTestId("notification-filters-summary"),
    ).toHaveTextContent("Only requests matching: Keys billing-prod");
    expect(screen.getByRole("button", { name: "billing-prod" })).toBeVisible();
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
