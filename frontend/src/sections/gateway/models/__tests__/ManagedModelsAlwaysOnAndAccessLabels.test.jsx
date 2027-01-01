import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { paths } from "src/routes/paths";
import { CREDITS_ANCHOR } from "src/sections/settings/BillingV2/gateway-credits/links";

import ManagedModelsCard from "../ManagedModelsCard";
import { accessChip } from "../accessChip";
import { ACCESS, ACCESS_LABELS, ACCESS_OPTIONS, buildCatalogRows } from "../catalogRows";
import { AccessCell } from "../catalog/cells";
import { comparisonFacts } from "../compare/comparisonFacts";
import { orgServedRow } from "../orgServed";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/gateway/${id}/config/update`,
      managedModels: "/agentcc/managed-models/",
      managedModelsCatalog: "/agentcc/managed-models/catalog/",
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderCard = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
        })
      }
    >
      <ManagedModelsCard
        status={{
          available: true,
          enabled: true,
          balance_usd: 20,
          allow_data_collection: false,
        }}
        gatewayId="gw-1"
        canWrite
        onRetry={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );

describe("PR B: Model usage balance always-on & Add funds UX", () => {
  it.each([true, false, undefined])(
    "renders always-active balance card with zero enable/disable switch and zero account-team copy (enabled=%s)",
    (enabled) => {
      const { container } = renderCard({
        status: {
          available: true,
          enabled,
          balance_usd: 20,
          allow_data_collection: false,
        },
      });
      expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
      expect(screen.getByText("Enabled")).toBeInTheDocument();
      expect(screen.getByText("$20.00")).toBeInTheDocument();
      expect(
        screen.queryByRole("checkbox", { name: "Model usage balance (USD)" }),
      ).toBeNull();
      expect(container.textContent).not.toMatch(/account team/i);
      expect(container.textContent).not.toMatch(/balance is off/i);
      expect(container.textContent).not.toMatch(/vercel/i);
    },
  );

  it("shows $0 warning with Add funds CTA linking to Settings > Billing for Owner/Admin", () => {
    const { container } = renderCard({
      status: {
        available: true,
        enabled: true,
        balance_usd: 0,
        allow_data_collection: false,
      },
      canWrite: true,
    });
    const expectedHref = `${paths.dashboard.settings.billing}#${CREDITS_ANCHOR}`;
    const addFunds = screen.getByRole("link", { name: "Add funds" });
    expect(addFunds).toHaveAttribute("href", expectedHref);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/HTTP 402/i);
    expect(alert).toHaveTextContent(/own provider keys still work/i);
    expect(container.textContent).not.toMatch(/account team/i);
  });

  it("guides Member to Owner/Admin at $0 without Add funds link or account-team copy", () => {
    const { container } = renderCard({
      status: {
        available: true,
        enabled: true,
        balance_usd: 0,
        allow_data_collection: false,
      },
      canWrite: false,
    });
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/Owner or Admin/i);
    expect(alert).toHaveTextContent(/own provider keys still work/i);
    expect(container.textContent).not.toMatch(/account team/i);
  });

  it("stays 100% inert (null) on self-hosted / unavailable deployments", () => {
    const { container } = renderCard({
      status: { available: false, enabled: false, balance_usd: null },
      canWrite: true,
    });
    expect(container).toBeEmptyDOMElement();
  });
});

describe("PR B: Gateway Models access labels (Requires API key / Retired / Not synced, no · off)", () => {
  it("uses Requires API key for ACCESS.NONE filter and label while preserving ACCESS.NONE value", () => {
    expect(ACCESS.NONE).toBe("none");
    expect(ACCESS_LABELS[ACCESS.NONE]).toBe("Requires API key");
    expect(ACCESS_OPTIONS.find((o) => o.value === ACCESS.NONE)?.label).toBe(
      "Requires API key",
    );
  });

  it("distinguishes Requires API key, Retired (410), and Not synced (unpushed provider) accurately", () => {
    const now = Date.parse("2027-01-02T00:00:00Z");
    const rows = buildCatalogRows(
      [
        {
          id: "bfl/flux-image",
          name: "Flux Image",
          vendor: "bfl",
          output_modalities: ["image"],
        },
        {
          id: "openai/retired-model",
          name: "Retired Model",
          vendor: "openai",
          input_per_mtok: 1,
          output_per_mtok: 2,
          expiration_date: "2026-06-01",
        },
        {
          id: "anthropic/unpushed-only",
          name: "Unpushed Only",
          vendor: "anthropic",
          managed_allowed: false,
          input_per_mtok: 1,
          output_per_mtok: 2,
        },
      ],
      {
        now,
        managedStatus: { available: true, enabled: false },
        providers: [
          {
            id: "anthropic",
            name: "anthropic",
            display_name: "Anthropic",
            pushed: false,
            status_reason: "not pushed: the stored credential cannot be read",
            models: ["unpushed-only"],
          },
        ],
      },
    );

    const imageRow = rows.find((r) => r.id === "bfl/flux-image");
    expect(imageRow.access).toBe(ACCESS.NONE);
    expect(imageRow.accessLabel).toBe("Requires API key");
    expect(accessChip(imageRow).label).toBe("Requires API key");
    expect(comparisonFacts(imageRow).access.value).toBe("Requires API key");

    const retiredRow = rows.find((r) => r.id === "openai/retired-model");
    expect(retiredRow.access).toBe(ACCESS.NONE);
    expect(retiredRow.accessLabel).toBe("Retired");
    expect(accessChip(retiredRow).label).toBe("Retired");
    expect(comparisonFacts(retiredRow).access.value).toBe("Retired");

    const unsyncedCatalogRow = rows.find((r) => r.id === "anthropic/unpushed-only");
    expect(unsyncedCatalogRow.access).toBe(ACCESS.NONE);
    expect(unsyncedCatalogRow.accessLabel).toBe("Not synced");
    expect(accessChip(unsyncedCatalogRow).label).toBe("Not synced");

    const unsyncedOrgRow = orgServedRow("custom/my-model", [
      {
        id: "custom",
        name: "custom",
        display_name: "Custom",
        pushed: false,
        status_reason: "not pushed: invalid field",
        models: ["my-model"],
      },
    ]);
    expect(unsyncedOrgRow.access).toBe(ACCESS.NONE);
    expect(unsyncedOrgRow.accessLabel).toBe("Not synced");
    expect(accessChip(unsyncedOrgRow).label).toBe("Not synced");
  });

  it("never renders Future AGI credits · off when hosted managed models are available", () => {
    const [row] = buildCatalogRows(
      [
        {
          id: "openai/gpt-4o",
          name: "GPT-4o",
          vendor: "openai",
          input_per_mtok: 2.5,
          output_per_mtok: 10,
        },
      ],
      {
        providers: [],
        managedStatus: { available: true, enabled: false },
      },
    );
    expect(row.managedOn).toBe(true);
    expect(accessChip(row)).toEqual({
      tone: "healthy",
      label: "Future AGI credits",
    });
    expect(comparisonFacts(row).access.value).toBe("Future AGI credits");
    const { container } = render(<AccessCell data={row} />);
    expect(within(container).getByText("Future AGI credits")).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/·\s*off/i);
  });
});
