import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  isCloud: true,
  summary: null,
  reload: null,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: state.isCloud, isLoading: false }),
}));

vi.mock("../api", () => ({
  useGatewayCreditSummary: () => ({
    data: state.summary,
    isError: false,
  }),
  useGatewayCreditLedger: () => ({
    data: { items: [] },
    isLoading: false,
    isError: false,
  }),
  useGatewayCreditStatement: () => ({
    data: { items: [] },
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../../reloadSettings", async (importOriginal) => ({
  ...(await importOriginal()),
  useReloadSettings: ({ enabled }) => ({
    data: enabled ? state.reload : undefined,
  }),
}));

vi.mock("../useCheckoutReturn", () => ({
  useCheckoutReturn: () => ({ confirming: false }),
}));

vi.mock("../AutoReloadForm", () => ({
  default: () => <div data-testid="auto-reload-form" />,
}));

vi.mock("../CreditLedger", () => ({
  default: () => <div data-testid="credit-ledger" />,
}));

vi.mock("../CreditStatement", () => ({
  default: () => <div data-testid="credit-statement" />,
}));

vi.mock("../TopUpDialog", () => ({
  default: () => null,
}));

import GatewayCreditsSection from "../GatewayCreditsSection";

function renderSection(props = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const theme = createTheme();
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={theme}>
        <GatewayCreditsSection {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

const ZERO_BALANCE_NO_MANAGED_MODELS = {
  enabled: true,
  wallet_enabled: true,
  billing_available: true,
  available_usd: "0.00",
  granted_usd: "0.00",
  settled_spend_usd: "0.00",
  pending_settlement_usd: "0.00",
  min_topup_usd: "10.00",
  gateway_warning: "managed_models_disabled",
  auto_reload: { enabled: false },
};

const CLOUD_ZERO_BALANCE_NO_MANAGED_MODELS = {
  enabled: false,
  wallet_enabled: true,
  billing_available: true,
  available_usd: "0.00",
  granted_usd: "0.00",
  settled_spend_usd: "0.00",
  pending_settlement_usd: "0.00",
  min_topup_usd: "10.00",
  gateway_warning: "managed_models_disabled",
  auto_reload: { enabled: false },
};

beforeEach(() => {
  state.reload = null;
});

describe("GatewayCreditsSection auto-reload line", () => {
  const ON = { enabled: true, amount_usd: "30.00", threshold_usd: "5.00" };
  const REMOVED =
    "Automatic reload was turned off because the card it charged was removed.";
  const shown = (autoReload, reload) => {
    state.summary = {
      ...ZERO_BALANCE_NO_MANAGED_MODELS,
      auto_reload: autoReload,
    };
    state.reload = reload;
    renderSection({ variant: "summary" });
    return screen.getByTestId("auto-reload-status").textContent;
  };
  const gone = { enabled: false, last_failure_reason: "payment_method_removed" };

  it("says that reload is on only while it has a card to charge", () => {
    expect(shown(ON, { enabled: true })).toMatch(/^Auto-reload on/);
  });

  it("says that the card was removed, which the summary does not know", () => {
    const line = shown(ON, gone);
    expect(line).toContain(REMOVED);
    expect(line).not.toMatch(/Auto-reload on/);
  });

  it("says off for a reload that is off, whatever became of its card", () => {
    expect(shown({ enabled: false }, gone)).toMatch(/^Auto-reload off/);
  });

  const EARLIER = { enabled: true, reload_payment_method: null };

  it("does not say off while a reload that was set up earlier is on", () => {
    const line = shown({ enabled: false }, EARLIER);
    expect(line).toMatch(/^Auto-reload on, set up earlier/);
    expect(line).not.toMatch(/Auto-reload off/);
  });

  it("says why a reload that was set up earlier adds nothing", () => {
    expect(
      shown({ enabled: false }, { ...EARLIER, idle_reason: "card_declined" }),
    ).toMatch(/^Automatic reload is on but adds nothing because your card/);
  });

  it("reads nothing where no automatic reload runs", () => {
    const off = { enabled: false, disabled_reason: "auto_reload_unavailable" };
    expect(shown(off, EARLIER)).toMatch(/^Automatic reloads are not available/);
  });
});

describe("GatewayCreditsSection zero-balance banners", () => {
  beforeEach(() => {
    state.isCloud = true;
    state.summary = null;
  });

  it("suppresses the out-of-credit refusal warning when no Future AGI models are served on Cloud", () => {
    state.isCloud = true;
    state.summary = { ...ZERO_BALANCE_NO_MANAGED_MODELS };

    renderSection({ variant: "full" });

    expect(
      screen.getByText(/no credit is spent on them/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/gateway refuses requests/i),
    ).toBeNull();
  });

  it("suppresses the out-of-credit refusal warning in summary variant when no Future AGI models are served", () => {
    state.isCloud = true;
    state.summary = { ...ZERO_BALANCE_NO_MANAGED_MODELS };

    renderSection({ variant: "summary" });

    expect(
      screen.getByText(/no credit is spent on them/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/gateway refuses requests/i),
    ).toBeNull();
  });

  it("suppresses the out-of-credit refusal warning on self-hosted when wallet_enabled is true and no models are served", () => {
    state.isCloud = false;
    state.summary = {
      ...ZERO_BALANCE_NO_MANAGED_MODELS,
      enabled: false,
      wallet_enabled: true,
      billing_available: false,
    };

    renderSection({ variant: "full" });

    expect(
      screen.getByText(/no credit is spent on them/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/gateway refuses requests/i),
    ).toBeNull();
  });

  it("still shows the out-of-credit refusal warning at $0 when Future AGI models are served", () => {
    state.isCloud = true;
    state.summary = {
      ...ZERO_BALANCE_NO_MANAGED_MODELS,
      gateway_warning: null,
    };

    renderSection({ variant: "full" });

    expect(
      screen.getByText(/gateway refuses requests to Future AGI models until credit is added/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/no credit is spent on them/i)).toBeNull();
  });

  it("renders cleanly at $0 on Cloud without contradicting credit banners when managed models are not enabled", () => {
    state.isCloud = true;
    state.summary = { ...CLOUD_ZERO_BALANCE_NO_MANAGED_MODELS };

    renderSection({ variant: "full" });

    expect(screen.getByText(/^credit balance$/i)).toBeInTheDocument();
    expect(screen.getAllByText("$0.00").length).toBeGreaterThanOrEqual(1);
    expect(
      screen.getByText(
        /the gateway serves no future agi models right now, so no credit is spent on them/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.queryByText(/credit balance is empty/i)).toBeNull();
    expect(screen.queryByText(/gateway refuses requests/i)).toBeNull();
    expect(screen.queryByText(/credit purchase is paused/i)).toBeNull();
    expect(screen.queryByText(/credit purchase is unavailable/i)).toBeNull();
    expect(screen.getByRole("button", { name: /add credits/i })).toBeEnabled();
  });

  it("renders summary variant cleanly at $0 on Cloud without contradicting credit banners when managed models are not enabled", () => {
    state.isCloud = true;
    state.summary = { ...CLOUD_ZERO_BALANCE_NO_MANAGED_MODELS };

    renderSection({ variant: "summary" });

    expect(screen.getByTestId("credits-summary")).toBeInTheDocument();
    expect(screen.getByText("$0.00")).toBeInTheDocument();
    expect(
      screen.getByText(
        /the gateway serves no future agi models right now, so no credit is spent on them/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.queryByText(/credit balance is empty/i)).toBeNull();
    expect(screen.queryByText(/gateway refuses requests/i)).toBeNull();
    expect(screen.queryByText(/credit purchase is paused/i)).toBeNull();
    expect(screen.queryByText(/credit purchase is unavailable/i)).toBeNull();
    expect(screen.getByRole("button", { name: /add credits/i })).toBeEnabled();
  });
});

describe("the one line about auto-reload", () => {
  const ON = {
    enabled: true,
    threshold_usd: "5.00",
    amount_usd: "30.00",
    disabled_reason: "",
  };

  it("does not promise a reload that would add nothing", () => {
    state.isCloud = true;
    state.summary = {
      ...ZERO_BALANCE_NO_MANAGED_MODELS,
      auto_reload: { ...ON, disabled_reason: "consent_actor_not_admin" },
    };
    renderSection({ variant: "summary" });

    expect(
      screen.getByText(/Automatic reload is on but adds nothing/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/adds \$30/)).not.toBeInTheDocument();
  });

  it("says what a reload that works will do", () => {
    state.isCloud = true;
    state.summary = { ...ZERO_BALANCE_NO_MANAGED_MODELS, auto_reload: ON };
    renderSection({ variant: "summary" });

    expect(screen.getByText(/Auto-reload on · adds \$30/)).toBeInTheDocument();
  });
});

describe("GatewayCreditsSection negative balance display", () => {
  const NEGATIVE_GATEWAY = {
    enabled: true,
    wallet_enabled: true,
    billing_available: true,
    available_usd: "0.00",
    granted_usd: "0.00",
    settled_spend_usd: "0.035",
    pending_settlement_usd: "0.00",
    min_topup_usd: "10.00",
    gateway_warning: null,
    gateway: {
      available_usd: "-0.035",
      held_usd: "0.00",
      spent_usd: "0.035",
    },
    auto_reload: { enabled: false },
  };

  beforeEach(() => {
    state.isCloud = true;
    state.summary = null;
  });

  it.each(["summary", "full"])(
    "shows $0.00 available with an explicit overdrawn deficit instead of negative available now (%s variant)",
    (variant) => {
      state.summary = { ...NEGATIVE_GATEWAY };

      renderSection({ variant });

      expect(screen.getAllByText("$0.00").length).toBeGreaterThanOrEqual(1);
      expect(
        screen.getByText(
          "$0.00 available now ($0.035 overdrawn), after $0.00 held by requests in flight",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/-\$0\.035 available now/i)).toBeNull();
    },
  );

  it.each(["summary", "full"])(
    "displays $0.00 headline and explicit overdrawn deficit when both ledger and gateway balances are negative (%s variant)",
    (variant) => {
      state.summary = {
        ...NEGATIVE_GATEWAY,
        available_usd: "-0.035",
      };

      renderSection({ variant });

      expect(screen.queryByText("-$0.035")).toBeNull();
      expect(
        screen.getByText(
          "$0.00 available now ($0.035 overdrawn), after $0.00 held by requests in flight",
        ),
      ).toBeInTheDocument();
    },
  );

  it("shows $0.00 headline and overdrawn caption when ledger is negative and gateway is unreachable", () => {
    state.summary = {
      ...NEGATIVE_GATEWAY,
      available_usd: "-0.035",
      gateway: null,
      gateway_warning: "unreachable",
    };

    renderSection({ variant: "summary" });

    expect(screen.queryByText("-$0.035")).toBeNull();
    expect(screen.getByText("$0.00")).toBeInTheDocument();
    expect(screen.getByText("$0.035 overdrawn")).toBeInTheDocument();
  });

  it("keeps settling spend and positive ledger balance intact when unsettled spend pushes gateway negative", () => {
    state.summary = {
      ...NEGATIVE_GATEWAY,
      available_usd: "0.01",
      pending_settlement_usd: "0.035",
      gateway: {
        available_usd: "-0.025",
        held_usd: "0.00",
        spent_usd: "0.035",
      },
    };

    renderSection({ variant: "summary" });

    expect(screen.getByText("$0.01")).toBeInTheDocument();
    expect(
      screen.getByText(
        "$0.00 available now ($0.025 overdrawn), after $0.00 held by requests in flight",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/and \$0\.035 settling/)).toBeInTheDocument();
  });

  it("preserves positive balance display without overdrawn suffix", () => {
    state.summary = {
      ...NEGATIVE_GATEWAY,
      available_usd: "10.00",
      pending_settlement_usd: "0.25",
      gateway: {
        available_usd: "9.50",
        held_usd: "0.25",
        spent_usd: "0.50",
      },
    };

    renderSection({ variant: "summary" });

    expect(screen.getByText("$10.00")).toBeInTheDocument();
    expect(
      screen.getByText(
        "$9.50 available now, after $0.25 held by requests in flight",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/overdrawn/i)).toBeNull();
  });
});
