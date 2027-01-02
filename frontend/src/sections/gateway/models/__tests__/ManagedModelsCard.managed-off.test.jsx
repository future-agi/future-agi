import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ManagedModelsCard from "../ManagedModelsCard";

vi.mock("../hooks/useManagedModels", () => ({
  useSetManagedDataCollection: () => ({ mutate: vi.fn(), isPending: false }),
}));

const status = {
  available: true,
  enabled: false,
  balance_usd: 25,
  markup_percent: 5,
};

describe("F2 hosted managed card is always active without a toggle", () => {
  it.each([undefined, true])(
    "renders the active balance card without an enable/disable checkbox when enabled is %s",
    (enabled) => {
      render(
        <ManagedModelsCard
          status={{ ...status, enabled }}
          canWrite
          gatewayId="default"
        />,
      );
      expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
      expect(
        screen.getByText(/Call eligible catalog models/),
      ).toBeInTheDocument();
      expect(screen.getByText("Usage balance (USD)")).toBeInTheDocument();
      expect(screen.getByText("$25.00")).toBeInTheDocument();
      expect(
        screen.queryByRole("checkbox", { name: "Model usage balance (USD)" }),
      ).toBeNull();
      expect(
        screen.queryByText("Model usage balance is off for this organization."),
      ).toBeNull();
    },
  );

  it("shows a calm off-state notice without a checkbox or Add funds when enabled is explicitly false", () => {
    render(
      <ManagedModelsCard
        status={{ ...status, enabled: false }}
        canWrite
        gatewayId="default"
      />,
    );
    expect(
      screen.getByText("Model usage balance is off for this organization."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
  });
});
