// Round 5: Recent decisions is stacked cards below 640 px, and the Candidates
// note shows no raw request id (it is behind Copy reference).
import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { endpoints } from "src/utils/axios";

import { AUTO_LOGS } from "../test-fixtures/autoLogs";
import {
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import AutoRoutingPage from "./AutoRoutingPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const cards = vi.hoisted(() => ({ on: false }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: { id: "default", baseUrl: "http://localhost:28490/v1" },
    hosted: false,
    deploymentModeConfirmed: true,
    retryDeploymentMode: () => {},
  }),
}));
vi.mock("../../components/useCardLayout", () => ({
  default: () => cards.on,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

const open = () => {
  api.get.mockImplementation(
    answerFrom(
      demoResponses(endpoints, {
        [endpoints.gateway.config("default")]: {
          status: true,
          result: { routing: { auto: { preference: "balanced" } } },
        },
        [endpoints.gateway.requestLogs]: AUTO_LOGS,
      }),
    ),
  );
  return renderModelsAt("/dashboard/gateway/models/auto", <AutoRoutingPage />);
};

beforeEach(() => {
  api.get.mockReset();
  cards.on = false;
});
afterEach(async () => {
  expect(await contractFailures(api)).toEqual([]);
});

describe("Auto routing, round 5", () => {
  it("renders decisions as stacked cards below 640 px", async () => {
    cards.on = true;
    open();
    const list = await screen.findByTestId("stacked-row-cards");
    expect(
      within(list).getAllByTestId("stacked-row-card").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("keeps the grid on wide screens", async () => {
    open();
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-cards")).not.toBeInTheDocument();
  });

  it("does not print the request id in the Candidates note", async () => {
    open();
    await screen.findByTestId("ag-grid");
    const id = AUTO_LOGS.results[0].request_id || AUTO_LOGS.results[0].id;
    expect(document.body.textContent).not.toMatch(/Request \S+ ·/);
    if (id) expect(document.body.textContent).not.toContain(`Request ${id}`);
    expect(
      screen.getByRole("button", { name: "Copy reference" }),
    ).toBeInTheDocument();
  });
});
