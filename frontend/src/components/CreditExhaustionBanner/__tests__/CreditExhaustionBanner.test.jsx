import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { CreditExhaustionBanner } from "../CreditExhaustionBanner";

const auth = vi.hoisted(() => ({ user: null }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true }),
}));

const REASON =
  'Code Evals: usage is paused, because the budget "Code checks" is reached. An owner or admin can raise it under Settings > Billing.';
const show = (error) =>
  render(
    <CreditExhaustionBanner
      error={{ result: REASON, ...error }}
      onUpgrade={vi.fn()}
      onDismiss={vi.fn()}
    />,
  );

describe("CreditExhaustionBanner", () => {
  beforeEach(() => {
    auth.user = { organization_role: "Owner" };
  });

  it("offers the budgets, not a higher plan, when a budget is reached", () => {
    show({ errorCode: "BUDGET_PAUSED" });

    expect(screen.getByText("Usage paused by budget")).toBeVisible();
    expect(screen.getByText(REASON)).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Manage budgets" }),
    ).toBeEnabled();
    expect(screen.queryByText("Upgrade your plan")).not.toBeInTheDocument();
  });

  it.each([null, { organization_role: "Member" }])(
    "shows no button that ends at a page the person may not open (%o)",
    (user) => {
      auth.user = user;
      show({ errorCode: "BUDGET_PAUSED" });

      expect(screen.getByText(REASON)).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Manage budgets" }),
      ).not.toBeInTheDocument();
    },
  );

  it("still offers a higher plan when the plan's own limit is reached", () => {
    auth.user = { organization_role: "Member" };
    show({ errorCode: "FREE_TIER_LIMIT" });

    expect(
      screen.getByRole("button", { name: "Upgrade your plan" }),
    ).toBeEnabled();
  });
});
