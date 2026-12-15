import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";

import ModelComparison from "../ModelComparison";
import CostAnalytics from "../CostAnalytics";
import ErrorAnalytics from "../ErrorAnalytics";
import { buildLogsDrilldown } from "../logsDrilldown";

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

const charts = vi.hoisted(() => ({ props: [] }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));

const mocks = vi.hoisted(() => ({
  models: vi.fn(),
  spend: vi.fn(),
  errors: vi.fn(),
}));
vi.mock("../hooks/useAnalyticsModels", () => ({
  useAnalyticsModels: (...args) => mocks.models(...args),
}));
vi.mock("../hooks/useAnalyticsCost", () => ({
  useAnalyticsCost: (...args) => mocks.spend(...args),
}));
vi.mock("../hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: (...args) => mocks.errors(...args),
}));

const REFUSED_LABEL = "Refused tool calls";
const START = "2026-11-09T01:00:00.000Z";
const END = "2026-11-09T02:00:00.000Z";
const GATEWAY_ID = "gw-1";

const originalMatchMedia = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }));
}

const searchParamsOf = (href) =>
  Object.fromEntries(new URL(href, "https://console.test").searchParams);

const bodyRows = () =>
  within(screen.getByTestId("ag-grid")).getAllByRole("row").slice(1);

const lastChart = (type) => charts.props.filter((p) => p.type === type).at(-1);

beforeEach(() => {
  charts.props = [];
  setNarrow(false);
  mocks.models.mockReset();
  mocks.spend.mockReset();
  mocks.errors.mockReset();

  mocks.models.mockReturnValue({
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    data: {
      group_by: "model",
      models: [
        {
          model: "gpt-4o",
          provider: "openai",
          billing_mode: null,
          request_count: 5,
          total_tokens: 500,
          total_cost: "0.004000",
          avg_cost_per_request: "0.000800",
          unpriced_requests: 0,
          avg_latency_ms: 210,
          p95_latency_ms: 400,
          error_rate: 20,
          cache_hit_rate: 0,
          tokens_per_second: 120,
        },
        {
          model: REFUSED_LABEL,
          provider: "mcp",
          billing_mode: null,
          request_count: 2,
          total_tokens: 0,
          total_cost: "0",
          avg_cost_per_request: "0",
          unpriced_requests: 0,
          avg_latency_ms: 3,
          p95_latency_ms: 3,
          error_rate: 100,
          cache_hit_rate: 0,
          tokens_per_second: 0,
        },
      ],
    },
  });

  mocks.errors.mockReturnValue({
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    data: {
      group_by: "model",
      total_requests: 7,
      total_errors: 3,
      overall_error_rate: 42.86,
      breakdown: [
        {
          name: REFUSED_LABEL,
          error_count: 2,
          percentage_of_errors: 66.67,
          error_rate: 28.57,
          last_seen: "2026-11-09T01:30:00.000Z",
          sample_error_message: "",
        },
        {
          name: "gpt-4o",
          error_count: 1,
          percentage_of_errors: 33.33,
          error_rate: 14.29,
          last_seen: "2026-11-09T01:20:00.000Z",
          sample_error_message: "upstream timeout",
        },
      ],
      error_timeseries: [],
    },
  });

  mocks.spend.mockReturnValue({
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    data: {
      group_by: "model",
      total_cost: "0.004000",
      unpriced_requests: 0,
      breakdown: [
        {
          name: "gpt-4o",
          total_cost: "0.004000",
          request_count: 5,
          unpriced_requests: 0,
        },
        {
          name: REFUSED_LABEL,
          total_cost: "0",
          request_count: 2,
          unpriced_requests: 0,
        },
      ],
    },
  });
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("Logs drilldown for refused tool calls", () => {
  it("maps the refused tool calls model label to the denied category filter", () => {
    const link = buildLogsDrilldown({
      start: START,
      end: END,
      gatewayId: GATEWAY_ID,
      dimensions: { model: REFUSED_LABEL },
    });

    expect(link.scoped).toBe(true);
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      error_category: "denied",
    });
  });

  it("keeps the error flag when drilling down from errors by model", () => {
    const link = buildLogsDrilldown({
      start: START,
      end: END,
      gatewayId: GATEWAY_ID,
      dimensions: { model: REFUSED_LABEL },
      isError: true,
    });

    expect(link.scoped).toBe(true);
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      is_error: "true",
      error_category: "denied",
    });
  });

  it("keeps the literal label for non-model dimensions", () => {
    const link = buildLogsDrilldown({
      start: START,
      end: END,
      gatewayId: GATEWAY_ID,
      dimensions: { application: REFUSED_LABEL },
    });

    expect(link.scoped).toBe(true);
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      application: REFUSED_LABEL,
    });
  });
});

describe("Analytics views render refused tool calls clearly", () => {
  it("shows Refused tool calls in model comparison and links to denied logs", () => {
    render(<ModelComparison start={START} end={END} gatewayId={GATEWAY_ID} />);

    const [, refusedRow] = bodyRows();
    expect(refusedRow).toHaveTextContent(REFUSED_LABEL);
    expect(refusedRow).toHaveTextContent("mcp");
    expect(refusedRow).not.toHaveTextContent("Unknown");

    const link = screen.getByRole("link", {
      name: `View requests for ${REFUSED_LABEL}`,
    });
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      error_category: "denied",
    });
  });

  it("filters model comparison rows when searching for refused tool calls", async () => {
    const user = userEvent.setup();
    render(<ModelComparison start={START} end={END} gatewayId={GATEWAY_ID} />);

    await user.type(
      screen.getByPlaceholderText("Filter by model or provider"),
      "refused",
    );

    expect(bodyRows()).toHaveLength(1);
    expect(bodyRows()[0]).toHaveTextContent(REFUSED_LABEL);
  });

  it("shows Refused tool calls on narrow model cards", () => {
    setNarrow(true);
    render(<ModelComparison start={START} end={END} gatewayId={GATEWAY_ID} />);

    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(within(cards[1]).getByText(REFUSED_LABEL)).toBeInTheDocument();
    const link = within(cards[1]).getByRole("link", {
      name: `View requests for ${REFUSED_LABEL}`,
    });
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      error_category: "denied",
    });
  });

  it("shows Refused tool calls in errors by model and links to denied logs", () => {
    render(
      <ErrorAnalytics
        start={START}
        end={END}
        granularity="hour"
        gatewayId={GATEWAY_ID}
        groupBy="model"
        onGroupByChange={vi.fn()}
      />,
    );

    expect(lastChart("bar").options.xaxis.categories).toEqual([
      REFUSED_LABEL,
      "gpt-4o",
    ]);
    expect(bodyRows()[0]).toHaveTextContent(REFUSED_LABEL);

    const link = screen.getByRole("link", {
      name: `View requests for ${REFUSED_LABEL}`,
    });
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      is_error: "true",
      error_category: "denied",
    });
  });

  it("shows Refused tool calls in spend by model and links to denied logs", () => {
    render(
      <CostAnalytics
        start={START}
        end={END}
        gatewayId={GATEWAY_ID}
        groupBy="model"
        onGroupByChange={vi.fn()}
      />,
    );

    expect(lastChart("bar").options.xaxis.categories).toEqual([
      "gpt-4o",
      REFUSED_LABEL,
    ]);
    expect(lastChart("donut").options.labels).toEqual(["gpt-4o"]);

    const link = screen.getByRole("link", {
      name: `View requests for ${REFUSED_LABEL}`,
    });
    expect(searchParamsOf(link.href)).toEqual({
      started_after: START,
      started_before: END,
      gateway_id: GATEWAY_ID,
      error_category: "denied",
    });
  });
});
