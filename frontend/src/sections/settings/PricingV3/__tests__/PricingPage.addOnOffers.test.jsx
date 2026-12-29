import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

// What the add-on and pack cards offer on each plan, and what the server gets.

const mockGet = vi.fn();
const mockPost = vi.fn();
let mockOrgLevel;

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
  },
  endpoints: {
    settings: {
      v2: {
        plansAndAddons: "/plans",
        addAddon: "/add-addon",
        removeAddon: "/remove-addon",
        packs: "/packs",
        packAttach: (slug) => `/packs/${slug}/attach`,
        packDetach: (slug) => `/packs/${slug}/detach`,
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

const NAMES = {
  developer: "Developer",
  team: "Team",
  business: "Business",
  enterprise: "Enterprise",
};

const addOn = (key, display_name, features, is_current = false) => ({
  key,
  display_name,
  platform_fee_monthly: 10,
  is_current,
  features: { included_plans: ["enterprise"], ...features },
});

const PACK = {
  key: "early-access",
  display_name: "Early access",
  description: "Two features before everybody else.",
  platform_fee_monthly: 0,
  is_current: false,
  features: {
    eligible_plans: ["team", "business"],
    included_plans: [],
    purchase_enabled: true,
    included_features: ["audit_logs", "beta_reports"],
    entitlement_flags: ["has_audit_logs", "has_beta_reports"],
  },
};

const PACK_STATUS = {
  slug: "early-access",
  monthly_price_usd: 0,
  stripe_price_id: "",
  stripe_price_env: "",
  enabled: false,
  included: false,
  attached: false,
  eligible: true,
};

let plan;
let securityPack;
let warmPoolOnSale;
let packs;
let packStatus;
let isEnding;
let mockRole;
let packCardsFail;

vi.mock("src/auth/hooks/use-auth-context", async (load) => ({
  ...(await load()),
  useSafeAuthContext: () => ({ user: { organization_role: mockRole } }),
}));

vi.mock("../PackCards", async (load) => {
  const { default: PackCards } = await load();
  return {
    default: (props) => {
      if (packCardsFail) throw new Error("not loaded");
      return <PackCards {...props} />;
    },
  };
});

function reply(url) {
  if (url === "/packs") {
    if (packStatus instanceof Error) return Promise.reject(packStatus);
    return Promise.resolve({ data: { plan, packs: [packStatus] } });
  }
  return Promise.resolve({
    data: {
      result: {
        current_plan: plan,
        plan_v2: plan,
        security_pack_enabled: securityPack,
        pending_cancel: isEnding,
        hard_cap_usd: 450,
        tiers: Object.entries(NAMES).map(([key, display_name]) => ({
          key,
          display_name,
          platform_fee_monthly: 0,
          is_current: key === plan,
          features: {},
        })),
        addons: [
          addOn(
            "security_pack",
            "Security Pack",
            { eligible_plans: ["business"], purchase_enabled: true },
            securityPack,
          ),
          addOn("sandbox_burst", "Dedicated Warm Pool", {
            eligible_plans: ["team", "business"],
            purchase_enabled: warmPoolOnSale,
          }),
          ...packs,
        ],
        pricing: {},
      },
    },
  });
}

async function openPage() {
  mockGet.mockImplementation(reply);
  const { default: PricingPage } = await import("../PricingPage");
  // The page loads the pack cards when it needs them; the first load is slow.
  await import("../PackCards");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>,
  );
  await screen.findByTestId(packs.length > 0 ? "plans-packs" : "plans-addons");
}

const card = (key) => within(screen.getByTestId(`addon-card-${key}`));
const packCard = () => within(screen.getByTestId("pack-card-early-access"));

beforeEach(() => {
  vi.clearAllMocks();
  mockOrgLevel = 15;
  mockPost.mockResolvedValue({ data: {} });
  plan = "business";
  securityPack = false;
  warmPoolOnSale = true;
  packs = [];
  packStatus = PACK_STATUS;
  isEnding = false;
  mockRole = "Owner";
  packCardsFail = false;
});

describe("add-ons on Plans & Pricing", () => {
  it("does not offer an add-on on a plan that cannot have it, and names the plans that can", async () => {
    plan = "team";
    await openPage();

    expect(
      card("security_pack").getByRole("button", { name: "Add Security Pack" }),
    ).toBeDisabled();
    expect(
      card("security_pack").getByText("Available on Business."),
    ).toBeVisible();
    expect(
      card("sandbox_burst").getByRole("button", {
        name: "Add Dedicated Warm Pool",
      }),
    ).toBeEnabled();
  });

  it("names no plan that is not sold on the Developer plan", async () => {
    plan = "developer";
    await openPage();

    expect(
      card("sandbox_burst").getByText("Available on Team and Business."),
    ).toBeVisible();
    expect(screen.queryByText(/Pay-as-you-go/)).not.toBeInTheDocument();
  });

  it("goes on offering the second add-on while the first one is active", async () => {
    securityPack = true;
    await openPage();

    expect(
      card("security_pack").getByRole("button", { name: "Remove add-on" }),
    ).toBeEnabled();
    expect(
      card("sandbox_burst").getByRole("button", {
        name: "Add Dedicated Warm Pool",
      }),
    ).toBeEnabled();
  });

  it("offers no add-on to a Member, who would be refused", async () => {
    mockRole = "Member";
    await openPage();
    const reason =
      "Only an organization Owner or Admin can add or remove an add-on.";

    expect(
      card("security_pack").getByRole("button", { name: "Add Security Pack" }),
    ).toBeDisabled();
    expect(card("security_pack").getByText(reason)).toBeVisible();
  });

  it("lets no Member remove an add-on, and says who can", async () => {
    mockRole = "Member";
    securityPack = true;
    await openPage();

    expect(
      card("security_pack").getByRole("button", { name: "Remove add-on" }),
    ).toBeDisabled();
    expect(card("security_pack").getByText(/Owner or Admin/)).toBeVisible();
  });

  it("offers no add-on on a plan that is set to end, and says what to do", async () => {
    isEnding = true;
    await openPage();

    for (const [key, name] of [
      ["security_pack", "Add Security Pack"],
      ["sandbox_burst", "Add Dedicated Warm Pool"],
    ]) {
      expect(card(key).getByRole("button", { name })).toBeDisabled();
      expect(card(key).getByText(/Keep your plan first/)).toBeVisible();
    }
  });

  // The window reads the server's refusal before a yes is possible.
  it.each([
    [402, "Add a payment method before adding an add-on."],
    [400, "Choose the Team or Business plan before adding an add-on."],
  ])(
    "gives the reason before the yes when the server refuses with %s",
    async (statusCode, result) => {
      mockPost.mockRejectedValue({ statusCode, result });
      await openPage();
      fireEvent.click(
        card("security_pack").getByRole("button", {
          name: "Add Security Pack",
        }),
      );
      const dialog = within(await screen.findByRole("dialog"));

      expect(await dialog.findByText(result)).toBeVisible();
      expect(dialog.getByRole("button", { name: /^Add for/ })).toBeDisabled();
      expect(mockPost).not.toHaveBeenCalledWith(
        "/add-addon",
        expect.anything(),
      );
    },
  );

  // Side by side on a phone, a card is one word wide.
  it("puts the cards one below the other on a narrow page", async () => {
    await openPage();
    const directions = (element) =>
      Array.from(document.styleSheets)
        .flatMap((sheet) => Array.from(sheet.cssRules))
        .filter((rule) => rule.cssRules)
        .flatMap((media) =>
          Array.from(media.cssRules)
            .filter((rule) => element.matches(rule.selectorText))
            .map((rule) => [
              media.conditionText ?? media.media.mediaText,
              rule.style.getPropertyValue("flex-direction"),
            ]),
        )
        .filter(([, direction]) => direction);

    for (const testId of ["v2-plan-card-team", "addon-card-security_pack"]) {
      expect(directions(screen.getByTestId(testId).parentElement)).toEqual([
        [expect.stringMatching(/min-width:\s*0px/), "column"],
        [expect.stringMatching(/min-width:\s*[1-9]/), "row"],
      ]);
    }
  });

  it("says that an add-on is part of the plan", async () => {
    plan = "enterprise";
    await openPage();

    for (const key of ["security_pack", "sandbox_burst"]) {
      expect(
        card(key).getByRole("button", { name: "Included in your plan" }),
      ).toBeDisabled();
    }
  });

  it("does not call an add-on that is not on sale a part of the plan", async () => {
    plan = "enterprise";
    warmPoolOnSale = false;
    await openPage();

    const pool = card("sandbox_burst");
    expect(
      pool.getByRole("button", { name: "Temporarily unavailable" }),
    ).toBeDisabled();
    expect(pool.queryByText("Included in your plan")).not.toBeInTheDocument();
    expect(
      card("security_pack").getByRole("button", {
        name: "Included in your plan",
      }),
    ).toBeDisabled();
  });

  it("does not send people to another plan for an add-on that is not on sale", async () => {
    plan = "developer";
    warmPoolOnSale = false;
    await openPage();

    const pool = card("sandbox_burst");
    expect(
      pool.getByRole("button", { name: "Temporarily unavailable" }),
    ).toBeDisabled();
    expect(
      pool.getByText("This add-on is temporarily unavailable."),
    ).toBeVisible();
    expect(pool.queryByText(/Available on/)).not.toBeInTheDocument();
  });
});

describe("packs of our team on Plans & Pricing", () => {
  beforeEach(() => {
    packs = [PACK];
  });

  it("keeps the page when the cards of the packs cannot be loaded", async () => {
    packCardsFail = true;
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    mockGet.mockImplementation(reply);
    const { default: PricingPage } = await import("../PricingPage");
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PricingPage />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText(/More packs could not be loaded/),
    ).toBeVisible();
    expect(screen.getByText("Choose your tier")).toBeVisible();
    consoleErrorSpy.mockRestore();
  });

  it("asks for no pack when there is none", async () => {
    packs = [];
    await openPage();

    expect(screen.queryByTestId("plans-packs")).not.toBeInTheDocument();
    expect(mockGet).not.toHaveBeenCalledWith("/packs");
  });

  it("adds a free pack through the packs route and then shows it as active", async () => {
    await openPage();
    expect(
      screen.queryByTestId("addon-card-early-access"),
    ).not.toBeInTheDocument();
    expect(packCard().getByText("Beta reports")).toBeVisible();

    const add = await packCard().findByRole("button", {
      name: "Add Early access",
    });
    expect(packCard().getByText("Free")).toBeVisible();
    packStatus = { ...PACK_STATUS, attached: true, enabled: true };
    fireEvent.click(add);

    expect(await packCard().findByText("Active")).toBeVisible();
    expect(mockPost.mock.calls).toEqual([["/packs/early-access/attach", {}]]);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Early access was added.", {
      variant: "success",
    });
    // The plan is still Business, not the pack.
    expect(screen.getByText(/Current:\s*Business/)).toBeInTheDocument();
  });

  it("removes a free pack only after a yes that says what ends", async () => {
    packStatus = { ...PACK_STATUS, attached: true, enabled: true };
    await openPage();

    fireEvent.click(
      await packCard().findByRole("button", { name: "Remove Early access" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(
      dialog.getByText(/turns off Audit-log export and Beta reports at once/),
    ).toBeVisible();
    expect(mockPost).not.toHaveBeenCalled();

    packStatus = PACK_STATUS;
    fireEvent.click(dialog.getByRole("button", { name: "Remove" }));
    expect(
      await packCard().findByRole("button", { name: "Add Early access" }),
    ).toBeEnabled();
    expect(mockPost.mock.calls).toEqual([["/packs/early-access/detach", {}]]);
  });

  it("says that a pack was not added", async () => {
    mockPost.mockRejectedValue({ statusCode: 500 });
    await openPage();

    fireEvent.click(
      await packCard().findByRole("button", { name: "Add Early access" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Early access was not added. Try again, or contact support.",
        { variant: "error" },
      ),
    );
    expect(packCard().queryByText("Active")).not.toBeInTheDocument();
  });

  it.each([
    [
      "a paid pack",
      { monthly_price_usd: 5 },
      "Contact support to add this pack.",
    ],
    [
      "a pack with a price at the payment provider",
      { stripe_price_env: "PACK_PRICE" },
      "Contact support to add this pack.",
    ],
    [
      "a paid pack that is active",
      { monthly_price_usd: 5, attached: true, enabled: true },
      "Contact support to remove this pack.",
    ],
    [
      "a plan that cannot have it",
      { eligible: false },
      "Available on Team and Business.",
    ],
    [
      "a plan that includes it",
      { included: true, enabled: true },
      "Included in your plan.",
    ],
  ])("shows a sentence and no button for %s", async (_, status, sentence) => {
    packStatus = { ...PACK_STATUS, ...status };
    await openPage();

    expect(await packCard().findByText(sentence)).toBeVisible();
    expect(packCard().queryByRole("button")).not.toBeInTheDocument();
  });

  it("does not ask for a second try that would be refused again", async () => {
    packStatus = { ...PACK_STATUS, attached: true, enabled: true };
    mockPost.mockRejectedValue({ statusCode: 409 });
    await openPage();

    fireEvent.click(
      await packCard().findByRole("button", { name: "Remove Early access" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Early access was not removed. Contact support to remove this pack.",
        { variant: "error" },
      ),
    );
  });

  it("calls no pack free while its price is not known", async () => {
    packStatus = { ...PACK_STATUS, stripe_price_env: "PACK_PRICE" };
    await openPage();

    expect(packCard().queryByText("Free")).not.toBeInTheDocument();
    expect(
      await packCard().findByText("Contact support to add this pack."),
    ).toBeVisible();
    expect(packCard().queryByText(/Free|\/mo/)).not.toBeInTheDocument();
  });

  it("names the way out of a paid pack that stopped working", async () => {
    packStatus = {
      ...PACK_STATUS,
      monthly_price_usd: 5,
      attached: true,
      eligible: false,
    };
    await openPage();

    expect(
      await packCard().findByText(
        "You have this pack, but it does not work on your plan. Contact support to remove this pack.",
      ),
    ).toBeVisible();
  });

  it("says before a pack is removed that it cannot be added again", async () => {
    packStatus = {
      ...PACK_STATUS,
      attached: true,
      enabled: true,
      eligible: false,
    };
    await openPage();

    fireEvent.click(
      await packCard().findByRole("button", { name: "Remove Early access" }),
    );
    expect(
      within(await screen.findByRole("dialog")).getByText(
        /turns off .* You cannot add it again yourself on your plan\./,
      ),
    ).toBeVisible();
  });

  it("lets a pack that stopped working after a change of plan be removed", async () => {
    packStatus = { ...PACK_STATUS, attached: true, eligible: false };
    await openPage();

    expect(
      await packCard().findByText(
        "You have this pack, but it does not work on your plan.",
      ),
    ).toBeVisible();
    expect(packCard().queryByText("Active")).not.toBeInTheDocument();
    fireEvent.click(
      packCard().getByRole("button", { name: "Remove Early access" }),
    );
    expect(
      within(await screen.findByRole("dialog")).getByText(
        "The pack ends at once. You cannot add it again yourself on your plan.",
      ),
    ).toBeVisible();
  });

  it("tells a Member who can add a pack", async () => {
    mockOrgLevel = 3;
    await openPage();

    expect(
      await packCard().findByRole("button", { name: "Add Early access" }),
    ).toBeDisabled();
    expect(
      packCard().getByText(
        "Only an organization Owner or Admin can add or remove a pack.",
      ),
    ).toBeVisible();
  });

  it("offers a second try, and no pack, when it cannot check the packs", async () => {
    packStatus = new Error("away");
    await openPage();

    const retry = await packCard().findByRole("button", { name: "Try again" });
    expect(
      packCard().getByText("We could not check if this pack is active."),
    ).toBeVisible();
    packStatus = PACK_STATUS;
    fireEvent.click(retry);
    expect(
      await packCard().findByRole("button", { name: "Add Early access" }),
    ).toBeEnabled();
  });
});
