// Round 5: Your models is stacked cards below 640 px, the provider filter
// shows no raw ids, and the header buttons are the 32 px size.
import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { endpoints } from "src/utils/axios";

import ModelsSection from "../ModelsSection";
import {
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const cards = vi.hoisted(() => ({ on: false }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default" }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../components/useCardLayout", () => ({
  default: () => cards.on,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid() {
    return <div data-testid="ag-grid" />;
  }),
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));

const gw = endpoints.gateway;
const responses = () =>
  demoResponses(endpoints, {
    [gw.managedModels]: {
      status: true,
      result: { available: false, enabled: false },
    },
    [gw.providers("default")]: {
      status: true,
      result: {
        providers: [
          {
            id: "north",
            display_name: "North team",
            models: ["shared-model"],
            pushed: true,
          },
        ],
      },
    },
    [gw.config("default")]: { status: true, result: { routing: {} } },
  });
const open = () => {
  api.get.mockImplementation(answerFrom(responses()));
  return renderModelsAt("/dashboard/gateway/models/your", <ModelsSection />);
};

beforeEach(() => {
  api.get.mockReset();
  cards.on = false;
});
afterEach(async () => {
  expect(await contractFailures(api)).toEqual([]);
});

describe("Your models, round 5", () => {
  it("renders a stacked card per model, not a grid, below 640 px", async () => {
    cards.on = true;
    open();
    const list = await screen.findByTestId("stacked-row-cards");
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    expect(within(list).getByText("shared-model")).toBeInTheDocument();
    expect(within(list).getByText("North team")).toBeInTheDocument();
  });

  it("keeps the grid on wide screens", async () => {
    open();
    expect(await screen.findByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-cards")).not.toBeInTheDocument();
  });

  it("lists providers by name only, without the raw id", async () => {
    open();
    await screen.findByTestId("ag-grid");
    await userEvent.click(screen.getByRole("combobox", { name: /Provider/ }));
    expect(
      await screen.findByRole("option", { name: "North team" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /\(north\)/ })).toBeNull();
  });

  it("header buttons use the 32 px medium size", async () => {
    open();
    await screen.findByTestId("ag-grid");
    const button = screen.getByRole("link", { name: "Providers" });
    expect(button.className).not.toMatch(/sizeSmall/);
  });
});
