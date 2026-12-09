/* eslint-disable react/prop-types */
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";

// The Agents and Connected agents tabs show their own inline error panel, so
// a failed first read must raise one error surface, not a second toast.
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
  DataTable: () => <div data-testid="grid" />,
  DataTablePagination: () => <div data-testid="pager" />,
}));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: h.noop, isPending: false }),
  useDeleteGraphs: () => ({ mutate: h.noop, isPending: false }),
}));
vi.mock("src/sections/agent-playground/components/DeleteAgentsDialog", () => ({
  default: h.Null,
}));
vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => true,
}));
vi.mock("src/sections/agent-playground/store", () => ({
  useAgentPlaygroundStoreShallow: (sel) => sel({ setCurrentAgent: h.noop }),
  resetAgentListGridStore: h.noop,
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.toast(...args),
}));

const { handleError } = await import("src/utils/queryErrorHandler");
const { default: PlaygroundAgentsTab } = await import("../PlaygroundAgentsTab");
const { default: ConnectedAgentsView } = await import(
  "../connected/ConnectedAgentsView"
);

const failure = () =>
  Object.assign(new Error("Request failed with status code 500"), {
    // The API client rejects with the response body: the shape the global
    // handler turns into a toast.
    statusCode: 500,
    result: "Something went wrong",
    response: { status: 500, data: { detail: "boom" } },
  });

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
  ["agents tab", PlaygroundAgentsTab, "Couldn't load agents"],
  ["connected agents", ConnectedAgentsView, "Couldn't load connected agents"],
])("%s first read on a 500", (_name, Page, heading) => {
  it("shows one error surface and no second toast, also after Try again", async () => {
    h.get.mockRejectedValue(failure());
    mount(Page);
    expect(await screen.findByText(heading)).toBeVisible();
    expect(h.toast).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByText(heading)).toBeVisible();
    expect(h.toast).not.toHaveBeenCalled();
  });
});
