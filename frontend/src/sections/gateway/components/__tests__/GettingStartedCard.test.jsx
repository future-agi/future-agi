import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GettingStartedCard from "../GettingStartedCard";

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
}));

describe("GettingStartedCard", () => {
  it("renders user-facing AI Gateway title without internal codename", () => {
    render(
      <GettingStartedCard
        completionState={{
          gatewayConnected: true,
          hasProviders: true,
          hasKeys: false,
          hasRequests: false,
        }}
      />,
    );

    expect(screen.getByText("Get started with AI Gateway")).toBeInTheDocument();
    expect(
      screen.queryByText(/Agent Command Center Gateway/i),
    ).not.toBeInTheDocument();
  });
});
