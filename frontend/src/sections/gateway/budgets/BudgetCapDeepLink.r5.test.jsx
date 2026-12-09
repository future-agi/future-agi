import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import BudgetCapDeepLink from "./BudgetCapDeepLink";

const mocks = vi.hoisted(() => ({
  canEdit: true,
  org: "org-a",
  orgName: "",
  read: vi.fn(),
  write: vi.fn(),
  refetch: vi.fn(),
  error: null,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: mocks.org,
    currentOrganizationName: mocks.orgName,
  }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: mocks.canEdit }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default" }),
}));
vi.mock("./hooks/useBudgetCapEditor", () => ({
  useBudgetCapEditor: (args) => {
    mocks.read(args);
    return {
      query: {
        data: {
          budgets: {
            enabled: true,
            policy_revision: 3,
            org_limit: { limit: 5, on_exceed: "block" },
          },
        },
        dataUpdatedAt: 1,
        refetch: mocks.refetch,
      },
      mutation: { mutate: mocks.write, error: mocks.error },
    };
  },
}));

function open(search = "level=org&id=current&org=org-a") {
  return renderWithRouter(<BudgetCapDeepLink />, {
    route: `/dashboard/gateway/budgets?${search}`,
  });
}

beforeEach(() => {
  mocks.canEdit = true;
  mocks.org = "org-a";
  mocks.orgName = "";
  mocks.error = null;
  vi.clearAllMocks();
});

describe("R5 raise cap dialog words", () => {
  it("never shows the organization id when its name has not loaded", async () => {
    open();
    await screen.findByLabelText("New limit (USD)");
    expect(screen.getByRole("dialog").textContent).not.toMatch(/org-a/);
    expect(
      screen.getByText("Organization: Current organization"),
    ).toBeInTheDocument();
  });

  it("shows no budget id, a formatted limit, a labelled period and sentence case Org config", async () => {
    open();
    await screen.findByLabelText("New limit (USD)");
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toMatch(/Budget ID/);
    expect(dialog.textContent).toMatch(/Current limit: \$5\.00/);
    expect(dialog.textContent).toMatch(/Period: Monthly/);
    expect(dialog.textContent).toMatch(/Org config > Budgets/);
    expect(dialog.textContent).not.toMatch(/Org Config/);
  });
});
