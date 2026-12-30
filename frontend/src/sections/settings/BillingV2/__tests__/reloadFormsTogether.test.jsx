import React from "react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

import AutoReloadSettingsCard from "../AutoReloadSettingsCard";
import AutoReloadForm from "../gateway-credits/AutoReloadForm";
import { useGatewayCreditSummary } from "../gateway-credits/api";
import { RELOAD_SETTINGS_KEY } from "../reloadSettings";

// One account on the server, two forms on the page.
const server = vi.hoisted(() => ({ enabled: false, card: null }));
const NEW_SERVER = {
  enabled: false,
  card: null,
  gone: false,
  reason: null,
  wait: 0,
  fails: false,
  saves: 0,
  summaryWait: 0,
  earlier: false,
  idle: null,
};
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
  enabled: server.earlier || (server.enabled && !server.gone),
  threshold_usd: 5,
  amount_usd: 30,
  has_payment_method: true,
  default_payment_method_id: state.default.id,
  reload_payment_method: server.enabled ? server.card : null,
  next_payment_method: state.default,
  next_daily_count_cap: 3,
  next_daily_amount_cap_usd: null,
  idle_reason: server.idle,
  last_failure_reason:
    server.enabled && !server.gone ? null : server.reason,
});

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: async (url) => {
      // As the server answers it now, however long the way takes.
      const { wait, fails, summaryWait } = server;
      const result = url === "/credits/" ? summary() : reload();
      await new Promise((resolve) =>
        setTimeout(resolve, url === "/credits/" ? summaryWait : wait),
      );
      if (url !== "/credits/" && fails) throw new Error("no answer");
      return { data: { result } };
    },
    put: async (url, body) => {
      server.saves += 1;
      server.earlier = false;
      server.enabled = (body.auto_reload ?? body).enabled;
      if (server.enabled) Object.assign(server, { card: state.default, gone: false });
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
  let client;
  beforeEach(async () => {
    Object.assign(server, NEW_SERVER);
    state.default = FIRST;
    client = new QueryClient({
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

  it("stays on when it is turned on again after the card was removed", async () => {
    const user = userEvent.setup();
    await user.click(reloadSwitch());
    await agreeAndSave(user);
    await card().findByText("Enabled");

    Object.assign(server, { enabled: false, reason: "payment_method_removed" });
    state.default = SECOND;
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(reloadSwitch()).not.toBeChecked());

    server.wait = 60; // cloud billing answers later than the summary
    await user.click(reloadSwitch());
    await agreeAndSave(user);
    expect(await card().findByText("Enabled")).toBeInTheDocument();
    expect(reloadSwitch()).toBeChecked();

    // The next save, of the alert alone, does not turn it off unseen.
    await user.click(form().getByRole("button", { name: "Save" }));
    expect(server.enabled).toBe(true);
    await agreeAndSave(user);
    await waitFor(() => expect(server.saves).toBe(3));
    expect(server.enabled).toBe(true);
  });

  // The payment provider took the card away. The account still says "on", so
  // its summary does not change when reload is turned on again.
  const loseTheCard = async () => {
    Object.assign(server, { gone: true, reason: "payment_method_removed" });
    state.default = SECOND;
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(reloadSwitch()).not.toBeChecked());
  };
  const reloadSwitch = () =>
    form().getByRole("checkbox", { name: "Auto-reload" });

  it.each([0, 60])(
    "follows the other form after the card was taken away, answer after %i ms",
    async (wait) => {
      const user = userEvent.setup();
      await user.click(reloadSwitch());
      await agreeAndSave(user);
      await card().findByText("Enabled");
      await loseTheCard();

      server.wait = wait;
      await user.click(card().getByLabelText("Enable automatic credit reload"));
      await user.click(
        card().getByLabelText("Authorize automatic credit reload"),
      );
      await user.click(
        card().getByRole("button", { name: "Save auto-reload settings" }),
      );
      expect(await card().findByText("Enabled")).toBeInTheDocument();
      await waitFor(() => expect(reloadSwitch()).toBeChecked());

      // A save of the alert alone does not turn it off unseen.
      await user.click(form().getByRole("button", { name: "Save" }));
      expect(server.enabled).toBe(true);
    },
  );

  it("does not say why it was off after it is turned on again", async () => {
    const user = userEvent.setup();
    await user.click(reloadSwitch());
    await agreeAndSave(user);
    await card().findByText("Enabled");
    await loseTheCard();
    expect(screen.getAllByText(/the card it charged was removed/)).toHaveLength(2);

    server.fails = true; // the card cannot be read after the save
    await user.click(reloadSwitch());
    await agreeAndSave(user);
    await waitFor(() => expect(server.saves).toBe(2));
    await waitFor(() =>
      expect(screen.queryByText(/the card it charged was removed/)).toBeNull(),
    );
    expect(reloadSwitch()).toBeChecked();
    expect(
      card().getByText(
        "Charges your card ending in 5555. At most 3 reloads and $90.00 a day.",
      ),
    ).toBeInTheDocument();
  });

  it("is not turned back by a read of the card that began before the save", async () => {
    const user = userEvent.setup();
    await user.click(reloadSwitch());
    await agreeAndSave(user);
    await card().findByText("Enabled");
    await loseTheCard();

    await user.click(reloadSwitch());
    const box = await form().findByRole("checkbox", { name: /^I agree/ });
    await waitFor(() => expect(box).toBeEnabled());
    await user.click(box);
    // The read under way still says that the card was removed. It arrives after
    // the save and before the summary, and no later read gets an answer.
    server.wait = 300;
    act(() => void client.invalidateQueries({ queryKey: RELOAD_SETTINGS_KEY }));
    Object.assign(server, { fails: true, summaryWait: 600 });
    await user.click(form().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(server.saves).toBe(2));
    await act(() => new Promise((resolve) => setTimeout(resolve, 1200)));
    expect(screen.queryByText(/the card it charged was removed/)).toBeNull();
    expect(reloadSwitch()).toBeChecked();
  });

  it("follows somebody else's change when only the card is read again", async () => {
    const readTheCard = () =>
      act(() => client.invalidateQueries({ queryKey: RELOAD_SETTINGS_KEY }));
    Object.assign(server, { enabled: true, card: FIRST });
    await readTheCard();
    await waitFor(() => expect(reloadSwitch()).toBeChecked());

    Object.assign(server, { enabled: false, reason: "card_declined" });
    await readTheCard();
    await waitFor(() => expect(reloadSwitch()).not.toBeChecked());
  });

  it("names an earlier reload until a save here has ended it", async () => {
    const user = userEvent.setup();
    server.earlier = true;
    await act(() => client.invalidateQueries());
    expect(await form().findByText(/set up earlier is still on/)).toBeVisible();
    expect(card().getByText("Enabled")).toBeInTheDocument();
    expect(reloadSwitch()).not.toBeChecked();

    await user.click(form().getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(form().queryByText(/set up earlier is still on/)).toBeNull(),
    );
    expect(card().queryByText("Enabled")).toBeNull();
  });

  // The credits form opened alone: nothing has read the reload before it.
  const openTheFormAlone = () => {
    cleanup();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <AutoReloadForm summary={summary()} canBuy />
      </QueryClientProvider>,
    );
  };

  it("ends no earlier reload before it could say that one is on", async () => {
    const user = userEvent.setup();
    Object.assign(server, { earlier: true, wait: 300 });
    openTheFormAlone();
    await user.click(form().getByRole("button", { name: "Save" }));
    expect(form().getByRole("alert")).toHaveTextContent(/^Checking whether/);
    expect(server.saves).toBe(0);
    expect(server.earlier).toBe(true);

    expect(await form().findByText(/set up earlier is still on/)).toBeVisible();
    expect(form().queryByText(/^Checking whether/)).toBeNull();
    await user.click(form().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(server.saves).toBe(1));
  });

  it("says that an earlier reload may be on when nobody could tell", async () => {
    const user = userEvent.setup();
    Object.assign(server, { earlier: true, fails: true });
    openTheFormAlone();
    expect(
      await form().findByText(/could not be checked.*saving this form ends it/i),
    ).toBeVisible();
    // The alert can still be changed then.
    await user.click(form().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(server.saves).toBe(1));
  });

  it("says in both forms that the limit for today is used", async () => {
    Object.assign(server, {
      enabled: true,
      card: FIRST,
      idle: "daily_limit_reached",
    });
    await act(() => client.invalidateQueries());
    await waitFor(() =>
      expect(
        screen.getAllByText(/adds nothing because the limit for today is used/),
      ).toHaveLength(2),
    );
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
