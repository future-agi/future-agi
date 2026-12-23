/* eslint-disable react/prop-types */
// useDatasetDetails is a background read: a failure (e.g. 405 from a backend
// without the GET) must not raise the app's global "Something went wrong"
// toast. Its callers report the failure themselves.
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { handleError } from "src/utils/queryErrorHandler";
import { useDatasetDetails } from "../useDatasetDetails";

const DATASET_ID = "66666666-6666-4666-8666-666666666666";

const fixture = vi.hoisted(() => ({ get: vi.fn(), snackbar: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => fixture.snackbar(...args),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: (...args) => fixture.get(...args) },
  };
});
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));

// The axios interceptor flattens a rejection to { ...data, statusCode }; dev
// wraps the 405 in its { status, result } envelope.
const methodNotAllowed = {
  statusCode: 405,
  status: false,
  result: 'Method "GET" not allowed.',
};

let client;

function wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  // Same global error handler the app installs in app.jsx.
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  fixture.get.mockReset();
  fixture.snackbar.mockReset();
});

afterEach(() => {
  client.clear();
});

describe("useDatasetDetails", () => {
  it("returns the dataset details from the result envelope", async () => {
    fixture.get.mockResolvedValue({
      data: {
        status: true,
        result: { id: DATASET_ID, name: "Tickets", description: "", tags: [] },
      },
    });

    const { result } = renderHook(() => useDatasetDetails(DATASET_ID), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.name).toBe("Tickets");
  });

  it("fails quietly on a 405, with no global error toast", async () => {
    fixture.get.mockRejectedValue(methodNotAllowed);

    const { result } = renderHook(() => useDatasetDetails(DATASET_ID), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(fixture.snackbar).not.toHaveBeenCalled();
  });

  it("does not fetch when disabled", () => {
    renderHook(() => useDatasetDetails(DATASET_ID, false), { wrapper });

    expect(fixture.get).not.toHaveBeenCalled();
  });

  // Control: the same failure on a read without the opt-out does toast, so
  // the quiet case above is the hook's doing, not the test setup's.
  it("the global handler still toasts a read without the opt-out", async () => {
    fixture.get.mockRejectedValue(methodNotAllowed);

    renderHook(
      () =>
        useQuery({
          queryKey: ["control", DATASET_ID],
          queryFn: () => fixture.get("/control/"),
          retry: false,
        }),
      { wrapper },
    );

    await waitFor(() => expect(fixture.snackbar).toHaveBeenCalled());
  });
});
