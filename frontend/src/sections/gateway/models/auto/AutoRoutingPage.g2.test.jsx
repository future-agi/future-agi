import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { endpoints } from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

import { AUTO_LOGS } from "../test-fixtures/autoLogs";
import {
  MANAGED_ON,
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import AutoRoutingPage from "./AutoRoutingPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// Saving auto routing is Owner or Admin only (useGatewayAdmin); these cases
// act as an Owner.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
// What the platform reports for the gateway, and whether this is a hosted
// deployment (GatewayContext's `hosted`): a hosted page calls auto at the
// gateway's own URL, a self-hosted one at the placeholder.
const gw = vi.hoisted(() => ({
  baseUrl: "http://localhost:28490/v1",
  hosted: false,
  deploymentModeConfirmed: true,
  retryDeploymentMode: vi.fn(),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: { id: "default", baseUrl: gw.baseUrl },
    hosted: gw.hosted,
    deploymentModeConfirmed: gw.deploymentModeConfirmed,
    retryDeploymentMode: gw.retryDeploymentMode,
  }),
}));
const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grid.props = props;
    return <div data-testid="ag-grid" />;
  }),
}));

const URL = "/dashboard/gateway/models/auto";

// R-LIT classified (UI copy): the note shown beside a request built on the
// placeholder when no confirmed public URL is known.
const NO_URL_NOTE =
  "The gateway's public URL isn't available from the console right now, so these requests use the placeholder https://YOUR_GATEWAY_URL/v1. Replace it with your gateway's address before you run them, or reload the page to try again.";

const responses = (overrides = {}) =>
  demoResponses(endpoints, {
    [endpoints.gateway.config("default")]: {
      status: true,
      result: { routing: { auto: { preference: "balanced" } } },
    },
    [endpoints.gateway.requestLogs]: AUTO_LOGS,
    ...overrides,
  });

const open = (r = responses()) => {
  api.get.mockImplementation(answerFrom(r));
  return renderModelsAt(URL, <AutoRoutingPage />);
};

// Every request the page sent must pass the API contract.
afterEach(async () => {
  expect(await contractFailures(api)).toEqual([]);
});

beforeEach(() => {
  api.get.mockReset();
  grid.props = null;
  gw.baseUrl = "http://localhost:28490/v1";
  gw.hosted = false;
  gw.deploymentModeConfirmed = true;
  gw.retryDeploymentMode.mockReset();
});

describe("auto routing page freshness (G2)", () => {
  it("reads the sample's load time as freshness (Updated N s ago) in a <time>, not an absolute event time", async () => {
    open();
    const note = await screen.findByText(/Bounded sample/);
    const time = await waitFor(() => {
      const t = note.querySelector("time");
      expect(t).not.toBeNull();
      return t;
    });
    expect(time.textContent).toMatch(/^Updated \d+ (s|min|h) ago$/);
    expect(time.getAttribute("title")).toMatch(/\d{4}/);
    expect(time.getAttribute("dateTime")).toMatch(/^\d{4}-\d{2}-\d{2}T/);
    expect(note.textContent).not.toMatch(/\d{2}, \d{4}/);
  });
});
