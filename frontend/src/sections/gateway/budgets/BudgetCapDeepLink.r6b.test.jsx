import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

describe("raise budget cap dialog header", () => {
  it("has a Close X at the top right that clears the link", async () => {
    const user = userEvent.setup();
    open();
    await screen.findByLabelText("New limit (USD)");
    const dialog = screen.getByRole("dialog");
    const close = within(dialog)
      .getAllByRole("button", { name: "Close" })
      .find((button) => !button.closest(".MuiDialogActions-root"));
    expect(close).toBeTruthy();
    await user.click(close);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("does not say no organization is selected while one is", async () => {
    open();
    await screen.findByLabelText("New limit (USD)");
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toMatch(/Not selected/);
    expect(dialog.textContent).not.toMatch(/org-a/);
    expect(dialog.textContent).toMatch(/Organization: Current organization/);
  });

  it("names the organization when its name is known", async () => {
    mocks.orgName = "Acme";
    open();
    await screen.findByLabelText("New limit (USD)");
    expect(screen.getByText("Organization: Acme")).toBeInTheDocument();
  });

  it("says Not selected only when no organization is selected", () => {
    mocks.org = null;
    open("level=org&id=current");
    expect(screen.getByText("Organization: Not selected")).toBeInTheDocument();
  });
});
