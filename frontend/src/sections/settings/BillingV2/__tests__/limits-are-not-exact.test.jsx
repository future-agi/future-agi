import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import BudgetManager from "../BudgetManager";
import SpendLimitCard from "../SpendLimitCard";

const state = vi.hoisted(() => ({
  get: vi.fn(),
  enforced: true,
  budgets: [],
  scopes: [],
}));

const ANY_ACTION = ["notify", "warn", "pause"];
const SCOPES = [
  {
    value: "eval_judge_runs",
    label: "LLM-as-Judge Evals",
    unit: "runs",
    actions: ANY_ACTION,
  },
  {
    value: "observe_ingest_gb",
    label: "Observe Ingest",
    unit: "GB",
    actions: ["notify", "warn"],
  },
  {
    value: "sandbox_vcpu_hours",
    label: "Sandbox Compute",
    unit: "vCPU hours",
    actions: ANY_ACTION,
  },
  {
    value: "total_spend",
    label: "Total Spend",
    unit: "USD",
    actions: ANY_ACTION,
  },
];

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
  /pause can take several minutes to start after the threshold is reached, so usage can end above it\. Running work can stop partway\./i;

const field = (dialog, label) =>
  within(dialog).getAllByRole("combobox")[{ Scope: 0, Action: 1 }[label]];

const choose = async (dialog, label, option) => {
  fireEvent.mouseDown(field(dialog, label));
  fireEvent.click(await screen.findByRole("option", { name: option }));
};

const openDialog = async () => {
  mount(<BudgetManager />);
  fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));
  return screen.findByRole("dialog");
};

const editSaved = async (scope) => {
  state.budgets = [
    {
      id: "saved",
      name: "Saved",
      scope,
      threshold_value: "100",
      action: "pause",
      is_active: true,
    },
  ];
  mount(<BudgetManager />);
  const edit = await screen.findByTitle("Edit budget");
  await waitFor(() => expect(edit).not.toBeDisabled());
  fireEvent.click(edit);
  return screen.findByRole("dialog");
};

beforeEach(() => {
  state.enforced = true;
  state.budgets = [];
  state.scopes = SCOPES;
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
            : { budgets: state.budgets, scopes: state.scopes },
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
    expect(field(dialog, "Action")).toHaveAccessibleDescription(NOT_EXACT);
  });

  it("is not said about a total-spend budget that pauses nothing", async () => {
    state.enforced = false;
    const dialog = await openDialog();
    await choose(dialog, "Action", /^Pause/);
    expect(within(dialog).getByText(NOT_EXACT)).toBeInTheDocument();

    await choose(dialog, "Scope", /^Total Spend/);
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();
  });

  it("says which sandboxes a pause refuses", async () => {
    const words =
      /only refuses new sandboxes in Omega Console, and can take several minutes to start\. Simulations can still use sandbox time/;
    const dialog = await openDialog();
    await choose(dialog, "Scope", /^Sandbox Compute/);
    expect(within(dialog).queryByText(words)).not.toBeInTheDocument();

    await choose(dialog, "Action", /^Pause/);
    expect(field(dialog, "Action")).toHaveAccessibleDescription(words);
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();

    await choose(dialog, "Scope", /^LLM-as-Judge/);
    expect(within(dialog).queryByText(words)).not.toBeInTheDocument();
  });

  it("is not said where the billing package does not say what it counts", async () => {
    state.enforced = undefined;
    state.scopes = undefined;
    const dialog = await openDialog();
    await choose(dialog, "Action", /^Pause/);

    for (const scope of [/^Credits/, /^Total Spend/]) {
      await choose(dialog, "Scope", scope);
      expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();
    }
  });

  it("is said about a saved pause budget the plan counts", async () => {
    const dialog = await editSaved("eval_judge_runs");
    expect(within(dialog).getByText(NOT_EXACT)).toBeInTheDocument();
  });

  it.each([
    ["cannot be paused", "observe_ingest_gb"],
    ["is not counted by the plan", "ai_credits"],
  ])("is not said about a saved budget whose usage %s", async (_, scope) => {
    const dialog = await editSaved(scope);
    expect(field(dialog, "Action")).toHaveTextContent(/^Pause/);
    expect(within(dialog).queryByText(NOT_EXACT)).not.toBeInTheDocument();
  });

  it("is said on the monthly spend limit card", async () => {
    state.get.mockResolvedValue({ data: { result: { hard_cap_usd: null } } });
    mount(<SpendLimitCard />);
    expect(
      await screen.findByText(
        /After spend reaches it, usage is paused\. That can take several minutes, so spend can end above the limit\. Running work can stop partway\./,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/hard monthly USD cap/)).not.toBeInTheDocument();
  });
});
