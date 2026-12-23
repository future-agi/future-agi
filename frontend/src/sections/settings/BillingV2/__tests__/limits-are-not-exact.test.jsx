import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import BudgetManager from "../BudgetManager";
import SpendLimitCard from "../SpendLimitCard";

const state = vi.hoisted(() => ({ get: vi.fn(), enforced: true }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "workspace_admin",
    user: { organization_role: "Owner" },
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => state.get(...args),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    settings: {
      v2: {
        budgets: "/usage/v2/budgets/",
        budgetDetail: (id) => `/usage/v2/budgets/${id}/`,
        deploymentInfo: "/usage/v2/deployment-info/",
      },
    },
  },
}));

const mount = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

const NOT_EXACT =
  /pause starts shortly after the threshold is reached, and running work still finishes, so usage can end above it/i;

const choose = async (dialog, label, option) => {
  const index = { Scope: 0, Action: 1 }[label];
  fireEvent.mouseDown(within(dialog).getAllByRole("combobox")[index]);
  fireEvent.click(await screen.findByRole("option", { name: option }));
};

const openDialog = async () => {
  mount(<BudgetManager />);
  fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));
  return screen.findByRole("dialog");
};

beforeEach(() => {
  state.enforced = true;
  state.get.mockReset();
  state.get.mockImplementation((url) =>
    Promise.resolve({
      data: {
        result:
          url === "/usage/v2/deployment-info/"
            ? {
                total_spend_budgets_enforced: state.enforced,
                budget_notices_delivered: true,
              }
            : { budgets: [] },
      },
    }),
  );
});

describe("a pause is not an exact ceiling", () => {
  it("is said in the budget dialog once Pause is chosen, and only then", async () => {
    const dialog = await openDialog();
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();

    await choose(dialog, "Action", /^Warn/);
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();

    await choose(dialog, "Action", /^Pause/);
    expect(within(dialog).getByText(NOT_EXACT)).toBeInTheDocument();
  });

  it("is not said about a total-spend budget that pauses nothing", async () => {
    state.enforced = false;
    const dialog = await openDialog();
    await choose(dialog, "Action", /^Pause/);
    expect(within(dialog).getByText(NOT_EXACT)).toBeInTheDocument();

    await choose(dialog, "Scope", /^Total Spend/);
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();
  });

  it("is said on the monthly spend limit card", async () => {
    state.get.mockResolvedValue({ data: { result: { hard_cap_usd: null } } });
    mount(<SpendLimitCard />);
    expect(
      await screen.findByText(
        /New work is paused shortly after spend reaches it\. Running work still finishes, so spend can end above the limit\./,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/hard monthly USD cap/)).not.toBeInTheDocument();
  });
});
