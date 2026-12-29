// OME-1855: with no access or audit route in the build, the access UI says
// "unavailable" and sends nothing. Each zero-call case is paired with the
// configured case so a silent render can't pass for "no request".
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  endpoints: { develop: {} },
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => h.get(...args),
    put: (...args) => h.put(...args),
    post: (...args) => h.post(...args),
  },
  get endpoints() {
    return h.endpoints;
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: () => ({
    data: [],
    isLoading: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  }),
}));

const { default: AccessSection } = await import("../AccessSection");
const { default: AccessDeniedNote } = await import("../AccessDeniedNote");
const { default: useDatasetAccess } = await import("../useDatasetAccess");
const { ACCESS_UNAVAILABLE_REASON } = await import("../accessModel");
const { default: AuditDrawer } = await import(
  "src/sections/common/Audit/AuditDrawer"
);

const DENIAL = {
  dataset_id: "ds-1",
  missing_permission: "view",
  ask: [{ id: "u-asha", name: "Asha Rao" }],
};

let client;
const wrap = (ui) =>
  render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
const settle = () => new Promise((r) => setTimeout(r, 20));
const noRequests = () => {
  expect(h.get).not.toHaveBeenCalled();
  expect(h.put).not.toHaveBeenCalled();
  expect(h.post).not.toHaveBeenCalled();
};

beforeEach(() => {
  h.get.mockReset();
  h.put.mockReset();
  h.post.mockReset();
  h.endpoints = { develop: {} };
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("access UI with no access route (OME-1855)", () => {
  it("Access section shows the unavailable state and sends nothing", async () => {
    wrap(<AccessSection datasetId="ds-1" />);

    expect(
      await screen.findByTestId("access-section-unavailable"),
    ).toHaveTextContent(/unavailable/i);
    expect(screen.queryByTestId("dataset-access-section")).toBeNull();
    await settle();
    noRequests();
  });

  it("a disabled action gives the unavailable reason, not a blank one", () => {
    const { result } = renderHook(() => useDatasetAccess("ds-1"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });

    expect(result.current.status).toBe("unavailable");
    expect(result.current.can.download).toBe(false);
    expect(result.current.reason("download")).toBe(ACCESS_UNAVAILABLE_REASON);
    expect(result.current.reason("run")).toBe(ACCESS_UNAVAILABLE_REASON);
    noRequests();
  });

  it("opening the audit drawer says the log is unavailable and reads nothing", async () => {
    wrap(<AuditDrawer open scope="dataset:ds-1" title="Golden set" />);

    expect(await screen.findByTestId("audit-unavailable")).toHaveTextContent(
      /audit log unavailable/i,
    );
    expect(screen.getByTestId("audit-export-csv")).toBeDisabled();
    expect(screen.queryByText("Nothing matches these filters.")).toBeNull();
    await settle();
    noRequests();
  });

  it("with the audit route configured, opening the drawer reads it once", async () => {
    h.endpoints = { develop: { auditLog: "/model-hub/audit/" } };
    h.get.mockResolvedValue({
      data: {
        entries: [],
        total: 0,
        groups: [],
        actors: [],
        next_cursor: null,
      },
    });
    wrap(<AuditDrawer open scope="dataset:ds-1" title="Golden set" />);

    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(1));
    expect(h.get.mock.calls[0][0]).toBe("/model-hub/audit/");
    expect(screen.queryByTestId("audit-unavailable")).toBeNull();
  });

  it("Request access sends nothing and says it couldn't be sent", async () => {
    wrap(<AccessDeniedNote denial={DENIAL} />);

    fireEvent.click(
      screen.getByRole("button", { name: "Request view access" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't send the request.",
    );
    await settle();
    noRequests();
  });

  it("with the access route configured, Request access posts once", async () => {
    h.endpoints = {
      develop: { datasetAccess: (id) => `/model-hub/datasets/${id}/access/` },
    };
    h.post.mockResolvedValue({ data: { requested: "view" } });
    wrap(<AccessDeniedNote denial={DENIAL} />);

    fireEvent.click(
      screen.getByRole("button", { name: "Request view access" }),
    );

    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post).toHaveBeenCalledWith("/model-hub/datasets/ds-1/access/", {
      request: "view",
    });
  });
});
