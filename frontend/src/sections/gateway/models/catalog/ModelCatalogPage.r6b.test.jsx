// Below 640 px each catalog card carries the access state as a pill and
// follows the Sort models choice.
import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { endpoints } from "src/utils/axios";

import {
  MANAGED_ON,
  answerFrom,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import ModelCatalogPage from "./ModelCatalogPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: { id: "default", baseUrl: "http://localhost:28490/v1" },
  }),
}));
vi.mock("../../components/useCardLayout", () => ({ default: () => true }));
vi.mock("src/components/status-badge", () => ({
  default: ({ label, status }) => (
    <span data-testid="status-pill" data-status={status}>
      {label}
    </span>
  ),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

beforeEach(() => {
  api.get.mockReset();
  api.get.mockImplementation(answerFrom(demoResponses(endpoints)));
});

const cardTitles = (list) =>
  within(list)
    .getAllByTestId("stacked-row-card")
    .map((card) => card.textContent);

describe("Models catalog cards on a phone", () => {
  it("shows each card's access as a status pill", async () => {
    renderModelsAt("/dashboard/gateway/models", <ModelCatalogPage />);
    const list = await screen.findByTestId(
      "stacked-row-cards",
      {},
      { timeout: 5000 },
    );
    const first = within(list).getAllByTestId("stacked-row-card")[0];
    expect(within(first).getByTestId("status-pill")).toBeInTheDocument();
  });

  it("never shows a Future AGI credits · off pill on hosted cards", async () => {
    api.get.mockImplementation(
      answerFrom(
        demoResponses(endpoints, {
          [endpoints.gateway.managedModels]: {
            status: true,
            result: { ...MANAGED_ON, enabled: false },
          },
        }),
      ),
    );
    renderModelsAt("/dashboard/gateway/models", <ModelCatalogPage />);
    const list = await screen.findByTestId(
      "stacked-row-cards",
      {},
      { timeout: 5000 },
    );
    const pills = within(list)
      .getAllByTestId("status-pill")
      .map((pill) => pill.textContent);
    expect(pills).toContain("Future AGI credits");
    expect(pills.some((pill) => /·\s*off/i.test(pill))).toBe(false);
  });

  it("orders the cards by the Sort models choice", async () => {
    const low = renderModelsAt(
      "/dashboard/gateway/models?sort=price_asc",
      <ModelCatalogPage />,
    );
    const asc = cardTitles(
      await screen.findByTestId("stacked-row-cards", {}, { timeout: 5000 }),
    );
    low.unmount();
    renderModelsAt(
      "/dashboard/gateway/models?sort=price_desc",
      <ModelCatalogPage />,
    );
    const desc = cardTitles(
      await screen.findByTestId("stacked-row-cards", {}, { timeout: 5000 }),
    );
    expect(asc.length).toBeGreaterThan(1);
    expect(desc[0]).not.toBe(asc[0]);
  });
});
