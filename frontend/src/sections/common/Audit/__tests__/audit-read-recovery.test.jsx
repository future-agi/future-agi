// G2A-collab-03: failed audit reads must not masquerade as an empty history.
// Exercise the real query hook with a mocked transport; no backend is required.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fetchAllAudit,
  useAuditInfinite,
} from "src/api/develop/dataset-access";
import { AuditLogPanel } from "../AuditDrawer";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: { develop: { auditLog: "/model-hub/audit/" } },
}));
/* eslint-disable react/prop-types */
vi.mock("src/components/iconify", () => ({ default: () => null }));
/* eslint-enable react/prop-types */
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const EMPTY_MESSAGE = "Nothing matches these filters.";
const PERSON = { id: "u1", name: "Maya Chen" };
const GROUPS = [
  {
    key: "access",
    label: "Access",
    count: 1,
    actions: ["dataset.access_changed"],
  },
];
const ENTRY = {
  id: "audit-1",
  at: "2026-11-09T10:00:00.000Z",
  action: "dataset.access_changed",
  action_label: "changed access",
  actor: PERSON,
  scope: { kind: "dataset", id: "d1", name: "Golden set" },
  diff: [],
};
const page = (entries = []) => ({
  data: {
    entries,
    total: entries.length,
    groups: GROUPS,
    actors: [PERSON],
    next_cursor: null,
  },
});
const readError = (status) =>
  Object.assign(new Error("Audit read failed"), { response: { status } });

let client;
beforeEach(() => {
  get.mockReset();
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false },
    },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

function renderPanel({ enabled = true, scope = "dataset:d1" } = {}) {
  return render(
    <QueryClientProvider client={client}>
      <AuditLogPanel scope={scope} title="Golden set" enabled={enabled} />
    </QueryClientProvider>,
  );
}

async function chooseFilter(label, option) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
  fireEvent.click(await screen.findByRole("option", { name: option }));
  await waitFor(() =>
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument(),
  );
}

describe("the workspace an audit read names", () => {
  // The server answers for the workspace in X-Workspace-Id only
  // (model_hub/views/dataset_audit.py), and the tab's own header names the
  // current workspace, which may be another one. The panel shows a missing
  // license itself, so the API client's toast stays off.
  const inWorkspace = {
    headers: { "X-Workspace-Id": "ws-2" },
    upgradeRefusalHandled: true,
  };

  it("is the audited workspace, on every page", async () => {
    get
      .mockResolvedValueOnce({
        data: { ...page([ENTRY]).data, total: 2, next_cursor: "more" },
      })
      .mockResolvedValueOnce(page([{ ...ENTRY, id: "audit-2" }]));
    const { result } = renderHook(
      () => useAuditInfinite({ scope: "workspace:ws-2" }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    await act(async () => {
      await result.current.fetchNextPage();
    });
    expect(get.mock.calls).toEqual([
      [
        "/model-hub/audit/",
        { params: { scope: "workspace:ws-2" }, ...inWorkspace },
      ],
      [
        "/model-hub/audit/",
        {
          params: { scope: "workspace:ws-2", cursor: "more" },
          ...inWorkspace,
        },
      ],
    ]);
  });

  it("is the audited workspace in the panel and in its export", async () => {
    get.mockResolvedValue(page([ENTRY]));
    renderPanel({ scope: "workspace:ws-2" });
    await screen.findByTestId("audit-entry");
    expect(get.mock.calls[0]).toEqual([
      "/model-hub/audit/",
      {
        params: { scope: "workspace:ws-2", since: expect.any(String) },
        ...inWorkspace,
      },
    ]);

    get.mockClear();
    await fetchAllAudit({ scope: "workspace:ws-2" });
    expect(get).toHaveBeenCalledExactlyOnceWith("/model-hub/audit/", {
      params: { scope: "workspace:ws-2", page_size: 100 },
      ...inWorkspace,
    });
  });
});

describe("audit read recovery", () => {
  it.each([403, 404, 503])(
    "shows an error for an initial HTTP %s and retries the same request",
    async (status) => {
      get
        .mockRejectedValueOnce(readError(status))
        .mockResolvedValueOnce(page([ENTRY]));
      renderPanel();

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't load the audit log.",
      );
      expect(screen.getByTestId("audit-drawer")).toBeVisible();
      expect(screen.getByRole("combobox", { name: "Action" })).toBeVisible();
      expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
      expect(screen.getByTestId("audit-export-csv")).toBeDisabled();
      const originalRequest = get.mock.calls[0];
      expect(originalRequest).toEqual([
        "/model-hub/audit/",
        { params: { scope: "dataset:d1", since: expect.any(String) } },
      ]);

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));

      expect(await screen.findByTestId("audit-entry")).toHaveTextContent(
        "Maya Chen changed access",
      );
      expect(get).toHaveBeenCalledTimes(2);
      expect(get.mock.calls[1]).toEqual(originalRequest);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
    },
  );

  it("preserves the scope, action, person and period when retrying a filtered read", async () => {
    get.mockResolvedValue(page([ENTRY]));
    renderPanel();
    await screen.findByTestId("audit-entry");
    const defaultSince = get.mock.calls[0][1].params.since;

    await chooseFilter("Action", "Access (1)");
    await screen.findByTestId("audit-entry");
    await chooseFilter("Person", PERSON.name);
    await screen.findByTestId("audit-entry");

    get.mockRejectedValueOnce(readError(503));
    await chooseFilter("Period", "Last 7 days");
    await screen.findByRole("alert");
    expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
    const callsBeforeRetry = get.mock.calls.length;
    const failedRequest = get.mock.calls[callsBeforeRetry - 1];
    expect(failedRequest).toEqual([
      "/model-hub/audit/",
      {
        params: {
          scope: "dataset:d1",
          action: "dataset.access_changed",
          actor: "u1",
          since: new Date(
            Date.parse(defaultSince) + 23 * 24 * 60 * 60 * 1000,
          ).toISOString(),
        },
      },
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByTestId("audit-entry");

    expect(get).toHaveBeenCalledTimes(callsBeforeRetry + 1);
    expect(get.mock.calls[callsBeforeRetry]).toEqual(failedRequest);
    expect(screen.getByRole("combobox", { name: "Action" })).toHaveTextContent(
      "Access (1)",
    );
    expect(screen.getByRole("combobox", { name: "Person" })).toHaveTextContent(
      PERSON.name,
    );
    expect(screen.getByRole("combobox", { name: "Period" })).toHaveTextContent(
      "Last 7 days",
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps the legitimate empty state for a successful zero-entry response", async () => {
    get.mockResolvedValueOnce(page());
    renderPanel();

    expect(await screen.findByText(EMPTY_MESSAGE)).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("audit-entry")).not.toBeInTheDocument();
  });

  it.each([
    ["empty", []],
    ["populated", [ENTRY]],
  ])("reports a failed refresh of a cached %s history", async (_label, entries) => {
    get.mockResolvedValueOnce(page(entries));
    renderPanel();
    if (entries.length) await screen.findByTestId("audit-entry");
    else await screen.findByText(EMPTY_MESSAGE);

    get.mockRejectedValueOnce(readError(503));
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["audit"] });
    });

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load the audit log.",
    );
    expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    if (entries.length) {
      expect(screen.getByTestId("audit-entry")).toHaveTextContent(
        "Maya Chen changed access",
      );
    }
  });

  it("does not claim an empty history while the initial read is pending", async () => {
    let resolveRead;
    get.mockImplementationOnce(
      () => new Promise((resolve) => { resolveRead = resolve; }),
    );
    renderPanel();

    expect(screen.getByRole("status")).toHaveTextContent("Loading audit log");
    expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
    await act(async () => { resolveRead(page()); });
    expect(await screen.findByText(EMPTY_MESSAGE)).toBeVisible();
  });

  it("does not claim an empty history when the query has not been enabled", () => {
    renderPanel({ enabled: false });

    expect(get).not.toHaveBeenCalled();
    expect(screen.queryByText(EMPTY_MESSAGE)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([403, 404])(
    "clears cached entries, hides actor facets, and disables export when a refresh returns HTTP %s (OME-1855)",
    async (status) => {
      get.mockResolvedValueOnce(page([ENTRY]));
      renderPanel();
      expect(await screen.findByTestId("audit-entry")).toHaveTextContent(
        "Maya Chen changed access",
      );
      expect(screen.getByTestId("audit-export-csv")).toBeEnabled();

      get.mockRejectedValueOnce(readError(status));
      await act(async () => {
        await client.invalidateQueries({ queryKey: ["audit"] });
      });

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't load the audit log.",
      );
      expect(screen.queryByTestId("audit-entry")).not.toBeInTheDocument();
      expect(screen.getByTestId("audit-export-csv")).toBeDisabled();
      fireEvent.mouseDown(screen.getByRole("combobox", { name: "Person" }));
      expect(
        screen.queryByRole("option", { name: PERSON.name }),
      ).not.toBeInTheDocument();
    },
  );
});
