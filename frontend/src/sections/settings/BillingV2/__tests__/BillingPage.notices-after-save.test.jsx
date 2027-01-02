import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import BillingPageV2 from "../BillingPage";

// The server ends a pause as soon as its budget or limit is raised or removed.
const server = vi.hoisted(() => ({ paused: true, save: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/pages/dashboard/settings/stripeVariables", () => ({
  stripePromise: Promise.resolve(null),
}));

vi.mock("src/utils/axios", () => {
  const replies = {
    "/billing-overview/": () => ({ plan: "payg", period: "2026-12" }),
    "/notifications/": () => ({
      banners: server.paused
        ? [{ id: "paused", type: "error", message: "Storage is paused." }]
        : [],
    }),
    "/budgets/": () => ({
      budgets: [
        {
          id: 7,
          name: "Storage stop",
          scope: "storage",
          threshold_value: "10",
          action: "pause",
          is_active: true,
        },
      ],
    }),
    "/usage-overview/": () => ({ total_estimated_cost: 450 }),
    "/spend-limit/": () => ({ hard_cap_usd: 450, alert_thresholds: [100] }),
  };
  return {
    default: {
      get: async (url) => {
        if (!replies[url]) throw { statusCode: 404 };
        return { data: { result: replies[url]() } };
      },
      put: (...args) => server.save("put", ...args),
      delete: (...args) => server.save("delete", ...args),
    },
    endpoints: {
      settings: {
        v2: {
          billingOverview: "/billing-overview/",
          notifications: "/notifications/",
          budgets: "/budgets/",
          budgetDetail: (id) => `/budgets/${id}/`,
          spendLimit: "/spend-limit/",
          usageOverview: "/usage-overview/",
        },
      },
    },
  };
});

const press = (name, place = screen) =>
  fireEvent.click(place.getByRole("button", { name }));

describe("the notices of the Billing page", () => {
  beforeEach(() => {
    server.paused = true;
    server.save.mockReset().mockImplementation(async () => {
      server.paused = false;
      return { data: { result: { hard_cap_usd: 900 } } };
    });
  });

  it.each([
    [
      "a budget is raised",
      async () => {
        fireEvent.click(await screen.findByTitle("Edit budget"));
        const dialog = within(await screen.findByRole("dialog"));
        fireEvent.change(dialog.getByLabelText(/Threshold/), {
          target: { value: "500" },
        });
        press("Save Changes", dialog);
      },
    ],
    [
      "a budget is removed",
      async () => {
        fireEvent.click(await screen.findByTitle("Delete budget"));
        press("Delete", within(await screen.findByRole("dialog")));
      },
    ],
    [
      "the spend limit is raised",
      async () => {
        const amount = await screen.findByLabelText(
          "Monthly spend limit (USD)",
        );
        fireEvent.change(amount, { target: { value: "900" } });
        press("Save spend limit");
      },
    ],
  ])("drop a pause that ends when %s", async (_, change) => {
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <BillingPageV2 />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Storage is paused.")).toBeVisible();

    await change();

    await waitFor(() => expect(server.save).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.queryByText("Storage is paused.")).toBeNull(),
    );
  });
});
