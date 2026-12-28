import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { paths } from "src/routes/paths";
import ErrorCellRenderer from "../ErrorCellRenderer";

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children, title }) => (
    <div
      data-testid="custom-tooltip"
      data-title={typeof title === "string" ? title : ""}
    >
      {children}
    </div>
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="iconify" />,
}));

const Place = () => <i data-testid="place">{useLocation().pathname}</i>;

const renderCell = (overrides = {}) => {
  const {
    valueReason = "",
    valueInfos = {},
    originOfColumn = "dataset",
    formattedValueReason = () => valueReason,
  } = overrides;

  const props = {
    originOfColumn,
    column: { colId: "eval_col" },
    colDef: { col: { id: "eval_col", originType: "evaluation" } },
    data: {
      rowId: "row-1",
      eval_col: {
        status: "error",
        value: valueInfos?.preserved_value ?? "",
        value_infos: valueInfos,
      },
    },
  };

  return render(
    <MemoryRouter>
      <ErrorCellRenderer
        valueReason={valueReason}
        formattedValueReason={formattedValueReason}
        props={props}
      />
      <Place />
    </MemoryRouter>,
  );
};

describe("ErrorCellRenderer", () => {
  it("displays the actual error reason instead of bare Error", () => {
    renderCell({
      valueReason: "Provider rate limit exceeded",
      valueInfos: { reason: "Provider rate limit exceeded" },
    });

    expect(screen.getByText("Provider rate limit exceeded")).toBeTruthy();
    expect(screen.queryByText(/^Error$/)).toBeNull();
  });

  it("displays both the preserved score and error reason after a failed re-run", () => {
    renderCell({
      valueReason: "Judge API key revoked",
      valueInfos: {
        preserved_value: "0.91",
        reason: "Judge API key revoked",
      },
    });

    expect(screen.getByText("0.91")).toBeTruthy();
    expect(screen.getByText("Judge API key revoked")).toBeTruthy();
    expect(screen.queryByText(/^Error$/)).toBeNull();
  });

  it("reads reason or error from JSON-stringified value_infos when valueReason prop is empty", () => {
    renderCell({
      valueReason: "",
      valueInfos: JSON.stringify({ error: "Upstream timeout after 30s" }),
    });

    expect(screen.getByText("Upstream timeout after 30s")).toBeTruthy();
    expect(screen.queryByText(/^Error$/)).toBeNull();
  });

  it("falls back to Error only when neither reason nor preserved score is present", () => {
    renderCell({
      valueReason: "",
      valueInfos: {},
    });

    expect(screen.getByText("Error")).toBeTruthy();
  });

  it.each([
    ["PAYMENT_REQUIRED", "Pay the invoice to continue"],
    ["BUDGET_PAUSED", "Increase budget to resume"],
  ])("leads from %s to the Billing page, not to the plans", (code, text) => {
    renderCell({ valueInfos: { error_code: code, reason: "Refused." } });
    expect(screen.getByText(text)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open billing" }));
    expect(screen.getByTestId("place")).toHaveTextContent(
      paths.dashboard.settings.billing,
    );
  });

  it("preserves usage-limit upgrade CTA rendering", () => {
    renderCell({
      valueReason: "Monthly evaluation quota reached.",
      valueInfos: {
        error_code: "USAGE_LIMIT_EXCEEDED",
        reason: "Monthly evaluation quota reached.",
      },
    });

    expect(screen.getByText("Upgrade for more usage")).toBeTruthy();
    expect(screen.getByText("Upgrade")).toBeTruthy();
  });

  it("offers the upgrade when a Developer plan's credits are used up", () => {
    // The value_infos the evaluation task stores for a refused usage check.
    const reason =
      "Developer plan allowance (0) and onboarding/wallet credits " +
      "($0.00 available) are exhausted for ai_credits. Add credits at " +
      "/dashboard/settings/billing#credits or upgrade to Team " +
      "($29/mo minimum) at " +
      "/dashboard/settings/billing?tab=plans&upgrade=team.";
    renderCell({
      valueReason: reason,
      valueInfos: {
        error_code: "DEVELOPER_CREDITS_EXHAUSTED",
        reason,
        dimension: "ai_credits",
        current_usage: 1000,
        limit: 0,
        upgrade_cta: {
          text: "Upgrade to Team for pay-as-you-go usage",
          plan: "team",
        },
      },
    });

    expect(screen.getByText("Upgrade for more usage")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Upgrade" })).toBeTruthy();
    // The reason, with its page paths, stays in the tooltip.
    expect(screen.queryByText(reason)).toBeNull();
  });
});
