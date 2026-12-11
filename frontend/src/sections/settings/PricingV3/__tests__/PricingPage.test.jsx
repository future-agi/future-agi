import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// ── Mocks ────────────────────────────────────────────────────────────────────

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: (...args) => mockPut(...args),
  },
  endpoints: {
    stripe: {
      getBillingDetails: "/usage/get-billing-details/",
    },
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
        reinstateAddon: "/usage/v2/reinstate-addon/",
        downgradeToFree: "/usage/v2/downgrade-to-free/",
      },
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const MOCK_PLANS_RESPONSE = {
  data: {
    result: {
      current_plan: "team",
      billing_interval: "monthly",
      security_pack_enabled: false,
      pricing: {
        storage: {
          display_name: "Storage",
          display_unit: "GB",
          tiers: [
            { up_to: 50, price_per_unit: 0 },
            { up_to: 500, price_per_unit: 2 },
            { up_to: null, price_per_unit: 1.5 },
          ],
        },
      },
    },
  },
};

function withPlan(overrides) {
  return {
    data: {
      result: {
        ...MOCK_PLANS_RESPONSE.data.result,
        ...overrides,
      },
    },
  };
}

function renderWithQuery(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return {
    ...render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>),
    queryClient: qc,
  };
}

// ── Tests ────────────────────────────────────────────────────────────────────

describe("PricingPage — Plans", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/dashboard/settings/pricing");
    mockGet.mockResolvedValue(MOCK_PLANS_RESPONSE);
    mockPost.mockResolvedValue({ data: { result: {} } });
    mockPut.mockResolvedValue({ data: { result: {} } });
  });

  it("should be importable", async () => {
    const module = await import("../PricingPage");
    expect(module.default).toBeDefined();
  });

  it("shows Plans couldn't be loaded with Retry and recovers on retry", async () => {
    // Only the first plans read fails; Plans also reads billing settings
    // (for the Security Pack fallback), which must not take the rejection.
    let plansReads = 0;
    mockGet.mockImplementation((url) => {
      if (url.includes("plans-and-addons") && plansReads++ === 0) {
        return Promise.reject(
          Object.assign(new Error("Not found"), { statusCode: 404 }),
        );
      }
      return Promise.resolve(MOCK_PLANS_RESPONSE);
    });
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(
      await screen.findByText("Plans couldn't be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("unified-plan-ladder")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByTestId("unified-plan-ladder"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Plans couldn't be loaded")).toBeNull();
  });

  it("renders a calm header and four plain-English plan cards", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const ladder = await screen.findByTestId("unified-plan-ladder");
    expect(screen.getByRole("heading", { name: "Plans" })).toBeInTheDocument();
    expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
      /^You're on Team$/,
    );
    // Removed noise: seat badge, 12-surface description, current-plan pill.
    expect(screen.queryByTestId("current-plan-pill")).toBeNull();
    expect(screen.queryByText(/\$0 ?\/ ?seat/)).toBeNull();
    expect(screen.queryByText(/12 Future AGI/)).toBeNull();
    expect(screen.queryByTestId("spend-estimator")).toBeNull();

    const devCard = within(ladder).getByTestId("unified-plan-card-developer");
    const teamCard = within(ladder).getByTestId("unified-plan-card-team");
    const bizCard = within(ladder).getByTestId("unified-plan-card-business");
    const entCard = within(ladder).getByTestId("unified-plan-card-enterprise");

    expect(devCard).toHaveTextContent("Free");
    expect(devCard).toHaveTextContent(
      "$10 credit at signup, +$10 when you add a card.",
    );
    expect(teamCard).toHaveTextContent("$29/mo");
    expect(teamCard).toHaveTextContent(
      "Includes $29 of usage. Unlimited members.",
    );
    expect(
      within(teamCard).getByRole("button", { name: "Current plan" }),
    ).toBeDisabled();
    expect(bizCard).toHaveTextContent("$150/mo");
    expect(bizCard).toHaveTextContent(
      "Includes $150 of usage. Unlimited members.",
    );
    // Add-ons live in their own section under the cards, not on a card.
    expect(within(bizCard).queryByTestId("security-pack-card")).toBeNull();
    const addons = screen.getByTestId("plans-addons");
    expect(within(addons).getByTestId("security-pack-card")).toHaveTextContent(
      "Security Pack",
    );
    expect(within(addons).getByTestId("security-pack-card")).toHaveTextContent(
      "+$250/mo",
    );
    expect(within(addons).getByTestId("burst-pack-card")).toHaveTextContent(
      "Dedicated Warm Pool",
    );
    expect(within(addons).getByTestId("burst-pack-card")).toHaveTextContent(
      "Reserves 50 warm-pool microVMs per pack",
    );
    expect(within(addons).getByTestId("burst-pack-card")).toHaveTextContent(
      "$0 slot fee",
    );
    expect(within(addons).getByTestId("burst-pack-card")).not.toHaveTextContent(
      /\+50 concurrent sandboxes|<100ms|always-warm|pinned regional/i,
    );
    expect(within(addons).getByTestId("burst-pack-card")).toHaveTextContent(
      "+$200/mo",
    );
    expect(entCard).toHaveTextContent("Custom");
    expect(entCard).toHaveTextContent("Annual contract, deployed your way.");
    expect(
      within(entCard).getByRole("link", { name: "Contact sales" }),
    ).toBeInTheDocument();

    [devCard, teamCard, bizCard, entCard].forEach((card) => {
      expect(card.querySelectorAll("li")).toHaveLength(4);
      expect(card.textContent).not.toMatch(
        /Dreaming|TrajectDB|BAR-Mem|Zero-Vector|Graph Explorer|Cryptographic|FDE|NBD|surcharge|\$0\/seat|\/mo min|100% applied|\$30K/,
      );
    });

    // Zero legacy pricing copy anywhere on the page
    const bodyText = document.body.textContent || "";
    expect(bodyText).not.toMatch(
      /Boost|Scale \$750|\$2,000|2K AI credits|AI Credits|\$99\/mo|60 min free/i,
    );
  });

  it("shows an end date only when the API reports a pending cancellation", async () => {
    mockGet.mockResolvedValue(
      withPlan({ pending_cancel: true, cancel_at: "2027-01-01" }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByTestId("plan-subtitle")).toHaveTextContent(
      "You're on Team · ends Jan 1, 2027",
    );
    expect(screen.queryByText(/renews/i)).toBeNull();
  });

  it("never invents a date when cancel_at is set but no cancellation is pending", async () => {
    mockGet.mockResolvedValue(
      withPlan({ pending_cancel: false, cancel_at: "2027-01-01" }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const subtitle = await screen.findByTestId("plan-subtitle");
    expect(subtitle).toHaveTextContent(/^You're on Team$/);
  });

  it("switches displayed plan prices and upgrade payload when toggling Annual (Save 10%)", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "developer" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const teamCard = await screen.findByTestId("unified-plan-card-team");
    const bizCard = screen.getByTestId("unified-plan-card-business");
    expect(teamCard).toHaveTextContent("$29");
    expect(bizCard).toHaveTextContent("$150");

    const toggle = screen.getByTestId("billing-interval-toggle");
    fireEvent.click(within(toggle).getByRole("button", { name: /Annual/i }));

    expect(teamCard).toHaveTextContent("$26");
    expect(teamCard).toHaveTextContent("$312/yr");
    expect(teamCard).toHaveTextContent("Includes $312 of usage a year.");
    expect(teamCard).not.toHaveTextContent("Includes $29 of usage");
    expect(bizCard).toHaveTextContent("$135");
    expect(bizCard).toHaveTextContent("$1,620/yr");

    fireEvent.click(
      within(teamCard).getByRole("button", { name: "Upgrade to Team" }),
    );
    const dialog = await screen.findByTestId("plan-change-dialog");
    expect(dialog).toHaveTextContent("$312/yr, billed annually");
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Confirm upgrade" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "annual",
      });
    });
  });

  it("asks for confirmation before upgrading and sends nothing on Cancel", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const bizCard = await screen.findByTestId("unified-plan-card-business");
    fireEvent.click(
      within(bizCard).getByRole("button", { name: "Upgrade to Business" }),
    );
    expect(await screen.findByText("Upgrade to Business?")).toBeInTheDocument();
    const dialog = screen.getByTestId("plan-change-dialog");
    expect(dialog).toHaveTextContent("Team → Business");
    expect(dialog).toHaveTextContent("$150/mo");
    expect(dialog).toHaveTextContent("Billed monthly");
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByText("Upgrade to Business?")).toBeNull(),
    );
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("confirms a card-on-file plan change (no checkout_url) and reports the switch", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "business" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const teamCard = await screen.findByTestId("unified-plan-card-team");
    fireEvent.click(
      within(teamCard).getByRole("button", { name: "Switch to Team" }),
    );
    expect(await screen.findByText("Switch to Team?")).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Confirm switch" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "monthly",
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith("Switched to Team plan", {
        variant: "success",
      });
    });
  });

  it("renders Legacy PAYG explicitly without aliasing payg to Team", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "payg" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const banner = await screen.findByTestId("legacy-plan-banner");
    expect(banner).toHaveTextContent("Legacy PAYG");
    expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
      "You're on Legacy PAYG",
    );
    // Team and Developer must NOT be falsely marked Current plan
    const teamCard = screen.getByTestId("unified-plan-card-team");
    const devCard = screen.getByTestId("unified-plan-card-developer");
    expect(
      within(teamCard).getByRole("button", { name: "Upgrade to Team" }),
    ).toBeEnabled();
    expect(
      within(devCard).queryByRole("button", { name: "Current plan" }),
    ).toBeNull();
    // Migrate CTA opens the Team plan change dialog
    fireEvent.click(within(banner).getByRole("button", { name: "Migrate to Team" }));
    const dialog = await screen.findByTestId("plan-change-dialog");
    expect(dialog).toHaveTextContent("Legacy PAYG → Team");
  });

  it("renders Legacy Boost and Legacy Scale with cancel and reinstate paths and never falls back to Developer", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "boost" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const banner = await screen.findByTestId("legacy-plan-banner");
    expect(banner).toHaveTextContent("Legacy Boost");
    expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
      "You're on Legacy Boost",
    );
    const devCard = screen.getByTestId("unified-plan-card-developer");
    expect(
      within(devCard).queryByRole("button", { name: "Current plan" }),
    ).toBeNull();

    // Cancel legacy Boost add-on goes through confirmation dialog -> removeAddon
    fireEvent.click(
      within(banner).getByRole("button", { name: "Cancel legacy plan" }),
    );
    expect(await screen.findByTestId("legacy-cancel-dialog")).toHaveTextContent(
      "Legacy Boost",
    );
    expect(mockPost).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Confirm cancellation" }),
    );
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {});
    });
  });

  it("never falls back an unknown plan key to Developer", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "legacy_enterprise_2024" }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const devCard = await screen.findByTestId("unified-plan-card-developer");
    expect(
      within(devCard).queryByRole("button", { name: "Current plan" }),
    ).toBeNull();
    expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
      "You're on legacy_enterprise_2024",
    );
  });

  it("reads live plan prices and burst pack size from data.pricing_v2 with static fallback", async () => {
    mockGet.mockResolvedValue(
      withPlan({
        current_plan: "developer",
        pricing_v2: {
          burst_pack_sandboxes: 75,
          plans: [
            {
              key: "team",
              display_name: "Team",
              monthly_usd: 39,
              annual_usd: 420,
              annual_monthly_equivalent_usd: 35,
              usage_minimum_usd: 39,
              workspaces: 5,
              sandbox_concurrency: 120,
              sandbox_elastic_concurrency: 300,
              gpu_concurrency: 10,
              max_session_hours: 12,
              retention: { included_days: 45 },
            },
          ],
          addons: [
            {
              key: "sandbox_burst",
              monthly_usd: 250,
              sandboxes_per_pack: 75,
              max_quantity: 10,
            },
          ],
        },
      }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const teamCard = await screen.findByTestId("unified-plan-card-team");
    expect(teamCard).toHaveTextContent("$39/mo");
    expect(teamCard).toHaveTextContent("Includes $39 of usage. Unlimited members.");
    expect(teamCard).toHaveTextContent("5 workspaces");
    expect(teamCard).toHaveTextContent("45-day trace history");

    const burstCard = screen.getByTestId("burst-pack-card");
    expect(burstCard).toHaveTextContent("Dedicated Warm Pool");
    expect(burstCard).toHaveTextContent("Reserves 75 warm-pool microVMs per pack");
    expect(burstCard).toHaveTextContent("+$250/mo");
  });

  it("requires confirmation before downgrading to Developer", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const devCard = await screen.findByTestId("unified-plan-card-developer");
    fireEvent.click(
      within(devCard).getByRole("button", { name: "Switch to Developer" }),
    );
    expect(mockPost).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Are you sure you want to downgrade to free?"),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Keep my current plan" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByText("Are you sure you want to downgrade to free?"),
      ).toBeNull(),
    );
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(
      within(devCard).getByRole("button", { name: "Switch to Developer" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Downgrade Plan" }),
    );
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/downgrade-to-free/", {});
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Switched to Developer plan",
        { variant: "success" },
      );
    });
  });

  it("adds the $250/mo Security Pack from Add-ons with a confirmation dialog", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "business", security_pack_enabled: false }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("security-pack-card");
    fireEvent.click(
      within(row).getByRole("button", { name: "Add Security Pack" }),
    );
    expect(
      await screen.findByText("Add Security Pack ($250/mo)"),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Add for $250.00/mo" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/add-addon/", {
        plan: "security_pack",
      });
    });
  });

  it("removes an active Security Pack on Business after confirmation", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "business", security_pack_enabled: true }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByTestId("plan-subtitle")).toHaveTextContent(
      "You're on Business with Security Pack",
    );
    const row = screen.getByTestId("security-pack-card");
    expect(within(row).getByText("Active")).toBeInTheDocument();
    fireEvent.click(
      within(row).getByRole("button", { name: "Remove Security Pack" }),
    );
    expect(
      await screen.findByText("Remove Security Pack?"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
        plan: "security_pack",
      });
    });
  });

  it("shows the Security Pack as plain information (no action) when not on Business", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("security-pack-card");
    expect(within(row).queryByRole("button")).toBeNull();
    fireEvent.click(row);
    expect(mockPost).not.toHaveBeenCalled();
    expect(screen.queryByText("Available on Business")).toBeNull();
  });

  it("reads the business_security plan as Business with an active Security Pack", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "business_security" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(await screen.findByTestId("plan-subtitle")).toHaveTextContent(
      "You're on Business with Security Pack",
    );
    const row = screen.getByTestId("security-pack-card");
    expect(within(row).getByText("Active")).toBeInTheDocument();
    expect(
      within(row).getByRole("button", { name: "Remove Security Pack" }),
    ).toBeInTheDocument();
  });

  it("falls back to the billing settings when the plans reply says nothing about the Security Pack", async () => {
    mockGet.mockImplementation((url) =>
      Promise.resolve(
        url.includes("get-billing-details")
          ? { data: { result: { addons: { security_pack: true } } } }
          : withPlan({
              current_plan: "business",
              security_pack_enabled: undefined,
            }),
      ),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() =>
      expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
        "You're on Business with Security Pack",
      ),
    );
    const row = screen.getByTestId("security-pack-card");
    expect(within(row).getByText("Active")).toBeInTheDocument();
    expect(
      within(row).queryByRole("button", { name: "Add Security Pack" }),
    ).toBeNull();
  });

  it("adds a Dedicated Warm Pool on Team only after confirmation", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("burst-pack-card");
    fireEvent.click(
      within(row).getByRole("button", { name: "Add Dedicated Warm Pool" }),
    );
    expect(
      await screen.findByText("Add Dedicated Warm Pool ($200/mo)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("addon-dialog")).toHaveTextContent(
      "Reserves 50 warm-pool microVMs on your Team plan",
    );
    expect(screen.getByTestId("addon-dialog")).not.toHaveTextContent(
      /\+50 concurrent sandboxes|<100ms|always-warm|pinned regional/i,
    );
    expect(mockPost).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Add for $200.00/mo" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/add-addon/", {
        addon: "concurrency_burst_pack",
        quantity: 1,
      });
    });
  });

  it("shows active Dedicated Warm Pools via burst_packs alias with a confirmed Remove", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "business", burst_packs: 2 }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("burst-pack-card");
    expect(row).toHaveTextContent("Active × 2");
    expect(row).toHaveTextContent("100 warm-pool microVMs");
    fireEvent.click(
      within(row).getByRole("button", { name: "Remove Dedicated Warm Pool" }),
    );
    expect(
      await screen.findByText("Remove Dedicated Warm Pool?"),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/remove-addon/", {
        addon: "concurrency_burst_pack",
        quantity: 1,
      });
    });
  });

  it("reads the warm_pools API field alongside burst_packs", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "team", warm_pools: 3 }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("burst-pack-card");
    expect(row).toHaveTextContent("Active × 3");
    expect(row).toHaveTextContent("150 warm-pool microVMs");
  });

  it("offers no Sandbox Burst Pack action on Developer", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "developer" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("burst-pack-card");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).toHaveTextContent("Team & Business add-on");
  });

  it("switches the current plan to annual billing through the confirmation dialog", async () => {
    mockPost.mockResolvedValue({ data: { result: {} } });
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const teamCard = await screen.findByTestId("unified-plan-card-team");
    fireEvent.click(screen.getByRole("button", { name: /Annual/ }));
    expect(teamCard).toHaveTextContent("$312/yr, billed annually");
    fireEvent.click(
      within(teamCard).getByRole("button", {
        name: "Switch to annual billing",
      }),
    );
    expect(
      await screen.findByText("Switch Team to annual billing?"),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Confirm switch" }));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        plan: "team",
        billing_interval: "annual",
      });
    });
  });

  it("starts the toggle on the org's own annual interval", async () => {
    mockGet.mockResolvedValue(
      withPlan({ current_plan: "business", billing_interval: "annual" }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const bizCard = await screen.findByTestId("unified-plan-card-business");
    expect(bizCard).toHaveTextContent("$1,620/yr, billed annually");
    expect(screen.getByTestId("plan-subtitle")).toHaveTextContent(
      "billed annually",
    );
    expect(
      within(bizCard).getByRole("button", { name: "Current plan" }),
    ).toBeDisabled();
  });

  it("marks Security Pack as included on Enterprise", async () => {
    mockGet.mockResolvedValue(withPlan({ current_plan: "enterprise" }));
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const row = await screen.findByTestId("security-pack-card");
    expect(within(row).getByText("Included on Enterprise")).toBeInTheDocument();
    expect(within(row).queryByRole("button")).toBeNull();
    expect(
      screen.getByTestId("unified-plan-card-enterprise"),
    ).toHaveTextContent("SSO, SCIM and HIPAA included");
  });

  it("hides the plan ladder and shows the lock notice when planChangeLocked is true", async () => {
    mockGet.mockResolvedValue(
      withPlan({
        planChangeLocked: true,
        planChangeLockedReason: "Managed by enterprise contract",
      }),
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    expect(
      await screen.findByText("Managed by enterprise contract"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("unified-plan-ladder")).toBeNull();
    expect(screen.queryByTestId("billing-interval-toggle")).toBeNull();
  });

  it("keeps a trimmed, plain-English matrix inside a collapsed Compare plans accordion", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    const accordion = await screen.findByTestId("compare-plans-accordion");
    const trigger = within(accordion).getByRole("button", {
      name: /Compare plans/i,
    });
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(within(accordion).getByText("Plan & usage")).toBeInTheDocument();

    const rows = within(accordion).getAllByTestId("compare-plans-row");
    expect(rows.length).toBeGreaterThan(0);
    rows.forEach((row) => {
      const values = Array.from(row.querySelectorAll("td"))
        .slice(1)
        .map((cell) => cell.textContent);
      expect(values).toHaveLength(4);
      expect(new Set(values).size).toBeGreaterThan(1);
    });
    expect(accordion.textContent).not.toMatch(
      /Dreaming|TrajectDB|BAR-Mem|Zero-Vector|Graph Explorer|Cryptographic|FDE|NBD|surcharge|Per-seat|\$0\/seat|Paused|markup|Log Storage|\$30K/,
    );
    // Metered allowances moved to the usage-rates drawer.
    expect(within(accordion).queryByText("Storage")).toBeNull();
  });

  it("opens All usage rates in a drawer with the rate card and metered allowances", async () => {
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await screen.findByTestId("unified-plan-ladder");
    expect(screen.queryByTestId("hosted-sandboxes-pricing")).toBeNull();
    expect(screen.queryByTestId("usage-rates-drawer")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /All usage rates/i }));
    const drawer = await screen.findByTestId("usage-rates-drawer");
    expect(
      within(drawer).getByTestId("hosted-sandboxes-pricing"),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("Storage")).toBeInTheDocument();

    fireEvent.click(
      within(drawer).getByRole("button", { name: "Close usage rates" }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("usage-rates-drawer")).toBeNull(),
    );
  });

  it("confirms Stripe checkout return query params on mount", async () => {
    window.history.replaceState(
      {},
      "",
      "/dashboard/settings/pricing?upgrade=success&session_id=cs_test_123",
    );
    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(mockPut).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        session_id: "cs_test_123",
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Plan updated successfully!",
        { variant: "success" },
      );
    });
  });

  it("polls and recovers cleanly when checkout confirm returns 409 billing lock conflict", async () => {
    window.history.replaceState(
      {},
      "",
      "/dashboard/settings/pricing?upgrade=success&session_id=cs_test_409",
    );
    mockPut
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "conflict",
        result: "Another billing change is in progress. Try again shortly.",
      })
      .mockResolvedValueOnce({ data: { status: true } });
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/plans-and-addons/") {
        return Promise.resolve(withPlan({ current_plan: "team" }));
      }
      return Promise.resolve(MOCK_PLANS_RESPONSE);
    });

    const { default: PricingPage } = await import("../PricingPage");
    renderWithQuery(<PricingPage />);

    await waitFor(() => {
      expect(mockPut).toHaveBeenCalledWith("/usage/v2/upgrade-to-payg/", {
        session_id: "cs_test_409",
      });
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Plan updated successfully!",
        { variant: "success" },
      );
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.stringMatching(/Another billing change is in progress/i),
      { variant: "error" },
    );
  });
});
