import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ManagedModelsCard from "../ManagedModelsCard";

vi.mock("../hooks/useManagedModels", () => ({
  useSetManagedModelsEnabled: () => ({ mutate: vi.fn(), isPending: false }),
  useSetManagedDataCollection: () => ({ mutate: vi.fn(), isPending: false }),
}));

const status = {
  available: true,
  enabled: false,
  balance_usd: 25,
  markup_percent: 5,
};

describe("F2 organization-disabled managed card", () => {
  it.each([false, undefined])(
    "states the off state without credit controls when enabled is %s",
    (enabled) => {
      render(
        <ManagedModelsCard
          status={{ ...status, enabled }}
          canWrite
          gatewayId="default"
        />,
      );
      expect(
        screen.getByText("Model usage balance is off for this organization."),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/one key for every model|Call eligible/),
      ).toBeNull();
      expect(screen.queryByText("Usage balance (USD)")).toBeNull();
      expect(screen.queryByRole("checkbox")).toBeNull();
    },
  );

  it("offers eligible models, not every model, to an enabled organization", () => {
    render(
      <ManagedModelsCard
        status={{ ...status, enabled: true }}
        canWrite
        gatewayId="default"
      />,
    );
    expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
    expect(
      screen.getByText(/Call eligible catalog models/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/one key for every model/)).toBeNull();
    expect(
      screen.getByRole("checkbox", { name: "Model usage balance (USD)" }),
    ).toBeChecked();
  });
});
