import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import {
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  renderPage,
} from "./__tests__/helpers";
import GuardrailAnalyticsTab from "./GuardrailAnalyticsTab";
import FeedbackSummaryCard from "./FeedbackSummaryCard";

// Rule A9: below 640px a table is stacked cards, never an inner sideways
// scroll that hides columns.

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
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

function answer(url) {
  if (url.includes("guardrail-overview"))
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  if (url.includes("guardrail-rules"))
    return Promise.resolve({ data: { result: DEMO_RULE_STATS } });
  if (url.includes("guardrail-trends"))
    return Promise.resolve({
      data: { result: { granularity: "day", series: [] } },
    });
  if (url.includes("feedback"))
    return Promise.resolve({
      data: {
        result: [
          {
            check_name: "pii-detection",
            total_feedback: 4,
            correct_count: 2,
            false_positive_count: 1,
            false_negative_count: 1,
            unsure_count: 0,
          },
        ],
      },
    });
  return Promise.reject(new Error(`unexpected ${url}`));
}

beforeEach(() => {
  get.mockReset();
  get.mockImplementation(answer);
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Guardrails Analytics and Feedback on a phone (g24d)", () => {
  it("Rules by matches is a card per rule carrying every column", async () => {
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: "Rules by matches" });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByText("PII detection")).toBeInTheDocument();
    expect(card.getByText(/Blocked/)).toBeInTheDocument();
    expect(card.getByText(/Warned/)).toBeInTheDocument();
    expect(card.getByText(/55\.8%/)).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("Rules by matches keeps the grid on a desktop", async () => {
    setNarrow(false);
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
  });

  it("Feedback is a card per check carrying every column", async () => {
    renderPage(<FeedbackSummaryCard />);
    const list = await screen.findByRole("list", { name: "Feedback by check" });
    const card = within(within(list).getAllByRole("listitem")[0]);
    expect(card.getByText("PII detection")).toBeInTheDocument();
    expect(card.getByText(/Reviews/)).toBeInTheDocument();
    expect(card.getByText(/False positive/)).toBeInTheDocument();
    expect(card.getByText(/False negative/)).toBeInTheDocument();
    expect(card.getByText(/Accuracy/)).toBeInTheDocument();
    expect(card.getByText(/50%/)).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("Feedback keeps the grid on a desktop", async () => {
    setNarrow(false);
    renderPage(<FeedbackSummaryCard />);
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
  });
});
