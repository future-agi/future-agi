// Guardrails rules below 640px: stacked cards instead of the grid.
import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import {
  DEMO_FEEDBACK_SUMMARY,
  DEMO_GUARDRAILS,
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  renderPage,
} from "../../__tests__/helpers";
import RulesView from "../RulesView";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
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
  if (url.endsWith("/gateways/gw-1/config/"))
    return Promise.resolve({
      data: { result: { guardrail_pipeline: { enabled: true } } },
    });
  if (url.includes("org-configs/active"))
    return Promise.resolve({
      data: { result: { guardrails: structuredClone(DEMO_GUARDRAILS) } },
    });
  if (url.includes("guardrail-rules"))
    return Promise.resolve({ data: { result: DEMO_RULE_STATS } });
  if (url.includes("guardrail-overview"))
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  if (url.includes("guardrail-feedback/summary"))
    return Promise.resolve({ data: { result: DEMO_FEEDBACK_SUMMARY } });
  return Promise.reject(new Error(`unexpected GET ${url}`));
}

describe("Guardrails rules, stacked cards below 640px", () => {
  beforeEach(() => {
    setNarrow(true);
    get.mockReset();
    get.mockImplementation(answer);
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it("shows one card per rule with its On switch, and keeps the filters", async () => {
    renderPage(<RulesView gatewayId="gw-1" />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    expect(cards.length).toBeGreaterThan(0);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(within(cards[0]).getAllByRole("checkbox").length).toBe(1);
    expect(
      screen.getByRole("textbox", { name: /search rules/i }),
    ).toBeVisible();
    expect(screen.getByRole("group", { name: "Status" })).toBeInTheDocument();
  });

  it("a tap on a card opens the rule drawer", async () => {
    renderPage(<RulesView gatewayId="gw-1" />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    fireEvent.click(within(cards[0]).getAllByText(/./)[0]);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("desktop keeps the grid", async () => {
    setNarrow(false);
    renderPage(<RulesView gatewayId="gw-1" />);
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
  });
});
