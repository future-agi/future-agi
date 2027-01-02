import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";

import ManagedModelsCard from "./ManagedModelsCard";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post, get: vi.fn() },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/gateway/${id}/config/update`,
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const STATUS = {
  available: true,
  enabled: true,
  balance_usd: 20,
  markup_percent: 5,
};
const SWITCH = "Model usage balance (USD)";

const renderCard = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          mutationCache: new MutationCache({ onError: () => {} }),
          defaultOptions: { mutations: { retry: false } },
        })
      }
    >
      <ManagedModelsCard
        status={STATUS}
        gatewayId="gw-1"
        canWrite
        onRetry={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );

beforeEach(() => {
  post.mockReset();
});

// Model usage balance is always enabled on hosted deployments with no
// enable/disable toggle and no dead-end account-team copy.
describe("Model usage balance is always enabled without a disable toggle", () => {
  it("never renders an enable/disable switch or account-team turn-on copy", () => {
    const { container } = renderCard();
    expect(screen.queryByRole("checkbox", { name: SWITCH })).toBeNull();
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/account team/i);
    expect(post).not.toHaveBeenCalled();
  });

  it("keeps the hosted card active and shows Add funds for an Owner or Admin at $0", () => {
    const { container } = renderCard({
      status: { ...STATUS, enabled: true, balance_usd: 0 },
      canWrite: true,
    });
    expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Add funds" })).toHaveAttribute(
      "href",
      "/dashboard/settings/billing#ai-gateway-credits",
    );
    expect(container.textContent).not.toMatch(/account team|balance is off/i);
  });

  it("guides a member to an Owner or Admin when balance is empty, with zero account-team copy", () => {
    const { container } = renderCard({
      status: { ...STATUS, enabled: true, balance_usd: 0 },
      canWrite: false,
    });
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Ask an organization Owner or Admin to add funds under Settings > Billing/,
    );
    expect(container.textContent).not.toMatch(/account team|balance is off/i);
  });

  it("renders a calm off-state notice with zero account-team copy when a self-hosted managed org is disabled", () => {
    const { container } = renderCard({
      status: { ...STATUS, enabled: false, balance_usd: 0 },
      canWrite: true,
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Model usage balance is off for this organization/,
    );
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
    expect(container.textContent).not.toMatch(/account team/i);
  });
});
