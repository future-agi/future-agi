import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import BudgetManager from "../BudgetManager";

const state = vi.hoisted(() => ({
  get: vi.fn(),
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
    get: (...args) => state.get(...args),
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

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <BudgetManager />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.get.mockReset();
  state.post.mockReset();
  state.put.mockReset();
  state.post.mockResolvedValue({ data: { result: { id: "budget-new" } } });
  state.put.mockResolvedValue({ data: { result: { id: "budget-1" } } });
  state.get.mockImplementation((url) => {
    if (url === "/usage/v2/deployment-info/") {
      return Promise.resolve({
        data: {
          result: {
            total_spend_budgets_enforced: true,
            budget_notices_delivered: true,
          },
        },
      });
    }
    return Promise.resolve({
      data: {
        result: {
          budgets: [
            {
              id: "budget-1",
              name: "Monthly AI credits cap",
              scope: "ai_credits",
              threshold_value: "500",
              action: "notify",
            },
          ],
        },
      },
    });
  });
});

describe("BudgetManager form validation and UX", () => {
  it("marks Budget Name and Threshold as required", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));

    expect(screen.getByLabelText(/^Budget Name/)).toBeRequired();
    expect(screen.getByLabelText(/^Threshold/)).toBeRequired();
  });

  it("accepts commas and surrounding spaces in Threshold and submits normalized plain numbers", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));

    fireEvent.change(screen.getByLabelText(/^Budget Name/), {
      target: { value: "  Monthly cap  " },
    });
    fireEvent.change(screen.getByLabelText(/^Threshold/), {
      target: { value: " 1,000.50 " },
    });

    const createBtn = screen.getByRole("button", { name: "Create Budget" });
    expect(createBtn).not.toBeDisabled();

    fireEvent.change(screen.getByLabelText(/^Threshold/), {
      target: { value: "1,5" },
    });
    expect(screen.getByText("Enter a positive number")).toBeInTheDocument();
    expect(createBtn).toBeDisabled();

    fireEvent.change(screen.getByLabelText(/^Threshold/), {
      target: { value: " 1,000.50 " },
    });
    fireEvent.click(createBtn);

    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith(
        "/usage/v2/budgets/",
        expect.objectContaining({
          name: "Monthly cap",
          threshold_value: "1000.50",
        }),
      ),
    );
  });

  it("keeps Create Budget disabled when Budget Name is whitespace-only", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));

    fireEvent.change(screen.getByLabelText(/^Budget Name/), {
      target: { value: "    " },
    });
    fireEvent.change(screen.getByLabelText(/^Threshold/), {
      target: { value: "50" },
    });

    expect(
      screen.getByRole("button", { name: "Create Budget" }),
    ).toBeDisabled();
    expect(state.post).not.toHaveBeenCalled();
  });

  it("rejects thresholds with more than 12 integer digits and allows 12", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));

    fireEvent.change(screen.getByLabelText(/^Budget Name/), {
      target: { value: "Large cap" },
    });
    const threshold = screen.getByLabelText(/^Threshold/);

    fireEvent.change(threshold, { target: { value: "1,234,567,890,123" } });
    expect(screen.getByText("Use 12 digits or fewer")).toBeInTheDocument();
    expect(threshold).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByRole("button", { name: "Create Budget" }),
    ).toBeDisabled();

    fireEvent.change(threshold, { target: { value: "123456789012.99" } });
    expect(screen.queryByText("Use 12 digits or fewer")).toBeNull();
    expect(threshold).toHaveAttribute("aria-invalid", "false");
    expect(
      screen.getByRole("button", { name: "Create Budget" }),
    ).not.toBeDisabled();
  });

  it("enforces a 100-character max length on Budget Name", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));

    const nameInput = screen.getByLabelText(/^Budget Name/);
    expect(nameInput).toHaveAttribute("maxlength", "100");

    fireEvent.change(nameInput, { target: { value: "a".repeat(130) } });
    expect(nameInput).toHaveValue("a".repeat(100));
  });

  it("shows locked Scope helper text only when editing an existing budget", async () => {
    mount();
    const helperText =
      "Scope can't be changed. To use a different one, create a new budget.";

    fireEvent.click(await screen.findByRole("button", { name: "Add Budget" }));
    expect(screen.queryByText(helperText)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() =>
      expect(screen.getByTitle("Edit budget")).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByTitle("Edit budget"));
    expect(
      await screen.findByRole("dialog", { name: "Edit Budget" }),
    ).toBeVisible();
    expect(screen.getByText(helperText)).toBeInTheDocument();
  });

  it.each([
    ["the name", /^Budget Name/, " Credits cap ", { name: "Credits cap" }],
    ["the limit", /^Threshold/, "1,000", { threshold_value: "1000" }],
    ["nothing", /^Threshold/, " 500 ", {}],
  ])(
    "sends only what was changed in an edit: %s",
    async (_what, field, value, sent) => {
      mount();
      fireEvent.click(await screen.findByTitle("Edit budget"));
      fireEvent.change(screen.getByLabelText(field), { target: { value } });
      fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

      await waitFor(() =>
        expect(state.put).toHaveBeenCalledWith(
          "/usage/v2/budgets/budget-1/",
          sent,
        ),
      );
    },
  );

  it("sends the old limit again when the answer to a new one was lost", async () => {
    state.put.mockRejectedValueOnce(new Error("Network Error"));
    mount();
    fireEvent.click(await screen.findByTitle("Edit budget"));
    const save = async (value, calls) => {
      fireEvent.change(screen.getByLabelText(/^Threshold/), {
        target: { value },
      });
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Save Changes" }),
        ).toBeEnabled(),
      );
      fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
      await waitFor(() => expect(state.put).toHaveBeenCalledTimes(calls));
      return state.put.mock.calls[calls - 1][1];
    };

    expect(await save("1000", 1)).toEqual({ threshold_value: "1000" });
    expect(await save("500", 2)).toEqual({ threshold_value: "500" });
  });
});
