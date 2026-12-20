import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";

import BudgetRBACSection from "./BudgetRBACSection";
import { faTestTheme } from "../__tests__/faTheme";

vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);

const state = vi.hoisted(() => ({
  config: null,
  loading: false,
  canEdit: true,
  pending: false,
  remove: null,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  gatewayAdminRefusal: () => null,
  useGatewayAdmin: () => ({ canEdit: state.canEdit }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.config,
    isLoading: state.loading,
    error: null,
    refetch: vi.fn(),
  }),
  // Confirming starts the mutation: it stays pending while the dialog fades.
  useRemoveBudget: () => ({
    mutate: (...args) => {
      state.pending = true;
      state.remove?.(...args);
    },
    isPending: state.pending,
  }),
  useSetBudget: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("./hooks/useBudgetSpend", () => ({
  useBudgetSpend: () => ({
    data: { monthly: { total_spend: 12.5 } },
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isLoading: false }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const BUDGETS = {
  enabled: true,
  default_period: "monthly",
  org_limit: {
    limit: 25,
    on_exceed: "throttle",
    throttle_rpm: 4,
    alert_threshold: 80,
    saved_at: "2026-10-21T08:00:00.000Z",
  },
  keys: { "support-bot": { hard: false, limit: 5, period: "monthly" } },
};

const renderPage = () =>
  render(
    <HelmetProvider>
      <BudgetRBACSection />
    </HelmetProvider>,
    { theme: faTestTheme("light") },
  );

beforeEach(() => {
  state.config = { budgets: BUDGETS, org_sections_enforced: ["budgets"] };
  state.loading = false;
  state.canEdit = true;
  state.pending = false;
  state.remove = vi.fn();
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

async function openRemove(user) {
  renderPage();
  const list = screen.getByRole("list", { name: /budget levels/i });
  await user.click(
    within(list).getAllByRole("button", { name: /^actions for/i })[0],
  );
  await user.click(screen.getByRole("menuitem", { name: "Remove" }));
  return screen.findByRole("dialog");
}

describe("the remove budget confirm (D4)", () => {
  it("says the consequence in one sentence", async () => {
    const user = userEvent.setup();
    const dialog = await openRemove(user);
    const message = dialog.querySelector(".MuiDialogContentText-root");
    expect(message.textContent.trim()).toMatch(/^[^.]+\.$/);
  });

  it("keeps a red, enabled Remove budget while it closes after confirming", async () => {
    const user = userEvent.setup();
    const dialog = await openRemove(user);
    await user.click(
      within(dialog).getByRole("button", { name: "Remove budget" }),
    );
    expect(state.remove).toHaveBeenCalledTimes(1);
    expect(within(dialog).queryByText(/Processing/)).toBeNull();
    const confirm = within(dialog).getByRole("button", {
      name: "Remove budget",
      hidden: true,
    });
    expect(confirm).toBeEnabled();
    expect(
      within(dialog).getByRole("button", { name: "Cancel", hidden: true }),
    ).toBeEnabled();
  });
});

it("explains a refused removal beside the restored row", async () => {
  const user = userEvent.setup();
  const refusal = "You do not have permission to remove this limit.";
  state.remove.mockImplementation((_payload, { onError, onSettled }) => {
    onError({ statusCode: 403, code: "permission_denied", result: refusal });
    onSettled();
  });
  const dialog = await openRemove(user);
  await user.click(
    within(dialog).getByRole("button", { name: "Remove budget" }),
  );

  expect(
    await screen.findByRole("alert", { name: "Removal failed" }),
  ).toHaveTextContent(refusal);
  expect(screen.getByTestId("budget-row-org_limit")).toBeInTheDocument();
});
