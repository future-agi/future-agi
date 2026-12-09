/* eslint-disable react/prop-types */
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";

// A list read the page shows as its own inline error raises no global toast.
const h = vi.hoisted(() => ({
  toast: vi.fn(),
  get: vi.fn(),
  Null: () => null,
  noop: () => {},
}));

vi.mock("src/utils/axios", () => ({
  default: { get: h.get, post: h.noop, delete: h.noop },
  endpoints: {
    agentDefinitions: { list: "/agent-definitions/" },
    scenarios: { list: "/scenarios/" },
    agentPlayground: { listGraphs: "/graphs/" },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
  Events: {},
  PropertyName: {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color", () => ({ default: h.Null }));
vi.mock("react-helmet-async", () => ({ Helmet: h.Null }));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, isLoading, emptyMessage }) => (
    <div data-testid="grid">
      {isLoading ? "loading" : data.length ? "rows" : emptyMessage}
    </div>
  ),
  DataTablePagination: () => <div data-testid="pager" />,
}));
vi.mock("src/components/data-table/DataTablePagination", () => ({
  default: () => <div data-testid="pager" />,
}));
vi.mock("src/components/agent-definitions/DeleteAgentDefinitionDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/DeleteScenarioDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/EditScenarioDialog", () => ({
  default: h.Null,
}));
vi.mock("src/components/scenarios/ScenariosActionMenu", () => ({
  default: h.Null,
}));
vi.mock("src/sections/agent-playground/components/DeleteAgentsDialog", () => ({
  default: h.Null,
}));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: h.noop, isPending: false }),
  useDeleteGraphs: () => ({ mutate: h.noop, isPending: false }),
}));
vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => true,
}));
vi.mock("src/sections/agent-playground/store", () => ({
  useAgentPlaygroundStoreShallow: (sel) => sel({ setCurrentAgent: h.noop }),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.toast(...args),
}));

const { handleError } = await import("src/utils/queryErrorHandler");
const { default: AgentDefinitions } = await import(
  "../agent-definitions/AgentDefinitions"
);
const { default: Scenarios } = await import("../scenarios/Scenarios");
const { default: AgentListView } = await import(
  "src/sections/agent-playground/AgentListView/AgentListView"
);

const failure = () =>
  Object.assign(new Error("Request failed with status code 500"), {
    // The API client rejects with the response body: the shape the global
    // handler turns into a toast.
    statusCode: 500,
    result: "Something went wrong",
    response: { status: 500, data: { detail: "boom" } },
  });

// The app's real QueryCache handler, so a read that is not marked handled
// toasts exactly as in the product.
const mount = (Page) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
    queryCache: new QueryCache({ onError: handleError }),
  });
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <Page />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  h.get.mockReset();
  h.toast.mockReset();
});
afterEach(cleanup);

describe.each([
  ["agents", AgentListView, "agents"],
  ["connected agents", AgentDefinitions, "agent definitions"],
  ["scenarios", Scenarios, "scenarios"],
])("%s list on a 500", (_name, Page, thing) => {
  it("shows its inline error and raises no toast", async () => {
    h.get.mockRejectedValue(failure());
    mount(Page);
    expect(await screen.findByText(`Couldn't load ${thing}`)).toBeVisible();
    expect(h.toast).not.toHaveBeenCalled();
  });
});
