import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import PricingPage from "../PricingPage";

const { mockGet, mockPost } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mockGet, post: mockPost, put: vi.fn() },
  endpoints: {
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

const LIMIT_TEXT =
  /^Your monthly spend limit is now \$40\b.*You can change it on the Billing page\.$/;

const plan = (key, display_name, current) => ({
  key,
  display_name,
  platform_fee_monthly: 0,
  is_current: key === current,
  features: {},
});

function openPage(current, { hasPack = false, cap } = {}) {
  mockGet.mockImplementation((url) =>
    Promise.resolve({
      data: {
        result:
          url === "/usage/v2/plans-and-addons/"
            ? {
                current_plan: current,
                plan_v2: current,
                hard_cap_usd: cap,
                tiers: [
                  plan("developer", "Developer", current),
                  plan("team", "Team", current),
                  plan("business", "Business", current),
                ],
                addons: [
                  {
                    ...plan("security_pack", "Security Pack"),
                    is_current: hasPack,
                  },
                ],
              }
            : null,
      },
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>,
  );
}

const answerWith = (limit) =>
  mockPost.mockImplementation((url) =>
    Promise.resolve({
      data: {
        result: String(url).includes("preview")
          ? {
              estimated_charge_today_usd: 1,
              recurring_usd: 1,
              preview_source: "stripe",
              amount_due_cents: 100,
              currency: "usd",
              proration_date: 1_760_000_000,
            }
          : { action: "updated", spend_limit: limit },
      },
    }),
  );

const press = async (name) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
};

const limitMessages = () =>
  enqueueSnackbar.mock.calls.filter(([text]) => LIMIT_TEXT.test(text));

const changes = {
  "a plan change": async () => {
    openPage("team");
    await press("Upgrade to Business");
    await press("Confirm upgrade");
  },
  "an added add-on": async () => {
    openPage("business");
    await press("Add Security Pack");
    await press(/^Add for /);
  },
  "a removed add-on": async () => {
    openPage("business", { hasPack: true });
    await press("Remove add-on");
    await press("Remove");
  },
};

describe("Plans page after a change that sets a new spend limit", () => {
  beforeEach(() => vi.clearAllMocks());

  it.each(Object.keys(changes))(
    "names the new limit after %s",
    async (name) => {
      answerWith({ hard_cap_usd: 40, applied_default: true });
      await changes[name]();

      await waitFor(() => expect(limitMessages()).toHaveLength(1));
    },
  );

  it("names the limit from before too", async () => {
    answerWith({ hard_cap_usd: 40, applied_default: true });
    openPage("team", { cap: 20 });
    await press("Upgrade to Business");
    await press("Confirm upgrade");

    await waitFor(() => expect(limitMessages()).toHaveLength(1));
    expect(limitMessages()[0][0]).toMatch(/ It was \$20\b/);
  });

  it.each(Object.keys(changes))(
    "says nothing about a limit that stays, after %s",
    async (name) => {
      answerWith({ hard_cap_usd: 40 });
      await changes[name]();

      await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
      expect(limitMessages()).toHaveLength(0);
    },
  );
});
