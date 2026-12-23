import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import BudgetManager from "../BudgetManager";

const state = vi.hoisted(() => ({
  reply: {},
  post: vi.fn(),
  put: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "workspace_admin",
    user: { organization_role: "Owner" },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (url) =>
      Promise.resolve({
        data: {
          result: url.includes("deployment-info")
            ? {
                total_spend_budgets_enforced: true,
                budget_notices_delivered: false,
              }
            : state.reply,
        },
      }),
    post: (...args) => state.post(...args),
    put: (...args) => state.put(...args),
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

const ALL = ["notify", "warn", "pause"];
const SCOPES = [
  {
    value: "eval_judge_runs",
    label: "LLM-as-Judge Evals",
    unit: "runs",
    actions: ALL,
  },
  { value: "ai_feature_usd", label: "AI Features", unit: "USD", actions: ALL },
  {
    value: "observe_ingest_gb",
    label: "Observe Ingest",
    unit: "GB",
    actions: ["notify", "warn"],
  },
  { value: "total_spend", label: "Total Spend", unit: "USD", actions: ALL },
];

const budget = (scope, fields) => ({
  id: scope,
  name: `${scope} limit`,
  scope,
  threshold_value: "5.0000",
  action: "pause",
  is_active: true,
  counted: true,
  ...fields,
});

function mount(reply) {
  state.reply = reply;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BudgetManager />
    </QueryClientProvider>,
  );
}

const row = async (scope) =>
  (await screen.findByText(`${scope} limit`)).closest(
    '[data-testid="usage-budget-row"]',
  );
const addBudget = async () =>
  fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));
// The dialog's drop-downs: Scope is the first, Action the second.
const openMenu = async (index) => {
  await userEvent.click(
    within(screen.getByRole("dialog")).getAllByRole("combobox")[index],
  );
  return within(await screen.findByRole("listbox"));
};
const choices = (menu) => menu.getAllByRole("option").map((o) => o.textContent);
const choose = async (index, name) =>
  userEvent.click((await openMenu(index)).getByRole("option", { name }));

beforeEach(() => {
  state.post.mockReset().mockResolvedValue({ data: { result: { id: 1 } } });
  state.put.mockReset().mockResolvedValue({ data: { result: { id: 1 } } });
});

describe("what a budget can watch", () => {
  it("offers the kinds of usage the plan counts, and saves the first by default", async () => {
    mount({ budgets: [], scopes: SCOPES });
    await addBudget();

    expect(choices(await openMenu(0))).toEqual(SCOPES.map((s) => s.label));
    await userEvent.keyboard("{Escape}");
    fireEvent.change(screen.getByLabelText(/Budget Name/), {
      target: { value: "Evals" },
    });
    fireEvent.change(screen.getByLabelText(/Threshold/), {
      target: { value: "100" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create Budget" }));

    await waitFor(() => expect(state.post).toHaveBeenCalled());
    expect(state.post.mock.calls[0][1]).toMatchObject({
      scope: "eval_judge_runs",
      threshold_value: "100",
    });
  });

  it("offers no pause where nothing can be paused, and drops one already picked", async () => {
    mount({ budgets: [], scopes: SCOPES });
    await addBudget();
    await choose(1, /^Pause/);
    await choose(0, "Observe Ingest");

    expect(
      screen.getByText("This kind of usage can't be paused."),
    ).toBeInTheDocument();
    expect(choices(await openMenu(1)).join()).not.toMatch(/Pause/);
    expect(
      within(screen.getByRole("dialog")).getAllByRole("combobox", {
        hidden: true,
      })[1],
    ).toHaveTextContent(/^Notify/);
  });

  it("keeps the old list for a billing package that sends none", async () => {
    mount({ budgets: [] });
    await addBudget();

    const names = choices(await openMenu(0));
    expect(names).toContain("Credits");
    expect(names).toContain("Total Spend");
  });
});

describe("a saved budget", () => {
  it("says that it is never reached when the plan does not count its usage", async () => {
    mount({
      budgets: [budget("ai_credits", { counted: false })],
      scopes: SCOPES,
    });

    const saved = await row("ai_credits");
    expect(saved).toHaveTextContent(
      "Never reached: your plan does not count Credits. Delete this budget and add one for usage your plan counts.",
    );
    // Its notices are beside the point.
    expect(saved).not.toHaveTextContent("Email notices are not sent");
  });

  it("claims nothing when its usage is counted, or when that is not known", async () => {
    mount({
      budgets: [
        budget("eval_judge_runs"),
        budget("ai_credits", { counted: undefined }),
      ],
      scopes: SCOPES,
    });

    expect(await row("eval_judge_runs")).toHaveTextContent(
      "LLM-as-Judge Evals: 5 runs → Pause Usage",
    );
    expect(screen.queryByText(/Never reached/)).not.toBeInTheDocument();
  });

  it("says that a pause does nothing where nothing can be paused", async () => {
    mount({ budgets: [budget("observe_ingest_gb")], scopes: SCOPES });

    expect(await row("observe_ingest_gb")).toHaveTextContent(
      "Usage is not paused when this budget is reached: this kind of usage can't be paused.",
    );
  });

  it("writes a limit in dollars as money", async () => {
    mount({ budgets: [budget("ai_feature_usd")], scopes: SCOPES });

    expect(await row("ai_feature_usd")).toHaveTextContent(
      "AI Features: $5.00 → Pause Usage",
    );
  });

  it("keeps its scope when edited, also one that is not offered any more", async () => {
    mount({
      budgets: [budget("ai_credits", { counted: false })],
      scopes: SCOPES,
    });
    fireEvent.click(await screen.findByTitle("Edit budget"));

    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getAllByRole("combobox")[0]).toHaveTextContent("Credits");
    fireEvent.click(dialog.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(state.put).toHaveBeenCalled());
    expect(state.put.mock.calls[0][1]).toMatchObject({ scope: "ai_credits" });
  });
});
