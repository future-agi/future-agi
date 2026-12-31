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
  snackbar: vi.fn(),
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
vi.mock("notistack", () => ({ enqueueSnackbar: state.snackbar }));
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
  state.snackbar.mockReset();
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

  it("offers no pause where the scope has none, and drops one already picked", async () => {
    mount({ budgets: [], scopes: SCOPES });
    await addBudget();
    await choose(1, /^Pause/);
    await choose(0, "Observe Ingest");

    expect(
      screen.getByText("Pause is not offered for this kind of usage."),
    ).toBeInTheDocument();
    const action = within(screen.getByRole("dialog")).getAllByRole(
      "combobox",
    )[1];
    expect(action).toHaveTextContent(/^Notify/);
    expect(action).toHaveAccessibleDescription(
      "Pause is not offered for this kind of usage.",
    );
    expect(choices(await openMenu(1)).join()).not.toMatch(/Pause/);
  });

  it("keeps the old list for a billing package that sends none", async () => {
    mount({ budgets: [] });
    await addBudget();

    const names = choices(await openMenu(0));
    expect(names).toContain("AI Credits");
    expect(names).toContain("Total Spend");
  });
});

describe("a budget the server refuses", () => {
  const save = async () => {
    mount({ budgets: [], scopes: SCOPES });
    await addBudget();
    fireEvent.change(screen.getByLabelText(/Budget Name/), {
      target: { value: "Evals" },
    });
    fireEvent.change(screen.getByLabelText(/Threshold/), {
      target: { value: "100" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create Budget" }));
    await waitFor(() => expect(state.snackbar).toHaveBeenCalled());
    return state.snackbar.mock.calls[0][0];
  };

  it("says why, where the server does", async () => {
    state.post.mockRejectedValue({
      status: false,
      result: "Not counted for you.",
      statusCode: 400,
    });
    expect(await save()).toBe("Not counted for you.");
  });

  it("says that it failed, where the server gives no reason", async () => {
    state.post.mockRejectedValue(new Error("Network Error"));
    expect(await save()).toBe("Failed to create budget");
  });
});

describe("a saved budget", () => {
  const NOT_COMPARED =
    'Your plan counts no usage under the name "AI Credits", so what you have used is not compared with this limit. Delete this budget and add one from the current list.';

  it("says that it is not compared when the plan counts nothing under its name", async () => {
    mount({
      budgets: [budget("ai_credits", { counted: false })],
      scopes: SCOPES,
    });

    const saved = await row("ai_credits");
    expect(saved).toHaveTextContent(NOT_COMPARED);
    // Its notices are beside the point.
    expect(saved).not.toHaveTextContent("Email notices are not sent");
  });

  it("says that it still pauses when it was reached this month, before a plan change", async () => {
    const fired = (month) =>
      budget("ai_credits", { counted: false, last_triggered_period: month });
    const thisMonth = new Date().toISOString().slice(0, 7);
    mount({
      budgets: [
        fired(thisMonth),
        { ...fired("2026-01"), id: "earlier", name: "earlier limit" },
        {
          ...fired(thisMonth),
          id: "notice",
          name: "notice limit",
          action: "notify",
        },
      ],
      scopes: SCOPES,
    });

    const paused = await row("ai_credits");
    expect(paused).toHaveTextContent(
      "Reached this month: it pauses this usage until the month ends. Delete it to lift the pause, then add a budget from the current list.",
    );
    expect(paused).not.toHaveTextContent("not compared");
    // The pause of an earlier month is over, and a notice pauses nothing.
    expect(await row("earlier")).toHaveTextContent(NOT_COMPARED);
    expect(await row("notice")).toHaveTextContent(NOT_COMPARED);
  });

  it("says so too while its e-mails are not handed over yet", async () => {
    mount({
      budgets: [
        budget("ai_credits", {
          counted: false,
          last_triggered_period: null,
          last_triggered_at: new Date().toISOString(),
        }),
      ],
      scopes: SCOPES,
    });

    const saved = await row("ai_credits");
    expect(saved).toHaveTextContent("Reached this month");
    expect(saved).not.toHaveTextContent("not compared");
  });

  describe("that sees only a part of its usage", () => {
    const missing = (fields) =>
      budget("eval_judge_runs", {
        action: "warn",
        rest_counted_as: ["Credits"],
        ...fields,
      });
    // The plan does not offer it, so its words come with the saved budgets.
    const OFFERED = SCOPES.filter((s) => s.value !== "eval_judge_runs");
    const SAVED = [
      {
        value: "eval_judge_runs",
        label: "LLM-as-Judge Evals",
        unit: "runs",
        actions: ["notify", "warn"],
      },
    ];
    const show = (...budgets) =>
      mount({ budgets, scopes: OFFERED, saved_scopes: SAVED });

    it("says which kind counts the rest, and names its own kind in words", async () => {
      show(missing());

      const saved = await row("eval_judge_runs");
      expect(saved).toHaveTextContent("LLM-as-Judge Evals: 5 runs → Warn");
      expect(saved).toHaveTextContent(
        "This budget misses the usage that your plan counts as Credits. Add a budget on Credits too.",
      );
      expect(saved).not.toHaveTextContent("Pause is not offered");
    });

    it("names every kind that counts a part of the rest", async () => {
      show(missing({ rest_counted_as: ["Storage", "Tracing Events"] }));

      expect(await row("eval_judge_runs")).toHaveTextContent(
        "This budget misses the usage that your plan counts as Storage and Tracing Events. Add budgets on Storage and Tracing Events too.",
      );
    });

    it("says it beside what its saved pause does", async () => {
      show(missing({ action: "pause" }));

      const saved = await row("eval_judge_runs");
      expect(saved).toHaveTextContent("Add a budget on Credits too.");
      expect(saved).toHaveTextContent(
        "Pause is not offered for this kind of usage. Don't rely on this budget to stop it.",
      );
    });

    it("says nothing of it while it is off, and nothing where all of it is counted", async () => {
      show(
        missing({ is_active: false }),
        budget("ai_feature_usd", { rest_counted_as: [] }),
      );

      expect(await row("eval_judge_runs")).toHaveTextContent(
        "This budget is off.",
      );
      await row("ai_feature_usd");
      expect(screen.queryByText(/misses the usage/)).not.toBeInTheDocument();
    });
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
    expect(screen.queryByText(/not compared/)).not.toBeInTheDocument();
  });

  it("says what a pause that is no longer offered does", async () => {
    mount({
      budgets: [budget("observe_ingest_gb"), budget("gateway_cache_hits")],
      scopes: [
        ...SCOPES,
        {
          value: "gateway_cache_hits",
          label: "Gateway Semantic Cache Hits",
          unit: "hits",
          actions: ["notify", "warn"],
        },
      ],
    });

    expect(await row("observe_ingest_gb")).toHaveTextContent(
      "Pause is not offered for this kind of usage. While this budget is reached, new traces and recordings are not stored. Change it to Notify or Warn to keep them.",
    );
    expect(await row("gateway_cache_hits")).toHaveTextContent(
      "Pause is not offered for this kind of usage. Don't rely on this budget to stop it.",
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
    expect(state.put.mock.calls[0][1]).not.toHaveProperty("scope");
  });
});
