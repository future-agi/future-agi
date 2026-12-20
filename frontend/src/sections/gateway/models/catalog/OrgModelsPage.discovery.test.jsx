import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";

import OrgModelsPage from "./OrgModelsPage";
import {
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const role = vi.hoisted(() => ({ canEdit: true }));
const context = vi.hoisted(() => ({
  gatewayId: "default",
  organizationId: "org-a",
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: context.organizationId }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: context.gatewayId }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => role,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(
    // eslint-disable-next-line react/prop-types
    { rowData = [], columnDefs = [] },
    ref,
  ) {
    return (
      <table ref={ref} aria-label="Your models">
        <tbody>
          {rowData.map((data) => (
            <tr key={data.id}>
              {columnDefs.map((column) => {
                const value = data[column.field];
                const Cell = column.cellRenderer;
                return (
                  <td key={column.colId || column.field}>
                    {Cell ? <Cell data={data} value={value} /> : value}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    );
  }),
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));

const gw = endpoints.gateway;
const PROVIDERS = [
  {
    id: "openai",
    display_name: "OpenAI",
    models: ["gpt-4o", "gpt-4o-mini"],
    pushed: true,
    models_discovered_at: "2026-12-18T10:15:00Z",
  },
];

const open = ({
  catalogOffered = false,
  providers = PROVIDERS,
  mode = "light",
} = {}) => {
  api.get.mockImplementation(
    answerFrom(
      demoResponses(endpoints, {
        [gw.providers("default")]: { status: true, result: { providers } },
        [gw.config("default")]: { status: true, result: { routing: {} } },
      }),
    ),
  );
  return renderModelsAt(
    "/dashboard/gateway/models/your",
    <OrgModelsPage catalogOffered={catalogOffered} />,
    { mode },
  );
};

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
  role.canEdit = true;
  context.gatewayId = "default";
  context.organizationId = "org-a";
});

afterEach(async () => {
  expect(await contractFailures(api)).toEqual([]);
  expect(api.post).not.toHaveBeenCalled();
});

describe("OrgModelsPage configured-model scope, discovery timestamp, and provider setup link", () => {
  it.each(["light", "dark"])(
    "labels configured model scope, shows last discovered time, and offers provider setup on unconfigured search (%s)",
    async (mode) => {
      open({ catalogOffered: true, mode });
      await screen.findByText("openai/gpt-4o");

      expect(screen.getByText("2 configured models")).toBeInTheDocument();
      const discovered = screen.getByTestId("org-models-last-discovered");
      expect(discovered).toHaveTextContent(/^Last discovered:/);

      const user = userEvent.setup();
      await user.type(
        screen.getByRole("textbox", { name: "Search your models" }),
        "acme-reasoning-v2",
      );

      expect(screen.getByText("0 of 2 configured models")).toBeInTheDocument();
      const guidance = screen.getByTestId("org-models-no-match-guidance");
      expect(guidance).toHaveTextContent(
        /acme-reasoning-v2.*not configured on your connected providers/i,
      );

      const providerLink = within(guidance).getByRole("link", {
        name: "Set up a provider",
      });
      expect(providerLink).toHaveAttribute(
        "href",
        paths.dashboard.gateway.providers,
      );

      const catalogLink = within(guidance).getByRole("link", {
        name: "Browse provider catalog",
      });
      expect(catalogLink).toHaveAttribute(
        "href",
        paths.dashboard.gateway.models,
      );
    },
  );

  it("shows View providers for read-only members and omits catalog link when catalog is not offered", async () => {
    role.canEdit = false;
    open({ catalogOffered: false });
    await screen.findByText("openai/gpt-4o");

    const user = userEvent.setup();
    await user.type(
      screen.getByRole("textbox", { name: "Search your models" }),
      "unconfigured-model",
    );

    const guidance = screen.getByTestId("org-models-no-match-guidance");
    expect(
      within(guidance).getByRole("link", { name: "View providers" }),
    ).toHaveAttribute("href", paths.dashboard.gateway.providers);
    expect(
      within(guidance).queryByRole("link", { name: "Browse provider catalog" }),
    ).toBeNull();
  });

  it("refreshes configured provider models via GET when clicking Refresh", async () => {
    open();
    await screen.findByText("openai/gpt-4o");
    const callsBefore = api.get.mock.calls.filter(
      ([url]) => url === gw.providers("default"),
    ).length;

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Refresh" }));

    const callsAfter = api.get.mock.calls.filter(
      ([url]) => url === gw.providers("default"),
    ).length;
    expect(callsAfter).toBeGreaterThan(callsBefore);
  });
});
