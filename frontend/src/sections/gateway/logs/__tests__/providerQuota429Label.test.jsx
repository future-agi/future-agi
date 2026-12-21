import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";
import RequestTable from "../RequestTable";
import { categoryOf, isRefused, refusalLabelOf } from "../enforcement";
import { errorSourceLabel } from "../errorSource";
import { statusOf } from "../logStatus";

// A provider's own quota 429 (error_type "insufficient_quota") that arrives
// with no error_category and no error_source
// must not read as a gateway "Budget exceeded" block in Logs. Only records
// that show the gateway refused the request read as a gateway budget block.

vi.mock("ag-grid-react", () => import("./fakeAgGrid"));

const { state } = vi.hoisted(() => ({
  state: { detail: {}, table: { data: undefined } },
}));

vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../hooks/useRequestLogs", () => ({
  default: () => ({
    data: state.table.data,
    isLoading: false,
    error: null,
    refetch: () => {},
  }),
}));

vi.mock("../../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const row = (id, over) => ({
  id,
  request_id: `req-${id}`,
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 429,
  is_error: true,
  error_message: "You exceeded your current quota",
  latency_ms: 4,
  input_tokens: 0,
  output_tokens: 0,
  total_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:02:00Z",
  metadata: {},
  attempts: [],
  ...over,
});

const UNATTRIBUTED_QUOTA = row("unattributed-null", {
  error_type: "insufficient_quota",
  error_code: null,
  error_category: null,
  error_source: null,
});

const UNATTRIBUTED_QUOTA_WITH_CODE = row("unattributed-code", {
  error_type: "insufficient_quota",
  error_code: "insufficient_quota",
  error_category: undefined,
  error_source: undefined,
});

const UNATTRIBUTED_QUOTA_EMPTY = row("unattributed-empty", {
  error_type: "insufficient_quota",
  error_code: "",
  error_category: "",
  error_source: "",
});

const PROVIDER_SOURCE_QUOTA = row("provider-source", {
  error_type: "insufficient_quota",
  error_code: null,
  error_category: null,
  error_source: "provider",
});

const PROVIDER_CATEGORY_QUOTA = row("provider-category", {
  error_type: "insufficient_quota",
  error_code: null,
  error_category: "provider",
  error_source: "provider",
});

const GATEWAY_SOURCE_QUOTA = row("gateway-source", {
  error_type: "insufficient_quota",
  error_code: null,
  error_category: null,
  error_source: "gateway",
  error_message: "Budget exceeded for org.",
});

const GATEWAY_CODE_NO_SOURCE = row("gateway-code", {
  error_type: "rate_limit_error",
  error_code: "org_budget_exceeded",
  error_category: null,
  error_source: null,
  error_message: "Budget exceeded for org.",
});

const GATEWAY_THROTTLED = row("gateway-throttled", {
  error_type: "rate_limit_error",
  error_code: "budget_throttled",
  error_category: "budget",
  error_source: "gateway",
  error_message: "Request refused by the throttle",
});

describe("provider quota 429 rows without gateway refusal evidence", () => {
  it.each([
    ["null category and null source", UNATTRIBUTED_QUOTA],
    [
      "missing category and source with insufficient_quota code",
      UNATTRIBUTED_QUOTA_WITH_CODE,
    ],
    ["empty category and empty source", UNATTRIBUTED_QUOTA_EMPTY],
  ])("keeps %s out of gateway budget refusals", (_name, log) => {
    expect(categoryOf(log)).not.toBe("budget");
    expect(isRefused(log)).toBe(false);
    expect(refusalLabelOf(log)).toBe("");
    expect(statusOf(log)).toMatchObject({
      tone: "warning",
      label: "429",
      code: "429",
      refusal: "",
    });
    expect(errorSourceLabel(log)).not.toContain("Budget exceeded");
  });

  it("names the provider when error_source is provider without a category", () => {
    expect(errorSourceLabel(PROVIDER_SOURCE_QUOTA)).toBe("Error from openai");
    expect(errorSourceLabel(UNATTRIBUTED_QUOTA)).toBe("");
  });

  it("keeps Provider error when error_category is provider", () => {
    expect(statusOf(PROVIDER_CATEGORY_QUOTA).refusal).toBe("");
    expect(refusalLabelOf(PROVIDER_CATEGORY_QUOTA)).toBe("Provider error");
    expect(errorSourceLabel(PROVIDER_CATEGORY_QUOTA)).toBe("Provider error");
  });
});

describe("gateway budget refusals keep their labels", () => {
  it("reads Budget exceeded when error_source is gateway on insufficient_quota", () => {
    expect(categoryOf(GATEWAY_SOURCE_QUOTA)).toBe("budget");
    expect(isRefused(GATEWAY_SOURCE_QUOTA)).toBe(true);
    expect(refusalLabelOf(GATEWAY_SOURCE_QUOTA)).toBe("Budget exceeded");
    expect(statusOf(GATEWAY_SOURCE_QUOTA).refusal).toBe("Budget exceeded");
    expect(errorSourceLabel(GATEWAY_SOURCE_QUOTA)).toBe("Budget exceeded");
  });

  it("reads Budget exceeded when a gateway budget code is present without a category", () => {
    expect(statusOf(GATEWAY_CODE_NO_SOURCE).refusal).toBe("Budget exceeded");
    expect(errorSourceLabel(GATEWAY_CODE_NO_SOURCE)).toBe("Budget exceeded");
  });

  it("reads Budget throttled for budget_throttled in the budget category", () => {
    expect(statusOf(GATEWAY_THROTTLED).refusal).toBe("Budget throttled");
    expect(errorSourceLabel(GATEWAY_THROTTLED)).toBe("Budget throttled");
  });
});

describe("Logs table and drawer for a provider quota 429", () => {
  beforeEach(() => {
    state.table.data = {
      results: [UNATTRIBUTED_QUOTA, PROVIDER_SOURCE_QUOTA],
      count: 2,
    };
  });

  it("renders 429 instead of Budget exceeded in the Status column", () => {
    render(
      <RequestTable
        filters={{}}
        setFilter={vi.fn()}
        setFilters={vi.fn()}
        onSelectLog={vi.fn()}
        onClearFilters={vi.fn()}
      />,
    );

    const grid = within(screen.getByTestId("ag-grid"));
    const headers = grid.getAllByRole("columnheader").map((h) => h.textContent);
    const statusIndex = headers.indexOf("Status");
    const rows = grid.getAllByRole("row").slice(1);

    expect(rows[0].querySelectorAll("td")[statusIndex]).toHaveTextContent(
      /^429$/,
    );
    expect(rows[1].querySelectorAll("td")[statusIndex]).toHaveTextContent(
      /^429$/,
    );
    expect(rows[0].textContent).not.toContain("Budget exceeded");
    expect(rows[1].textContent).not.toContain("Budget exceeded");
  });

  it("shows the provider message without Budget exceeded in the drawer when category and source are absent", () => {
    state.detail = UNATTRIBUTED_QUOTA;
    render(
      <RequestDetailDrawer
        open
        logId={UNATTRIBUTED_QUOTA.id}
        onClose={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("error-source")).not.toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      UNATTRIBUTED_QUOTA.error_message,
    );
    expect(document.body.textContent).not.toContain("Budget exceeded");
  });

  it("names the provider in the drawer when error_source is provider without a category", () => {
    state.detail = PROVIDER_SOURCE_QUOTA;
    render(
      <RequestDetailDrawer
        open
        logId={PROVIDER_SOURCE_QUOTA.id}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Error from openai$/,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      PROVIDER_SOURCE_QUOTA.error_message,
    );
    expect(document.body.textContent).not.toContain("Budget exceeded");
  });
});
