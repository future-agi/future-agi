import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import {
  DEMO_FEEDBACK_SUMMARY,
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  renderPage,
} from "../../__tests__/helpers";
import RulesView from "../RulesView";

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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

let guardrails;

function answer(url) {
  if (url.endsWith("/gateways/gw-1/config/")) {
    return Promise.resolve({
      data: {
        result: {
          guardrail_pipeline: {
            enabled: true,
            fail_open: false,
            mode: "sequential",
          },
        },
      },
    });
  }
  if (url.includes("org-configs/active")) {
    return Promise.resolve({ data: { result: { guardrails } } });
  }
  if (url.includes("guardrail-rules")) {
    return Promise.resolve({ data: { result: DEMO_RULE_STATS } });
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

describe("Guardrails rules while empty", () => {
  beforeEach(() => {
    guardrails = { rules: [] };
    get.mockReset();
    post.mockReset();
    snack.mockReset();
    get.mockImplementation(answer);
  });

  it("shows neither the strip of zeros nor the list header while empty", async () => {
    renderRules();
    expect(await screen.findByText("No guardrails")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Last 7 days" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Add check" })).toHaveLength(
      1,
    );
    expect(screen.queryByText(/Fail Open/)).toBeNull();
  });
});
