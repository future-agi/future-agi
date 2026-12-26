// Below 640 px the catalog is stacked cards, never a sideways grid.
import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { endpoints } from "src/utils/axios";

import {
  answerFrom,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import ModelCatalogPage from "./ModelCatalogPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const cards = vi.hoisted(() => ({ on: true }));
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
vi.mock("../../components/useCardLayout", () => ({
  default: () => cards.on,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

beforeEach(() => {
  api.get.mockReset();
  cards.on = true;
  api.get.mockImplementation(answerFrom(demoResponses(endpoints)));
});

describe("Models catalog on a phone", () => {
  it("shows one card per model with a compare checkbox and no grid", async () => {
    renderModelsAt("/dashboard/gateway/models", <ModelCatalogPage />);
    const list = await screen.findByTestId("stacked-row-cards");
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    const first = within(list).getAllByTestId("stacked-row-card")[0];
    expect(
      within(first).getByRole("checkbox", { name: /^Compare / }),
    ).toBeInTheDocument();
  });

  it("the Your models header button is the 32 px size", async () => {
    cards.on = false;
    renderModelsAt("/dashboard/gateway/models", <ModelCatalogPage />);
    const link = await screen.findByRole("link", { name: "Your models" });
    expect(link.className).not.toMatch(/sizeSmall/);
  });
});
