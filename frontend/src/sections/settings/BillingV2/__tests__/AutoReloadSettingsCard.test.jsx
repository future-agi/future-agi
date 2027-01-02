import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockGet = vi.fn();
const mockPut = vi.fn();
const mockSnackbar = vi.fn();
const org = vi.hoisted(() => ({ level: 15 }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    put: (...args) => mockPut(...args),
  },
  endpoints: {
    settings: {
      v2: {
        autoReload: "/usage/v2/auto-reload/",
      },
    },
  },
}));

vi.mock("src/utils/format-number", () => ({
  fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockSnackbar(...args),
}));

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const MOCK_AUTO_RELOAD_OFF = {
  data: {
    result: {
      available: true,
      enabled: false,
      threshold_usd: null,
      amount_usd: null,
      has_payment_method: true,
      default_payment_method_id: "pm_card_4242",
      consent_version: "auto-reload-v1",
      consent_terms: "I authorize automatic credit reloads.",
      min_threshold_usd: 5,
      min_amount_usd: 25,
    },
  },
};

describe("AutoReloadSettingsCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    org.level = 15;
    mockGet.mockResolvedValue(MOCK_AUTO_RELOAD_OFF);
  });

  // The server refuses a change by a Member; the card says so from the start.
  it.each([
    [3, "shows a Member every control, disabled, with the reason"],
    [8, "lets an Admin change it"],
  ])("level %i: %s", async (level) => {
    org.level = level;
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          enabled: true,
          threshold_usd: 5,
          amount_usd: 25,
        },
      },
    });
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    const reason =
      "Only an organization Owner or Admin can change automatic credit reload.";
    const toggle = await screen.findByLabelText(
      "Enable automatic credit reload",
    );
    const save = screen.getByRole("button", {
      name: "Save auto-reload settings",
    });
    const controls = [
      toggle,
      save,
      screen.getByLabelText("Reload when balance is at or below (USD)"),
      screen.getByLabelText("Auto-reload amount (USD)"),
      screen.getByLabelText("Authorize automatic credit reload"),
    ];
    expect(controls.map((control) => control.disabled)).toEqual(
      controls.map(() => level === 3),
    );
    expect(screen.queryAllByText(reason)).toHaveLength(level === 3 ? 1 : 0);
    if (level !== 3) return;
    for (const control of controls) {
      expect(control).toHaveAccessibleDescription(reason);
    }
  });

  it("blocks saving enabled auto-reload until consent is checked, then persists via PUT", async () => {
    mockPut.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          enabled: true,
          threshold_usd: 5,
          amount_usd: 25,
        },
      },
    });

    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );

    const toggle = screen.getByLabelText("Enable automatic credit reload");
    fireEvent.click(toggle);

    // Attempt save without consent -> inline error, no PUT sent
    fireEvent.click(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    );
    expect(
      await screen.findByText(/Accept the automatic reload authorization/i),
    ).toBeInTheDocument();
    expect(mockPut).not.toHaveBeenCalled();

    // Check consent and save -> sends exact PUT payload
    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    );

    await waitFor(() => {
      expect(mockPut).toHaveBeenCalledWith("/usage/v2/auto-reload/", {
        enabled: true,
        threshold_usd: 5,
        amount_usd: 25,
        consent_version: "auto-reload-v1",
        payment_method_id: "pm_card_4242",
      });
    });
    expect(mockSnackbar).toHaveBeenCalledWith(
      "Automatic credit reload enabled",
      { variant: "success" },
    );
  });

  it("shows the reason from the response body when the card is not the organization's", async () => {
    // The shared client rejects with the response body itself.
    mockPut.mockRejectedValue({
      status: false,
      result: "Payment method does not belong to this organization.",
      statusCode: 400,
    });

    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    fireEvent.click(
      await screen.findByLabelText("Enable automatic credit reload"),
    );
    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    );

    expect(
      await screen.findByText(
        "Payment method does not belong to this organization.",
      ),
    ).toBeInTheDocument();
  });

  it("tells the owner when a declined card turned auto-reload off", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          threshold_usd: 5,
          amount_usd: 25,
          last_failure_reason: "card_declined",
        },
      },
    });

    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    expect(
      await screen.findByText(
        /Automatic reload was turned off because your card was declined/i,
      ),
    ).toBeInTheDocument();
  });

  const showSettings = async (settings) => {
    mockGet.mockResolvedValue({
      data: { result: { ...MOCK_AUTO_RELOAD_OFF.data.result, ...settings } },
    });
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);
    await screen.findByText("Automatic Credit Reload");
  };

  it("says that a removed card turned auto-reload off", async () => {
    await showSettings({ last_failure_reason: "payment_method_removed" });

    expect(
      screen.getByText(/because the card it charged was removed/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/declined/i)).not.toBeInTheDocument();
  });

  it("asks for a card when the removed one was the last", async () => {
    await showSettings({
      last_failure_reason: "payment_method_removed",
      has_payment_method: false,
      default_payment_method_id: null,
    });

    expect(screen.getByText(/Choose a default card or add one/)).toBeInTheDocument();
    expect(screen.queryByText(/your default card/)).not.toBeInTheDocument();
  });

  it.each([
    [15, 1],
    [3, 0],
  ])("level %i gets %i advice it can follow", async (level, advice) => {
    org.level = level;
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      reload_payment_method: { id: "pm_earlier", last4: "5555" },
      idle_reason: "consent_actor_not_admin",
    });

    expect(
      screen.getByText(/because the person who agreed to it is no longer/),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(/below and save/)).toHaveLength(advice);
    expect(
      screen.queryAllByText(/card ending in 5555, which is not your default/),
    ).toHaveLength(advice);
  });

  it("names the card a running reload charges and its daily limits", async () => {
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      daily_count_cap: 3,
      daily_amount_cap_usd: 75,
      reload_payment_method: {
        id: "pm_card_4242",
        brand: "visa",
        last4: "4242",
      },
    });

    expect(
      screen.getByText(
        "Charges your card ending in 4242. At most 3 reloads and $75.00 a day.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/not your default card/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByLabelText("Authorize automatic credit reload"),
    ).toBeChecked();
  });

  it("says that the limit for today is used and keeps the agreement", async () => {
    const card = { id: "pm_card_4242", last4: "4242" };
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      daily_count_cap: 3,
      daily_amount_cap_usd: 75,
      reload_payment_method: card,
      next_payment_method: card,
      next_daily_count_cap: 3,
      idle_reason: "daily_limit_reached",
    });
    expect(
      screen.getByText(/because the limit for today is used/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Charges your card ending in 4242\. At most 3 reloads/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/After you save/)).not.toBeInTheDocument();
    expect(
      screen.getByLabelText("Authorize automatic credit reload"),
    ).toBeChecked();

    // A larger amount raises the limit for the amount, so it may charge today.
    fireEvent.change(screen.getByLabelText(/Auto-reload amount/), {
      target: { value: "60" },
    });
    expect(
      screen.getByText(
        /^Once the limit for a day allows it, a reload charges your card ending in 4242/,
      ),
    ).toBeInTheDocument();
  });

  it("takes no earlier reload for an agreement to these terms", async () => {
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      daily_count_cap: 3,
      daily_amount_cap_usd: 75,
      reload_payment_method: null, // it was agreed to elsewhere
      next_payment_method: { id: "pm_card_4242", last4: "4242" },
      next_daily_count_cap: 3,
    });
    expect(screen.getByText("Enabled")).toBeInTheDocument();
    expect(
      screen.getByLabelText("Authorize automatic credit reload"),
    ).not.toBeChecked();
    expect(screen.getByText(/At most 3 reloads/)).toHaveTextContent(
      /^After you save, a reload charges your card ending in 4242\. At most/,
    );
  });

  it("names the card and the limits before the first agreement", async () => {
    await showSettings({
      next_payment_method: { id: "pm_card_4242", last4: "4242" },
      next_daily_count_cap: 3,
      next_daily_amount_cap_usd: null,
    });
    expect(screen.queryByText(/After you save/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Enable automatic credit reload"));
    expect(
      screen.getByText(
        "After you save, a reload charges your card ending in 4242. At most 3 reloads and $75.00 a day.",
      ),
    ).toBeInTheDocument();
  });

  it("says that the daily limit follows an amount that is typed", async () => {
    const card = { id: "pm_card_4242", last4: "4242" };
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      daily_count_cap: 3,
      daily_amount_cap_usd: 75,
      reload_payment_method: card,
      next_payment_method: card,
      next_daily_count_cap: 3,
      next_daily_amount_cap_usd: null,
    });
    expect(screen.queryByText(/After you save/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Auto-reload amount/), {
      target: { value: "60" },
    });
    expect(
      screen.getByText(/After you save.* At most 3 reloads and \$180\.00 a day/),
    ).toBeInTheDocument();
  });

  it.each([
    ["marketplace_billed", "Once reloads can run again"],
    ["receivable_open", "Once reloads can run again"],
    ["reload_unsettled", "Once reloads can run again"],
    ["consent_actor_not_admin", "After you save"],
  ])("promises no more than a save can do: %s", async (reason, from) => {
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      reload_payment_method: { id: "pm_card_4242", last4: "4242" },
      next_payment_method: { id: "pm_card_4242", last4: "4242" },
      next_daily_count_cap: 3,
      idle_reason: reason,
    });
    expect(
      screen.getByText(/a reload charges your card ending in 4242/),
    ).toHaveTextContent(new RegExp(`^${from}, a reload charges`));
  });

  it("does not ask for a card when nobody could say which are saved", async () => {
    mockPut.mockResolvedValue(MOCK_AUTO_RELOAD_OFF);
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      has_payment_method: true,
      payment_method_unread: true,
      default_payment_method_id: null,
      reload_payment_method: { id: "pm_card_4242" },
    });
    expect(
      screen.getByText(/Your saved card could not be read/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Add a default payment method/),
    ).not.toBeInTheDocument();
    const save = screen.getByRole("button", {
      name: /Save auto-reload settings/i,
    });
    expect(save).toBeDisabled();

    // Turning it off needs no card.
    fireEvent.click(screen.getByLabelText("Enable automatic credit reload"));
    fireEvent.click(save);
    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith(
        "/usage/v2/auto-reload/",
        expect.objectContaining({ enabled: false }),
      ),
    );
  });

  it("asks for a new agreement before the new default card is charged", async () => {
    mockPut.mockResolvedValue(MOCK_AUTO_RELOAD_OFF);
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      default_payment_method_id: "pm_card_5555",
      reload_payment_method: { id: "pm_card_4242", last4: "4242" },
    });

    expect(
      screen.getByText(/next change you save moves automatic reload to your/i),
    ).toBeInTheDocument();
    const save = screen.getByRole("button", {
      name: /Save auto-reload settings/i,
    });
    fireEvent.click(save);
    expect(
      await screen.findByText(/Accept the automatic reload authorization/i),
    ).toBeInTheDocument();
    expect(mockPut).not.toHaveBeenCalled();

    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(save);
    await waitFor(() =>
      expect(mockPut).toHaveBeenCalledWith(
        "/usage/v2/auto-reload/",
        expect.objectContaining({ payment_method_id: "pm_card_5555" }),
      ),
    );
  });

  // "Set default" on the same page reads the settings again.
  const showThenChangeDefaultCard = async (settings, edit) => {
    const answer = (more) => ({
      data: {
        result: { ...MOCK_AUTO_RELOAD_OFF.data.result, ...settings, ...more },
      },
    });
    mockGet.mockResolvedValue(answer({}));
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <AutoReloadSettingsCard />
      </QueryClientProvider>,
    );
    const toggle = await screen.findByLabelText(
      "Enable automatic credit reload",
    );
    edit(toggle);
    mockGet.mockResolvedValue(
      answer({ default_payment_method_id: "pm_card_5555" }),
    );
    await act(() => qc.invalidateQueries({ queryKey: ["v2-auto-reload"] }));
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    return toggle;
  };
  const RELOAD_ON = {
    enabled: true,
    threshold_usd: 5,
    amount_usd: 25,
    reload_payment_method: { id: "pm_card_4242", last4: "4242" },
  };
  const amount = () => screen.getByLabelText("Auto-reload amount (USD)");
  const authorization = () =>
    screen.getByLabelText("Authorize automatic credit reload");

  it.each([
    ["a first set-up", {}],
    ["a reload that is on", RELOAD_ON],
  ])(
    "keeps what was typed for %s when the default card changes, and asks to agree again",
    async (_name, settings) => {
      const toggle = await showThenChangeDefaultCard(settings, (control) => {
        if (!settings.enabled) fireEvent.click(control);
        fireEvent.change(amount(), { target: { value: "70" } });
        if (!settings.enabled) fireEvent.click(authorization());
        expect(authorization()).toBeChecked();
      });

      await waitFor(() => expect(authorization()).not.toBeChecked());
      expect(toggle).toBeChecked();
      expect(amount()).toHaveValue(70);
    },
  );

  it("does not switch back on what somebody is about to turn off", async () => {
    const toggle = await showThenChangeDefaultCard(RELOAD_ON, (control) =>
      fireEvent.click(control),
    );

    expect(toggle).not.toBeChecked();
  });

  it("says when a reload that is on charges nothing, and asks to agree again", async () => {
    await showSettings({
      enabled: true,
      threshold_usd: 5,
      amount_usd: 25,
      idle_reason: "consent_actor_not_admin",
      reload_payment_method: { id: "pm_card_4242", last4: "4242" },
    });

    expect(
      screen.getByText(/on but adds nothing because the person who agreed/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Charges your card/i)).not.toBeInTheDocument();
    expect(
      screen.getByLabelText("Authorize automatic credit reload"),
    ).not.toBeChecked();
  });

  it("shows no failure notice when auto-reload has not failed", async () => {
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );
    expect(
      screen.queryByText(/Automatic reload was turned off/i),
    ).not.toBeInTheDocument();
  });

  it("disables save and warns when no saved payment method exists", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          has_payment_method: false,
          default_payment_method_id: null,
        },
      },
    });

    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByLabelText("Enable automatic credit reload"));
    expect(
      screen.getByText(/Add a default payment method below/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    ).toBeDisabled();
  });

  it("names one credit wallet, and no sign-up credit that an organization from before does not get", async () => {
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );

    expect(
      screen.getByText(/single credit wallet applies across all platform usage/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/sign-up|\$10/i)).not.toBeInTheDocument();
  });

  it("shows the server's reason when a save is refused", async () => {
    mockPut.mockRejectedValue({
      statusCode: 400,
      result: "Auto-reload needs a saved card.",
    });
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);
    fireEvent.click(
      await screen.findByLabelText("Enable automatic credit reload"),
    );
    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    );

    expect(
      await screen.findByText("Auto-reload needs a saved card."),
    ).toBeInTheDocument();
  });

  it("disables and labels the auto-reload switch when managed models are disabled", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          gateway_warning: "managed_models_disabled",
        },
      },
    });

    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );

    const toggle = screen.getByLabelText(
      "Enable automatic credit reload (unavailable)",
    );
    expect(toggle).toBeDisabled();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
    expect(
      screen.getByText(/no Future AGI models are served/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Save auto-reload settings/i }),
    ).toBeDisabled();
  });

  it("scrolls to payment methods when clicking the default payment method warning link", async () => {
    mockGet.mockResolvedValue({
      data: {
        result: {
          auto_reload_enabled: false,
          auto_reload_threshold_usd: 10,
          auto_reload_amount_usd: 50,
          has_payment_method: false,
          min_threshold_usd: 5,
          min_amount_usd: 10,
          max_amount_usd: 1000,
        },
      },
    });

    const scrollIntoView = vi.fn();
    const anchor = document.createElement("div");
    anchor.id = "billing-payment-methods";
    anchor.scrollIntoView = scrollIntoView;
    document.body.appendChild(anchor);

    try {
      const { default: AutoReloadSettingsCard } = await import(
        "../AutoReloadSettingsCard"
      );
      renderWithQuery(<AutoReloadSettingsCard />);

      await waitFor(() =>
        expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
      );

      fireEvent.click(screen.getByLabelText("Enable automatic credit reload"));
      fireEvent.click(
        screen.getByRole("button", {
          name: /Add a default payment method below/i,
        }),
      );
      expect(scrollIntoView).toHaveBeenCalledWith({
        behavior: "smooth",
        block: "start",
      });
    } finally {
      anchor.remove();
    }
  });
});

describe("AutoReloadSettingsCard limits", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    org.level = 15;
    mockGet.mockResolvedValue({
      data: {
        result: {
          ...MOCK_AUTO_RELOAD_OFF.data.result,
          max_threshold_usd: 1000,
          max_amount_usd: 2000,
          next_payment_method: { id: "pm_card_4242", last4: "4242" },
          next_daily_count_cap: 3,
        },
      },
    });
  });

  it("names both limits, and no charge for an amount that cannot be saved", async () => {
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);
    fireEvent.click(
      await screen.findByLabelText("Enable automatic credit reload"),
    );
    const amount = screen.getByLabelText("Auto-reload amount (USD)");
    const charge = /a reload charges your card ending in 4242/;

    expect(
      screen.getByText("At least $5.00, at most $1,000.00."),
    ).toBeInTheDocument();
    expect(amount).toHaveAccessibleDescription(
      "At least $25.00, at most $2,000.00.",
    );
    expect(screen.getByText(charge)).toBeInTheDocument();

    fireEvent.change(amount, { target: { value: "2001" } });
    expect(screen.queryByText(charge)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(
      screen.getByRole("button", { name: "Save auto-reload settings" }),
    );
    expect(
      screen.getByText("Reload amount must be at most $2,000.00."),
    ).toBeInTheDocument();
    expect(mockPut).not.toHaveBeenCalled();
  });

  // Unlike the credits form, the settings endpoint takes two decimals only.
  it("refuses a threshold in parts of a cent", async () => {
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);
    fireEvent.click(
      await screen.findByLabelText("Enable automatic credit reload"),
    );
    fireEvent.change(
      screen.getByLabelText("Reload when balance is at or below (USD)"),
      { target: { value: "5.005" } },
    );
    fireEvent.click(screen.getByLabelText("Authorize automatic credit reload"));
    fireEvent.click(
      screen.getByRole("button", { name: "Save auto-reload settings" }),
    );

    expect(
      screen.getByText("Threshold must be in whole cents, such as 25.50."),
    ).toBeInTheDocument();
    expect(mockPut).not.toHaveBeenCalled();
  });
});
