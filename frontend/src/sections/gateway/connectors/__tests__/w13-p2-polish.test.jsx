import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

import { creditKeys } from "src/sections/settings/BillingV2/gateway-credits/api";
import ManagedModelsCard from "../../models/ManagedModelsCard";
import { buildCatalogRows } from "../../models/catalogRows";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/gateway/${id}/config/update`,
      managedCreditEntries: "/agentcc/managed-credits/entries/",
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("Wave-13 P2 polish: Models release dates and Usage balance display", () => {
  it("renders crisp Usage balance from alias fields or cached credit summary instead of bare dash", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    client.setQueryData(creditKeys.summary, {
      data: { result: { available_usd: 248.42 } },
    });

    const { rerender } = render(
      <QueryClientProvider client={client}>
        <ManagedModelsCard
          status={{ available: true, enabled: true }}
          gatewayId="gw-1"
          canWrite
          onRetry={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByText("$248.42")).toBeInTheDocument();
    expect(screen.queryByText("—")).toBeNull();

    rerender(
      <QueryClientProvider client={client}>
        <ManagedModelsCard
          status={{ available: true, enabled: true, available_usd: 125.5 }}
          gatewayId="gw-1"
          canWrite
          onRetry={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByText("$125.50")).toBeInTheDocument();
  });

  it("resolves verified real release dates when created is absent or ISO release_date is provided", () => {
    const rows = buildCatalogRows(
      [
        {
          id: "openai/gpt-5",
          name: "GPT-5",
          input_per_mtok: 1.25,
          output_per_mtok: 10.0,
          context_length: 400000,
        },
        {
          id: "anthropic/claude-opus-4-5",
          name: "Claude Opus 4.5",
          release_date: "2025-11-24",
          input_per_mtok: 5.0,
          output_per_mtok: 25.0,
          context_length: 200000,
        },
        {
          id: "deepseek/deepseek-v4.1-flash-1017",
          name: "DeepSeek V4.1 Flash",
          created: 1792195200000, // ms timestamp normalized to seconds
          input_per_mtok: 0.14,
          output_per_mtok: 0.28,
          context_length: 128000,
        },
      ],
      { managedStatus: { available: true, enabled: true } },
    );
    expect(rows[0].released).toBe(Math.floor(Date.parse("2025-08-07") / 1000));
    expect(rows[1].released).toBe(Math.floor(Date.parse("2025-11-24") / 1000));
    expect(rows[2].released).toBe(1792195200);
  });
});
