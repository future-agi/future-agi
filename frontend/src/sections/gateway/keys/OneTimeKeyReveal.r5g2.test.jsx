import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

const health = vi.hoisted(() => ({ value: {} }));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => health.value,
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined }),
  useManagedCatalog: () => ({ data: undefined }),
}));

const reveal = { name: "k", secret: "fa-test", gatewayKeyId: "k1", notes: [] };
const show = () =>
  render(
    <OneTimeKeyReveal
      reveal={reveal}
      baseUrl="https://g.example.test/v1"
      requestBaseUrl="https://g.example.test/v1"
      gatewayId="gw"
      onDone={() => {}}
    />,
  );

describe("OneTimeKeyReveal r5g2", () => {
  it("offers Try again when the models fail to load", () => {
    health.value = {
      isLoading: false,
      isError: true,
      error: new Error("x"),
      refetch: vi.fn(),
    };
    show();
    expect(screen.queryByRole("button", { name: "Retry models" })).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
  });

  it("runs the models refetch when Try again is pressed", () => {
    const refetch = vi.fn();
    health.value = {
      isLoading: false,
      isError: true,
      error: new Error("x"),
      refetch,
    };
    show();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("shows no model picker or example while the models failed to load", () => {
    health.value = {
      isLoading: false,
      isError: true,
      error: new Error("x"),
      refetch: vi.fn(),
    };
    show();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByText(/Retry/)).toBeNull();
  });

  it("shows the one-time secret with a 32px copy button", () => {
    health.value = { isLoading: true };
    show();
    // The key is masked until shown (key-masking change): show it first.
    fireEvent.click(screen.getByRole("button", { name: "Show key" }));
    expect(screen.getByText("fa-test")).toBeVisible();
    const copy = screen.getAllByRole("button", { name: /^Copy/ })[0];
    expect(window.getComputedStyle(copy).height).toBe("32px");
  });
});
