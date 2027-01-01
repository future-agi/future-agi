import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { GATEWAY_CONFIG_QUERY_KEY } from "../providers/hooks/gatewayConfigCache";
import {
  MANAGED_MODELS_QUERY_KEY,
  useManagedModelsStatus,
} from "./hooks/useManagedModels";
import ManagedModelsCard from "./ManagedModelsCard";

const { post, get, snackbars } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  snackbars: [],
}));

vi.mock("src/utils/axios", () => ({
  default: { post, get },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/gateway/${id}/config/update`,
      managedModels: "/managed-models",
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

const STATUS = {
  available: true,
  enabled: true,
  balance_usd: 20,
  markup_percent: 5,
};

const newClient = () =>
  new QueryClient({
    mutationCache: new MutationCache({ onError: () => {} }),
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

const renderCard = (props = {}, client = newClient()) =>
  render(
    <QueryClientProvider client={client}>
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
  get.mockReset();
  post.mockReset();
  snackbars.length = 0;
});

const SWITCH = "Model usage balance (USD)";

describe("ManagedModelsCard", () => {
  it("is titled Future AGI credits and never says managed", () => {
    const { container } = renderCard({
      status: { ...STATUS, enabled: true, balance_usd: 0 },
    });
    expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
    expect(screen.getByLabelText(SWITCH)).toBeInTheDocument();
    expect(container).toHaveTextContent("billed at the provider list price");
    // One price, the catalog's: no margin, percentage or "Future AGI price".
    expect(container).not.toHaveTextContent(/markup|future agi price|%/i);
    expect(container).not.toHaveTextContent(/managed/i);
  });

  it("qualifies the one-key promise with credit eligibility", () => {
    renderCard();
    expect(
      screen.getByText(/Call eligible catalog models with one Future AGI key/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/drawn from your organization.s model usage balance/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/every catalog(?:ue)? model/i),
    ).not.toBeInTheDocument();
  });

  it("shows the balance and no markup", () => {
    renderCard();
    expect(screen.queryByText("Markup")).toBeNull();
    expect(screen.queryAllByText(/5%/)).toHaveLength(0);
    expect(
      screen.getByText("Usage balance (USD)").nextSibling,
    ).toHaveTextContent("$20.00");
    expect(screen.getByText("Enabled")).toBeInTheDocument();
  });

  it("does not expose the new credits switch to an organization that is not enabled", () => {
    renderCard({ status: { ...STATUS, enabled: false } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Model usage balance is off for this organization.",
    );
    expect(screen.queryByLabelText(SWITCH)).toBeNull();
    expect(screen.queryByText("Usage balance (USD)")).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it("sends nothing when the confirmation is cancelled", async () => {
    renderCard();
    await userEvent.click(screen.getByLabelText(SWITCH));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(post).not.toHaveBeenCalled();
  });

  it("confirms before disabling too", async () => {
    post.mockResolvedValue({ data: { status: true, result: {} } });
    renderCard({ status: { ...STATUS, enabled: true } });

    await userEvent.click(screen.getByLabelText(SWITCH));
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "Requests billed to your usage balance are refused",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Turn off balance" }),
    );

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/gateway/gw-1/config/update",
        { managed_models: { enabled: false } },
        expect.any(Object),
      ),
    );
  });

  it("D4: the turn off confirm has an X, a one line consequence and a verb named red action", async () => {
    renderCard({ status: { ...STATUS, enabled: true } });
    await userEvent.click(screen.getByLabelText(SWITCH));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Turn off balance" }),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toMatch(/console;/);
  });

  it("warns that a sync failure leaves the gateway on the old setting", async () => {
    post.mockResolvedValue({
      data: {
        status: true,
        result: { gateway_synced: false, gateway_warning: "Sync failed." },
      },
    });
    renderCard();
    await userEvent.click(screen.getByLabelText(SWITCH));
    await userEvent.click(
      screen.getByRole("button", { name: "Turn off balance" }),
    );

    // NG-34: saved, not applied: one warning that says so, never the
    // "Future AGI credits turned on" success toast.
    await waitFor(() =>
      expect(snackbars).toContainEqual({
        message: "Saved, but the gateway did not apply it: Sync failed.",
        options: { variant: "warning" },
      }),
    );
    expect(snackbars).not.toContainEqual(
      expect.objectContaining({ options: { variant: "success" } }),
    );
  });

  it("reports a failed save", async () => {
    post.mockRejectedValue({ statusCode: 400, result: "Gateway error: down" });
    renderCard();
    await userEvent.click(screen.getByLabelText(SWITCH));
    await userEvent.click(
      screen.getByRole("button", { name: "Turn off balance" }),
    );

    await waitFor(() =>
      expect(snackbars).toContainEqual({
        message: "Gateway error: down",
        options: { variant: "error" },
      }),
    );
  });

  it("warns that requests are refused when an enabled org has no credit", () => {
    renderCard({ status: { ...STATUS, enabled: true, balance_usd: 0 } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      /model usage balance is empty.*refuses requests to gateway-billed models \(HTTP 402\)/,
    );
  });

  it("cuts the balance to the cent, never rounding it up", () => {
    renderCard({ status: { ...STATUS, balance_usd: 34.999336 } });
    expect(screen.getByText("$34.999336")).toBeInTheDocument();
    expect(screen.queryByText("$35.00")).not.toBeInTheDocument();
  });

  // The console sells no credit (no /agentcc/managed-credits/ API): a used-up
  // balance says who adds credit, with no Billing link and no credit read.
  it("says who adds used-up credit, with no Billing link and no credit request", () => {
    renderCard({ status: { ...STATUS, enabled: true, balance_usd: 0 } });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      "Your model usage balance is empty, so the gateway refuses requests to gateway-billed models (HTTP 402). Contact your Future AGI account team to top up; your own provider keys still work.",
    );
    expect(within(alert).queryByRole("link")).toBeNull();
    expect(screen.queryByText(/Billing/)).toBeNull();
    expect(get).not.toHaveBeenCalled();
  });

  it("shows the switch state and balance under the labels the console uses", () => {
    renderCard({ status: { ...STATUS, enabled: true } });
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(screen.getByText("Usage balance (USD)")).toBeInTheDocument();
  });

  it("states the off state without a credit exhaustion warning", () => {
    renderCard({ status: { ...STATUS, enabled: false, balance_usd: 0 } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Model usage balance is off for this organization.",
    );
    expect(screen.queryByText(/model usage balance is empty/)).toBeNull();
  });

  // A deployment that offers no managed models has nothing to switch on, so
  // the Models page shows no card rather than a refusal.
  it("renders nothing when the deployment has no managed models", () => {
    const { container } = renderCard({
      status: {
        available: false,
        enabled: true,
        balance_usd: null,
        markup_percent: null,
      },
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("locks the switch without write access", () => {
    renderCard({ canWrite: false });
    expect(screen.getByLabelText(SWITCH)).toBeDisabled();
    // Who can turn it off, by role, and where they do it.
    const line = screen.getByText(
      "Only an Owner or Admin can turn off the model usage balance, here on the Models page. Ask an Owner or Admin of this organization.",
    );
    expect(line.tagName).toBe("P");
    expect(screen.queryByText(/Owner or Admin only:/)).toBeNull();
  });

  it("shows an Owner or Admin an enabled switch and no read-only note", () => {
    renderCard({ canWrite: true });
    expect(screen.getByLabelText(SWITCH)).toBeEnabled();
    expect(
      screen.queryByText(/Only an Owner or Admin can turn off/),
    ).toBeNull();
    expect(screen.queryByText(/Ask an Owner or Admin/)).toBeNull();
  });
});

describe("the data-collection switch", () => {
  const dataSwitch = () =>
    screen.getByTestId("managed-allow-data-collection-switch");
  const noDataSwitch = () =>
    screen.queryByTestId("managed-allow-data-collection-switch");
  const clientWithSavedConfig = (managedModels) => {
    const client = newClient();
    client.setQueryData([GATEWAY_CONFIG_QUERY_KEY, "gw-1"], {
      managed_models: managedModels,
    });
    return client;
  };

  it.each([
    [true, false],
    [false, true],
  ])(
    "shows the live status (%s) over an older saved config (%s)",
    (live, cached) => {
      renderCard(
        { status: { ...STATUS, allow_data_collection: live } },
        clientWithSavedConfig({ enabled: true, allow_data_collection: cached }),
      );
      expect(dataSwitch().checked).toBe(live);
      expect(screen.queryByText("Unknown")).toBeNull();
    },
  );

  it.each([true, false])(
    "uses the saved config (%s) when the status does not report the setting",
    (cached) => {
      renderCard(
        {},
        clientWithSavedConfig({ enabled: true, allow_data_collection: cached }),
      );
      expect(dataSwitch().checked).toBe(cached);
    },
  );

  it.each([
    ["no saved config is read", undefined],
    ["the saved config has no value either", { enabled: true }],
  ])("says unknown, not off, when %s", (_case, managedModels) => {
    renderCard(
      {},
      managedModels ? clientWithSavedConfig(managedModels) : newClient(),
    );
    expect(screen.getByText("Unknown")).toBeInTheDocument();
    expect(noDataSwitch()).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["Turn off", false],
    ["Turn on", true],
  ])("can %s collection while the setting is unknown", async (verb, allow) => {
    post.mockResolvedValue({ data: { result: { gateway_synced: true } } });
    renderCard();
    await userEvent.click(
      screen.getByRole("button", {
        name: `${verb} unverified data-collection catalogs`,
      }),
    );
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][1]).toEqual({
      managed_models: { allow_data_collection: allow },
    });
  });

  it("stays off until it is turned on, and saves only that setting", async () => {
    post.mockResolvedValue({ data: { result: { gateway_synced: true } } });
    renderCard({ status: { ...STATUS, allow_data_collection: false } });
    expect(dataSwitch()).not.toBeChecked();
    expect(post).not.toHaveBeenCalled();
    await userEvent.click(dataSwitch());
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    // The whole body: no zero-data-retention or other policy field goes along.
    expect(post.mock.calls[0][1]).toEqual({
      managed_models: { allow_data_collection: true },
    });
    await waitFor(() =>
      expect(snackbars.map((s) => s.message)).toEqual([
        "Data-collection policy updated",
      ]),
    );
  });

  it("shows the saved value when the status cannot be read again", async () => {
    post.mockResolvedValue({ data: { result: { gateway_synced: true } } });
    get.mockRejectedValue(new Error("down"));
    const client = newClient();
    client.setQueryData([MANAGED_MODELS_QUERY_KEY], {
      ...STATUS,
      allow_data_collection: false,
    });
    const LiveCard = () => {
      const { data } = useManagedModelsStatus();
      return <ManagedModelsCard status={data} gatewayId="gw-1" canWrite />;
    };
    render(
      <QueryClientProvider client={client}>
        <LiveCard />
      </QueryClientProvider>,
    );
    await userEvent.click(dataSwitch());
    await waitFor(() => expect(get).toHaveBeenCalled());
    await waitFor(() => expect(dataSwitch()).toBeChecked());
  });

  it("shows a saved opt-in, and does not call a setting the gateway missed applied", async () => {
    post.mockResolvedValue({ data: { result: { gateway_synced: false } } });
    renderCard({ status: { ...STATUS, allow_data_collection: true } });
    expect(dataSwitch()).toBeChecked();
    await userEvent.click(dataSwitch());
    await waitFor(() => expect(snackbars).toHaveLength(1));
    expect(snackbars[0].options.variant).toBe("warning");
  });

  it("is read-only for a member", () => {
    renderCard({
      canWrite: false,
      status: { ...STATUS, allow_data_collection: false },
    });
    expect(dataSwitch()).toBeDisabled();
  });

  it("gives a member no choice to make while the setting is unknown", () => {
    renderCard({ canWrite: false });
    expect(screen.getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Turn o/ })).toBeNull();
  });

  it("does not expose underlying gateway vendor names in user-facing copy", () => {
    const { container } = renderCard({
      status: { ...STATUS, allow_data_collection: false },
    });
    expect(container.textContent).not.toMatch(/vercel/i);
  });
});
