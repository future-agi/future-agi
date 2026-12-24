import React from "react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "src/utils/test-utils";

import AutoReloadSettingsCard from "../AutoReloadSettingsCard";
import AutoReloadForm from "../gateway-credits/AutoReloadForm";
import { useGatewayCreditSummary } from "../gateway-credits/api";

// One account on the server, two forms on the page.
const server = vi.hoisted(() => ({ enabled: false, card: null }));
const FIRST = { id: "pm_unit_4242", brand: "visa", last4: "4242" };
const SECOND = { id: "pm_unit_5555", brand: "visa", last4: "5555" };
const state = { default: FIRST };

const summary = () => ({
  enabled: true,
  wallet_enabled: true,
  billing_available: true,
  low_balance_threshold_usd: null,
  min_topup_usd: "25.00",
  auto_reload: {
    enabled: server.enabled,
    threshold_usd: "5.00",
    amount_usd: "30.00",
    disabled_reason: "",
  },
});
const reload = () => ({
  available: true,
  enabled: server.enabled,
  threshold_usd: 5,
  amount_usd: 30,
  has_payment_method: true,
  default_payment_method_id: state.default.id,
  reload_payment_method: server.enabled ? server.card : null,
  next_payment_method: state.default,
  next_daily_count_cap: 3,
  next_daily_amount_cap_usd: null,
  idle_reason: null,
});

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => ({
      data: { result: url === "/credits/" ? summary() : reload() },
    }),
    put: async (url, body) => {
      server.enabled = (body.auto_reload ?? body).enabled;
      if (server.enabled) server.card = state.default;
      return { data: { result: url === "/reload/" ? reload() : {} } };
    },
  },
  endpoints: {
    gateway: { managedCredits: "/credits/", managedCreditSettings: "/save/" },
    settings: { v2: { autoReload: "/reload/" } },
  },
}));

function Page() {
  const { data } = useGatewayCreditSummary();
  return (
    <>
      <AutoReloadSettingsCard />
      {data && <AutoReloadForm summary={data} canBuy />}
    </>
  );
}

const card = () => within(screen.getByTestId("auto-reload-card"));
const form = () =>
  within(screen.getByRole("region", { name: "Low balance and auto-reload" }));
const agreeAndSave = async (user) => {
  const box = await form().findByRole("checkbox", { name: /^I agree/ });
  await waitFor(() => expect(box).toBeEnabled());
  await user.click(box);
  await user.click(form().getByRole("button", { name: "Save" }));
};

describe("the two forms of automatic reload on one page", () => {
  beforeEach(async () => {
    Object.assign(server, { enabled: false, card: null });
    state.default = FIRST;
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <Page />
      </QueryClientProvider>,
    );
    await screen.findByTestId("auto-reload-card");
    await screen.findByRole("region", { name: "Low balance and auto-reload" });
  });

  it("shows on the card what was saved in the credits form", async () => {
    const user = userEvent.setup();
    expect(card().queryByText("Enabled")).toBeNull();
    await user.click(form().getByRole("checkbox", { name: "Auto-reload" }));
    await agreeAndSave(user);

    expect(await card().findByText("Enabled")).toBeInTheDocument();
    expect(card().getByText(/card ending in 4242/)).toBeInTheDocument();

    // The person makes another card the default and saves here once more.
    state.default = SECOND;
    await user.click(
      card().getByLabelText("Authorize automatic credit reload"),
    );
    await user.click(
      card().getByLabelText("Authorize automatic credit reload"),
    );
    await user.click(
      card().getByRole("button", { name: "Save auto-reload settings" }),
    );
    expect(
      await form().findByText(/to your card ending in 5555/),
    ).toBeInTheDocument();
    expect(await card().findByText(/card ending in 5555/)).toBeInTheDocument();
  });

  it("shows in the credits form what was turned off on the card", async () => {
    const user = userEvent.setup();
    await user.click(form().getByRole("checkbox", { name: "Auto-reload" }));
    await agreeAndSave(user);
    await card().findByText("Enabled");

    await user.click(card().getByLabelText("Enable automatic credit reload"));
    await user.click(
      card().getByRole("button", { name: "Save auto-reload settings" }),
    );
    await waitFor(() =>
      expect(
        form().getByRole("checkbox", { name: "Auto-reload" }),
      ).not.toBeChecked(),
    );
  });
});
