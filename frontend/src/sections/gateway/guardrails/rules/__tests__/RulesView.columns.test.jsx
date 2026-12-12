import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import {
  DEMO_FEEDBACK_SUMMARY,
  DEMO_GUARDRAILS,
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  renderPage,
} from "../../__tests__/helpers";
import RulesView from "../RulesView";
import { ADMIN_LEVELS, expectEditable } from "../../../testing/adminOnly";

const { get, post, snack } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: snack }));
// Rule writes are Owner or Admin only (useGatewayAdmin); these cases act as
// an Admin unless they set another level.
let orgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

let guardrails;
let ruleStats;
let orgConfigFails;
let nodePipeline;

function answer(url) {
  if (url.endsWith("/gateways/gw-1/config/")) {
    return Promise.resolve({
      data: { result: { guardrail_pipeline: nodePipeline } },
    });
  }
  if (url.includes("org-configs/active")) {
    if (orgConfigFails) return Promise.reject(new Error("boom"));
    return Promise.resolve({ data: { result: { guardrails } } });
  }
  if (url.includes("guardrail-rules")) {
    return Promise.resolve({ data: { result: ruleStats } });
  }
  if (url.includes("guardrail-overview")) {
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  }
  if (url.includes("guardrail-feedback/summary")) {
    return Promise.resolve({ data: { result: DEMO_FEEDBACK_SUMMARY } });
  }
  return Promise.reject(new Error(`unexpected GET ${url}`));
}

const renderRules = () => renderPage(<RulesView gatewayId="gw-1" />);
const addChecks = () => screen.queryAllByRole("button", { name: "Add check" });

describe("Guardrails rules, G2", () => {
  beforeEach(() => {
    guardrails = structuredClone(DEMO_GUARDRAILS);
    ruleStats = structuredClone(DEMO_RULE_STATS);
    orgConfigFails = false;
    orgLevel = 8;
    nodePipeline = { enabled: true, fail_open: false, mode: "sequential" };
    get.mockReset();
    post.mockReset();
    snack.mockReset();
    get.mockImplementation(answer);
  });

  it("empty checks: exactly one Add check (filled, in the tile), no header duplicate", async () => {
    guardrails = { rules: [] };
    renderRules();
    expect(await screen.findByText("No guardrails")).toBeInTheDocument();
    expect(addChecks()).toHaveLength(1);
    expect(addChecks()[0]).toHaveClass("MuiButton-contained");
    expect(screen.queryByRole("textbox", { name: /search rules/i })).toBeNull();
  });

  it("empty checks and cannot create: no Add check anywhere", async () => {
    guardrails = { rules: [] };
    orgLevel = 3;
    renderRules();
    expect(await screen.findByText("No guardrails")).toBeInTheDocument();
    expect(addChecks()).toHaveLength(0);
  });

  it("non-empty: the header shows Add check once", async () => {
    renderRules();
    await screen.findByTestId("ag-grid");
    expect(addChecks()).toHaveLength(1);
  });

  it("the On/Off status filter is a SegmentedFilter, not a select", async () => {
    renderRules();
    await screen.findByTestId("ag-grid");
    const group = screen.getByRole("group", { name: "Status" });
    const all = within(group).getByRole("button", { name: "All rules" });
    expect(all).toHaveAttribute("aria-pressed", "true");
    const off = within(group).getByRole("button", { name: "Off" });
    fireEvent.click(off);
    expect(off).toHaveAttribute("aria-pressed", "true");
    expect(all).toHaveAttribute("aria-pressed", "false");
  });
});
