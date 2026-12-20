import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayEmptyState from "./GatewayEmptyState";

describe("GatewayEmptyState r5g2b action emphasis", () => {
  it("no-results action is outlined, not a second primary", () => {
    render(<GatewayEmptyState variant="no-results" onAction={vi.fn()} />);
    const btn = screen.getByRole("button", { name: "Clear filters" });
    expect(btn.className).toMatch(/MuiButton-outlined/);
    expect(btn.className).not.toMatch(/MuiButton-contained/);
  });

  it("no-gateway action stays contained", () => {
    render(<GatewayEmptyState variant="no-gateway" onAction={vi.fn()} />);
    const btn = screen.getByRole("button", { name: "Try again" });
    expect(btn.className).toMatch(/MuiButton-contained/);
  });
});
