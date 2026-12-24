import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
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
    expect(toggle).toHaveAccessibleDescription(reason);
    expect(save).toHaveAccessibleDescription(reason);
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

  it("displays unified single credit wallet copy mentioning $10 sign-up + $10 card-verified credits (OME-1594)", async () => {
    const { default: AutoReloadSettingsCard } = await import(
      "../AutoReloadSettingsCard"
    );
    renderWithQuery(<AutoReloadSettingsCard />);

    await waitFor(() =>
      expect(screen.getByText("Automatic Credit Reload")).toBeInTheDocument(),
    );

    expect(
      screen.getByText(/\$10 sign-up \+ \$10 card-verified credits/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/single credit wallet/i),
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
