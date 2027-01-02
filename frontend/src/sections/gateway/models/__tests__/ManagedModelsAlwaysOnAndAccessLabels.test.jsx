import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { creditKeys } from "src/sections/settings/BillingV2/gateway-credits/api";
import { GatewayContext } from "../../context/GatewayContext";
import { classify } from "../../utils/managedRefusals";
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
  it.each([true, undefined])(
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
        managedStatus: { available: true, enabled: true },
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
        managedStatus: { available: true, enabled: true },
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


describe("Follow-up P1-2 / P2-2 / P2-4 regressions (RED -> GREEN)", () => {
  it("P1-2: respects enabled=false on self-hosted operator-managed deployments without false Enabled or Add funds", () => {
    const { container } = render(
      <ManagedModelsCard
        status={{ available: true, enabled: false, balance_usd: 10 }}
        gatewayId="gw-1"
        canWrite
      />,
    );
    expect(screen.queryByText("Enabled")).toBeNull();
    expect(screen.queryByRole("link", { name: /Add funds/i })).toBeNull();
    expect(container.textContent).not.toMatch(/account team/i);
    expect(screen.getByRole("alert")).toHaveTextContent(
      /off for this organization/i,
    );
  });

  it("P1-2: hides cloud Add funds CTA when billing_available is false or confirmed self-hosted", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(creditKeys.summary, {
      data: { result: { available_usd: 0, billing_available: false } },
    });
    const { container } = render(
      <QueryClientProvider client={client}>
        <ManagedModelsCard
          status={{ available: true, enabled: true, balance_usd: 0 }}
          gatewayId="gw-1"
          canWrite
        />
      </QueryClientProvider>,
    );
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Add funds/i })).toBeNull();
    expect(screen.getByRole("alert")).not.toHaveTextContent(/Select Add funds/i);
    expect(screen.getByRole("alert")).toHaveTextContent(/administrator/i);
    expect(container.textContent).not.toMatch(/account team/i);

    const { unmount } = render(
      <GatewayContext.Provider
        value={{ hosted: false, deploymentModeConfirmed: true }}
      >
        <ManagedModelsCard
          status={{ available: true, enabled: true, balance_usd: 0 }}
          gatewayId="gw-1"
          canWrite
        />
      </GatewayContext.Provider>,
    );
    expect(screen.queryByRole("link", { name: /Add funds/i })).toBeNull();
    unmount();
  });

  it("P1-2: buildCatalogRows respects managedStatus.enabled=false on self-hosted managed deployments", () => {
    const [noKey, withByok] = buildCatalogRows(
      [
        {
          id: "anthropic/claude-sonnet-4-5",
          name: "Claude Sonnet 4.5",
          vendor: "anthropic",
          output_modalities: ["text"],
          input_per_mtok: 3,
          output_per_mtok: 15,
        },
        {
          id: "openai/gpt-4o",
          name: "GPT-4o",
          vendor: "openai",
          output_modalities: ["text"],
          input_per_mtok: 2.5,
          output_per_mtok: 10,
        },
      ],
      {
        managedStatus: { available: true, enabled: false },
        providers: [
          { id: "openai", name: "OpenAI", pushed: true, models: ["gpt-4o"] },
        ],
      },
    );
    expect(noKey.managedOn).toBe(false);
    expect(noKey.access).toBe(ACCESS.NONE);
    expect(noKey.accessLabel).toBe("Requires API key");
    expect(withByok.managedOn).toBe(false);
    expect(withByok.access).toBe(ACCESS.OWN_KEY);
    expect(withByok.accessLabel).toBe("Own key");
  });

  it("P2-2: 403 future_agi_credits_off refusal removes account-team dead-end copy", () => {
    const refusal = classify(403, "future_agi_credits_off");
    expect(refusal.body).not.toMatch(/account team/i);
    expect(refusal.action?.label || "").not.toMatch(/account team/i);
  });

  it("P2-4: retired check runs before non-chat/unpriced and keeps retired tooltip over unpushed BYOK; video models are Not supported", () => {
    const rows = buildCatalogRows(
      [
        {
          id: "openai/dall-e-2",
          name: "DALL-E 2",
          vendor: "openai",
          endpoint_type: "images",
          output_modalities: ["image"],
          expiration_date: "2024-01-01",
        },
        {
          id: "openai/unpriced-retired",
          name: "Unpriced Retired",
          vendor: "openai",
          output_modalities: ["text"],
          unpriced: true,
          expiration_date: "2024-01-01",
        },
        {
          id: "mistral/retired-unpushed",
          name: "Retired Unpushed",
          vendor: "mistral",
          output_modalities: ["text"],
          input_per_mtok: 1,
          output_per_mtok: 2,
          expiration_date: "2024-01-01",
        },
        {
          id: "alibaba/happyhorse-1.0",
          name: "HappyHorse Video",
          vendor: "alibaba",
          endpoint_type: "video",
          output_modalities: ["video"],
        },
      ],
      {
        managedStatus: { available: true, enabled: true },
        providers: [
          {
            id: "mistral",
            name: "Mistral",
            pushed: false,
            status_reason: "Bad key",
            models: ["retired-unpushed"],
          },
        ],
      },
    );
    const byId = Object.fromEntries(rows.map((r) => [r.id, r]));
    expect(byId["openai/dall-e-2"].accessLabel).toBe("Retired");
    expect(byId["openai/dall-e-2"].accessReason).toMatch(/retired/i);
    expect(byId["openai/unpriced-retired"].accessLabel).toBe("Retired");
    expect(byId["mistral/retired-unpushed"].accessLabel).toBe("Retired");
    expect(byId["mistral/retired-unpushed"].accessReason).toMatch(/retired/i);
    expect(byId["mistral/retired-unpushed"].accessReason).not.toMatch(
      /not synced/i,
    );
    expect(byId["alibaba/happyhorse-1.0"].access).toBe(ACCESS.NONE);
    expect(byId["alibaba/happyhorse-1.0"].accessLabel).toBe("Not supported");
  });
});
