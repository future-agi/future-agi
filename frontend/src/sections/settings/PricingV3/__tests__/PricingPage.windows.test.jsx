import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PricingPage from "../PricingPage";

// What the windows of the Plans page say before a yes, and what the page shows
// right after it. All plans, prices and limits here are made up.

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    put: vi.fn(),
  },
  endpoints: {
    auth: { ssoProviders: "/saml2_auth/idp-uploads/" },
    settings: {
      v2: {
        plansAndAddons: "/usage/v2/plans-and-addons/",
        upgradeToPayg: "/usage/v2/upgrade-to-payg/",
        addAddon: "/usage/v2/add-addon/",
        removeAddon: "/usage/v2/remove-addon/",
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve({}),
}));

const PLANS_URL = "/usage/v2/plans-and-addons/";
const CAPABILITIES_URL = "/api/capabilities/";
const PLAN_CHANGE_URL = "/usage/v2/upgrade-to-payg/";
const ADDON_URL = "/usage/v2/add-addon/";

const plan = (key, rank, monthly, limit, sandboxes, burst) => ({
  key,
  display_name: key[0].toUpperCase() + key.slice(1),
  rank,
  self_serve: true,
  monthly_usd: monthly,
  default_hard_cap_usd: limit,
  sandbox_concurrency: sandboxes,
  sandbox_elastic_concurrency: burst,
  retention: { included_days: 1, windows: [1], contract: false },
});
const PLANS = [
  plan("developer", 0, 0, null, 4, 4),
  plan("team", 1, 11, 33, 10, 25),
  plan("business", 2, 22, 66, 2000, 5000),
];
const ADDONS = [
  {
    key: "security_pack",
    display_name: "Security Pack",
    monthly_usd: 40,
    eligible_plans: ["business"],
    features: ["saml_sso", "hipaa_baa", "audit_logs", "custom_roles"],
  },
  {
    key: "sandbox_burst",
    display_name: "Dedicated Warm Pool",
    monthly_usd: 70,
    eligible_plans: ["team", "business"],
    features: [],
  },
];

const plansReply = (current, changes = {}) => ({
  data: {
    result: {
      current_plan: current,
      plan_v2: current,
      billing_interval: "monthly",
      billing_period_end: "2027-01-01",
      allow_plan_change: true,
      allow_self_serve_addons: true,
      security_pack_enabled: false,
      burst_packs: 0,
      pricing_v2: {
        plans: PLANS,
        addons: ADDONS,
        spend_limits: { max_hard_cap_usd: 1000 },
      },
      tiers: PLANS.map((one) => ({
        key: one.key,
        display_name: one.display_name,
        platform_fee_monthly: one.monthly_usd,
        is_current: one.key === current,
        features: {},
      })),
      addons: ADDONS.map((one) => ({
        key: one.key,
        display_name: one.display_name,
        platform_fee_monthly: one.monthly_usd,
        is_current: false,
        features: {
          eligible_plans: one.eligible_plans,
          included_features: one.features,
          purchase_enabled: true,
        },
      })),
      pricing: {},
      ...changes,
    },
  },
});

const PREVIEW = {
  target_plan_display_name: "Business",
  estimated_charge_today_usd: 5,
  preview_source: "stripe",
  recurring_usd: 22,
  billing_interval: "monthly",
  next_renewal_date: "2027-01-01",
};

let plans;
let capabilities;

function openPage(reply) {
  plans = () => Promise.resolve(reply);
  mockGet.mockImplementation((url) => {
    if (url === PLANS_URL) return plans();
    if (url === CAPABILITIES_URL) return capabilities();
    return Promise.resolve({ data: { result: null } });
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PricingPage />
    </QueryClientProvider>,
  );
}

const press = async (name) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
};

let windowObserver;

/** Everything a window says from now on, also while it fades out. */
function listenToWindow() {
  const heard = [];
  windowObserver = new MutationObserver(() => {
    const dialog = screen.queryByRole("dialog", { hidden: true });
    if (dialog) heard.push(dialog.textContent);
  });
  windowObserver.observe(document.body, {
    childList: true,
    subtree: true,
    characterData: true,
  });
  return heard;
}

beforeEach(() => {
  vi.clearAllMocks();
  window.sessionStorage.clear();
  window.localStorage.clear();
  capabilities = () => Promise.resolve({ data: { features: {} } });
  mockPost.mockImplementation((url) =>
    Promise.resolve({
      data: {
        result: String(url).includes("preview")
          ? PREVIEW
          : { plan: "business", action: "updated" },
      },
    }),
  );
});

afterEach(() => {
  windowObserver?.disconnect();
  windowObserver = undefined;
});

describe("after a plan change with a saved card", () => {
  it("says that the new plan is loading, with the plan buttons off until it is there", async () => {
    openPage(plansReply("team"));
    await press("Upgrade to Business");
    let answer;
    plans = () =>
      new Promise((resolve) => {
        answer = resolve;
      });
    await press("Confirm upgrade");

    expect(await screen.findByTestId("plan-setup-notice")).toHaveTextContent(
      "Your new plan is active",
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      screen.getByRole("button", { name: "Upgrade to Business" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Switch to Developer" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).toBeDisabled();

    await act(async () => answer(plansReply("business")));
    await waitFor(() =>
      expect(screen.queryByTestId("plan-setup-notice")).toBeNull(),
    );
    expect(
      screen.queryByRole("button", { name: "Upgrade to Business" }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Switch to Team" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).toBeEnabled();
  });

  it("switches the buttons on again when the plans cannot be read", async () => {
    openPage(plansReply("team"));
    await press("Upgrade to Business");
    plans = () => Promise.reject({ statusCode: 500 });
    await press("Confirm upgrade");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(screen.queryByTestId("plan-setup-notice")).toBeNull(),
    );
    expect(
      screen.getByRole("button", { name: "Upgrade to Business" }),
    ).toBeEnabled();
  });

  it("does not name another plan while the window closes", async () => {
    openPage(plansReply("team"));
    await press("Upgrade to Business");
    await screen.findByTestId("upgrade-proration-preview");
    const heard = listenToWindow();
    await press("Confirm upgrade");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    expect(heard.length).toBeGreaterThan(0);
    heard.forEach((text) => {
      expect(text).toContain("Upgrade to Business");
      expect(text).not.toMatch(/exact amount cannot be shown/);
    });
  });

  it("buys nothing when the window is closed and its button pressed after that", async () => {
    openPage(plansReply("team"));
    await press("Upgrade to Business");
    await screen.findByTestId("upgrade-proration-preview");
    const confirm = screen.getByRole("button", { name: "Confirm upgrade" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(confirm);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockPost).not.toHaveBeenCalledWith(
      PLAN_CHANGE_URL,
      expect.anything(),
    );
  });
});

describe("the limits in the windows for a lower plan", () => {
  const lower = (name, line) => {
    mockPost.mockResolvedValue({
      data: {
        result: {
          ...PREVIEW,
          target_plan_display_name: name,
          effective_date: "2027-01-01",
          lost_features: [line],
        },
      },
    });
  };

  it("names the sandbox limits as sold, with the burst beside them", async () => {
    lower("Team", "Concurrent sandboxes: 5000 -> 25");
    openPage(plansReply("business"));
    await press("Switch to Team");
    expect(
      await screen.findByTestId("upgrade-lost-features"),
    ).toHaveTextContent(
      "Features changing effective Jan 1, 2027:• Concurrent sandboxes: 2,000 (burst 5,000) -> 10 (burst 25)",
    );
  });

  it("does so in the window for Developer too", async () => {
    lower("Developer", "Concurrent sandboxes: 5000 -> 4");
    openPage(plansReply("business"));
    await press("Switch to Developer");
    expect(
      await screen.findByTestId("downgrade-lost-features"),
    ).toHaveTextContent(
      "Changes effective Jan 1, 2027:• Concurrent sandboxes: 2,000 (burst 5,000) -> 4",
    );
  });
});

describe("the windows that add something", () => {
  it.each([
    [
      "Security Pack",
      "business",
      66,
      "raises your monthly spend limit from $66 to $106.",
    ],
    [
      "Dedicated Warm Pool",
      "team",
      33,
      "raises your monthly spend limit from $33 to $103.",
    ],
    ["Security Pack", "business", 50, null],
    ["Security Pack", "business", null, null],
  ])(
    "for the %s on %s with a limit of %s",
    async (name, current, limit, says) => {
      openPage(plansReply(current, { hard_cap_usd: limit }));
      await press(`Add ${name}`);
      const dialog = await screen.findByRole("dialog");
      const line = within(dialog).queryByTestId("addon-spend-limit-change");
      if (says) expect(line).toHaveTextContent(says);
      else expect(line).toBeNull();
    },
  );

  it.each([
    ["the contract is active", { custom_contract: { active: true } }],
    ["the contract has no flag of its own", { custom_contract: { id: "c" } }],
  ])("says nothing of the spend limit when %s", async (_name, contract) => {
    openPage(plansReply("business", { hard_cap_usd: 66, ...contract }));
    await press("Add Security Pack");
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByTestId("addon-spend-limit-change")).toBeNull();
  });

  it.each([
    [
      "single sign-on",
      { saml_sso: { allowed: true }, audit_logs: { allowed: true } },
      "Your organization already has SAML SSO and audit-log export. The Security Pack adds HIPAA BAA and custom roles. If you removed the pack in the last 14 days, SAML SSO ends soon unless you add it again.",
    ],
    [
      "something else",
      { saml_sso: { allowed: false }, audit_logs: { allowed: true } },
      "Your organization already has audit-log export. The Security Pack adds SAML SSO, HIPAA BAA and custom roles.",
    ],
  ])(
    "names what the organization has already, with %s, apart from what the Security Pack adds",
    async (_name, features, says) => {
      let answer;
      capabilities = () =>
        new Promise((resolve) => {
          answer = resolve;
        });
      openPage(plansReply("business"));
      await press("Add Security Pack");
      const contents = await screen.findByTestId("security-pack-contents");
      // No list at all until it is known which one is right.
      expect(contents.textContent).toBe("");
      expect(contents.querySelector(".MuiSkeleton-root")).not.toBeNull();

      await act(async () =>
        answer({ data: { display_mode: "cloud", features } }),
      );
      await waitFor(() => expect(contents.textContent).toBe(says));
    },
  );

  it.each([
    ["the answer fails", () => Promise.reject({ statusCode: 500 })],
    [
      "the answer is about a license, not a plan",
      () =>
        Promise.resolve({
          data: {
            display_mode: "enterprise",
            features: { saml_sso: { allowed: true } },
          },
        }),
    ],
  ])("names everything in the Security Pack when %s", async (_name, answer) => {
    capabilities = vi.fn(answer);
    openPage(plansReply("business"));
    await press("Add Security Pack");
    // A failed read is tried once more first, after a second.
    await waitFor(
      () =>
        expect(screen.getByTestId("security-pack-contents").textContent).toBe(
          "Turns on SAML SSO, HIPAA BAA, audit-log export and custom roles.",
        ),
      { timeout: 4000 },
    );
    expect(capabilities).toHaveBeenCalled();
  });

  it("says how the Dedicated Warm Pool is charged, without an amount for today", async () => {
    openPage(plansReply("team"));
    await press("Add Dedicated Warm Pool");
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "You are charged now for the rest of the current billing period: a part of $70. After that you pay $70 every month",
    );
    expect(dialog).toHaveTextContent(
      "The exact amount cannot be shown here right now.",
    );
    expect(mockPost).not.toHaveBeenCalledWith(ADDON_URL, expect.anything());
  });

  it("names no fee for the Dedicated Warm Pool when none was sent", async () => {
    const reply = plansReply("team");
    reply.data.result.addons[1].platform_fee_monthly = undefined;
    openPage(reply);
    await press("Add Dedicated Warm Pool");
    const notice = await screen.findByTestId("addon-preview-fallback");
    expect(notice).toHaveTextContent("The exact amount cannot be shown here");
    expect(notice).not.toHaveTextContent("$0");
  });
});

describe("the page", () => {
  it.each([
    ["2027-01-01T00:00:00", "Inactive on Jan 1, 2027"],
    ["soon", "Scheduled to cancel at period end"],
  ])("names the end of an add-on sent as %s", async (day, says) => {
    const reply = plansReply("team", {
      pending_cancel: true,
      cancel_at: day,
      current_plan: "boost",
      plan_v2: "",
      tiers: [],
      addons: [
        {
          key: "boost",
          display_name: "Boost",
          platform_fee_monthly: 9,
          is_current: true,
          features: {},
        },
      ],
    });
    openPage(reply);
    expect(await screen.findByText(says)).toBeInTheDocument();
  });

  it("writes the renewal day in words", async () => {
    openPage(plansReply("team"));
    expect(await screen.findByText(/Renews Jan 1, 2027/)).toBeInTheDocument();
  });

  it("shows a custom contract without old plan names, double features or raw ranges", async () => {
    openPage(
      plansReply("enterprise", {
        isCustomPricing: true,
        tiers: [],
        customDetails: {
          features: {
            has_knowledge_base: true,
            knowledge_bases: 12,
            has_audit_logs: true,
          },
          pricing: {
            storage: {
              display_name: "Storage",
              display_unit: "gb",
              tiers: [
                { start: 0, end: 1024, rate: 0.5 },
                { start: 1024, end: null, rate: 0.1 },
              ],
            },
            // Numbers as text, and no unit.
            other: {
              display_name: "Other",
              tiers: [
                { start: "0", end: "2048", rate: 3 },
                { start: "2048", end: null, rate: 2 },
              ],
            },
            text_sim: {
              display_name: "Text",
              display_unit: "credits",
              tiers: [{ start: 0, end: null, rate: 0.25 }],
            },
          },
        },
      }),
    );
    expect(await screen.findByText("Your plan features")).toBeInTheDocument();
    expect(screen.queryByText(/Boost, Scale/)).toBeNull();
    expect(screen.getAllByText("Knowledge Bases")).toHaveLength(1);
    expect(screen.getByText("Knowledge Bases").closest("tr")).toHaveTextContent(
      "12",
    );
    expect(screen.getByText("Audit Logs")).toBeInTheDocument();
    ["0 – 1,024 GB", "$0.50 per GB/mo", "Above 1,024 GB", "$0.10 per GB/mo"]
      .concat(["All usage", "$0.25 per credit"])
      .forEach((text) => expect(screen.getByText(text)).toBeInTheDocument());
    const cells = screen.getAllByRole("cell").map((cell) => cell.textContent);
    expect(cells).toEqual(expect.arrayContaining(["0 – 2,048", "Above 2,048"]));
  });

  it.each([
    ["a cent for an AI credit", 0.01, false],
    ["a dollar for a credit", 1, true],
  ])("with a price list of %s", async (_name, price, isSaid) => {
    openPage(
      plansReply("developer", {
        pricing: {
          ai_credits: {
            display_name: "AI Credits",
            display_unit: "credit",
            tiers: [
              { up_to: 2000, price_per_unit: 0 },
              { up_to: null, price_per_unit: price },
            ],
          },
        },
      }),
    );
    await press(/All usage rates/);
    const close = await screen.findByLabelText("Close usage rates");
    const drawer = close.closest('[role="dialog"], .MuiDrawer-root');
    expect(/1 credit = \$1 USD/.test(drawer.textContent)).toBe(isSaid);
  });
});
