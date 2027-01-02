import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  userEvent,
  waitFor,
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
  it("is titled Model usage balance (USD), has no enable/disable toggle, and never says managed", () => {
    const { container } = renderCard({
      status: { ...STATUS, enabled: true, balance_usd: 0 },
    });
    expect(screen.getByText("Model usage balance (USD)")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: SWITCH })).toBeNull();
    expect(container).toHaveTextContent("billed at the provider list price");
    // One price, the catalog's: no margin, percentage or "Future AGI price".
    expect(container).not.toHaveTextContent(/markup|future agi price|%/i);
    expect(container).not.toHaveTextContent(/managed/i);
    expect(container).not.toHaveTextContent(/account team/i);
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

  it("respects enabled: false on self-hosted managed deployments without false Enabled or account-team copy", () => {
    const { container } = renderCard({ status: { ...STATUS, enabled: false } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Model usage balance is off for this organization.",
    );
    expect(screen.queryByText("Enabled")).toBeNull();
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: SWITCH })).toBeNull();
    expect(container).not.toHaveTextContent(/account team/i);
    expect(post).not.toHaveBeenCalled();
  });

  it("warns at $0 with HTTP 402 and an Add funds CTA for Owner/Admin without extra credit GETs", () => {
    renderCard({ status: { ...STATUS, enabled: true, balance_usd: 0 } });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      /model usage balance is \$0\.00.*refuses requests to gateway-billed models \(HTTP 402\)/,
    );
    expect(alert).toHaveTextContent(/Select Add funds to top up; your own provider keys still work\./);
    expect(alert).not.toHaveTextContent(/account team/i);
    const addFunds = screen.getByRole("link", { name: "Add funds" });
    expect(addFunds).toHaveAttribute(
      "href",
      "/dashboard/settings/billing#ai-gateway-credits",
    );
    expect(get).not.toHaveBeenCalled();
  });

  it("cuts the balance to the cent, never rounding it up", () => {
    renderCard({ status: { ...STATUS, balance_usd: 34.999336 } });
    expect(screen.getByText("$34.999336")).toBeInTheDocument();
    expect(screen.queryByText("$35.00")).not.toBeInTheDocument();
  });

  it("shows the status badge and balance under the labels the console uses", () => {
    renderCard({ status: { ...STATUS, enabled: true } });
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(screen.getByText("Usage balance (USD)")).toBeInTheDocument();
  });

  // A deployment that offers no managed models has nothing to show, so
  // the Models page renders no card (100% inert on self-hosted / OSS).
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

  it("hides Add funds for members and guides them to an Owner or Admin at $0", () => {
    renderCard({ canWrite: false, status: { ...STATUS, balance_usd: 0 } });
    expect(screen.queryByRole("link", { name: "Add funds" })).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Ask an organization Owner or Admin to add funds under Settings > Billing/,
    );
  });

  it("shows Add funds for an Owner or Admin and no read-only turn-off note", () => {
    renderCard({ canWrite: true });
    expect(screen.getByRole("link", { name: "Add funds" })).toBeInTheDocument();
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
