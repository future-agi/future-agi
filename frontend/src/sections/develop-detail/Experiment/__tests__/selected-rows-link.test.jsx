// New experiment on picked rows, after a reload: the drawer opens on those rows
// or not at all. It never opens on every row of the dataset instead.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ get: vi.fn(), snack: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: h.get, post: vi.fn(), put: vi.fn() },
  };
});
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: h.snack,
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetColumnConfig: () => [],
  useDatasetDerivedVariables: () => ({ data: {} }),
  useGetJsonColumnSchema: () => ({ data: {} }),
  useColumnInfo: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/hooks/useGetExperimentDetails", () => ({
  useGetExperimentDetails: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("../StepperForExperiment", () => ({ default: () => null }));
vi.mock(
  "../StepperComponentExperiment/ConfigureStepExperimentCreation",
  () => ({ default: () => null }),
);
vi.mock(
  "../StepperComponentExperiment/EvaluationStepExperimentCreation",
  () => ({ default: () => null }),
);
vi.mock("../StepperComponentExperiment/DataStep", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/ReviewStep", () => ({
  default: () => null,
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { runOnRowsTarget } from "src/sections/common/RunSources/runOnRows";
import { useRunExperimentStore } from "src/sections/develop-detail/states";
import { withExperimentRows } from "../../DataTab/Versions/experimentRowsUrl";
import RunExperiment from "../RunExperiment";

const DATASET = "0b5b7b9e-1111-4c8f-9a8e-0e2f8d1d2c3e";
const rowIds = (length) =>
  Array.from(
    { length },
    (_, n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
  );
const store = () => useRunExperimentStore.getState();

async function load(search) {
  window.history.replaceState(
    null,
    "",
    `/dashboard/develop/${DATASET}${search}`,
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <BrowserRouter>
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={<RunExperiment />}
          />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>,
  );
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  store().reset();
  h.get.mockImplementation((url) => {
    if (String(url).includes("/access/")) {
      return Promise.resolve({
        data: {
          me: {
            perms: {
              view: true,
              download: true,
              edit: true,
              run: true,
              manage: true,
            },
          },
        },
      });
    }
    return Promise.resolve({ data: { status: true, result: {} } });
  });
});
afterEach(() => {
  cleanup();
  store().reset();
  window.history.replaceState(null, "", "/");
});

const STAYS_CLOSED = [
  [
    "the selection bar",
    () => withExperimentRows("?tab=data&q=alpha", rowIds(600)),
    "?tab=data&q=alpha",
  ],
  [
    "a run-on-rows door",
    () =>
      runOnRowsTarget({
        datasetId: DATASET,
        rowIds: rowIds(60),
        source: "prompt",
        promptId: "p1",
        datasetVersionId: "v1",
      }).href.replace(/^[^?]*/, ""),
    "?tab=experiments",
  ],
];

describe("New experiment on more rows than the URL carries", () => {
  it.each(STAYS_CLOSED)(
    "opened from %s: a reload asks for the rows again",
    async (_door, search, left) => {
      await load(search());
      await waitFor(() => expect(h.snack).toHaveBeenCalled());
      expect(h.snack).toHaveBeenCalledExactlyOnceWith(
        "This link couldn't hold all the selected rows. Select them again to run an experiment on them.",
        { variant: "warning" },
      );
      expect(store().openRunExperiment).toBe(false);
      expect(store().prefill).toBeNull();
      expect(window.location.search).toBe(left);
    },
  );

  it("keeps the drawer on the rows its door handed over", async () => {
    const { href, prefill } = runOnRowsTarget({
      datasetId: DATASET,
      rowIds: rowIds(60),
    });
    store().initiateCreateMode({ prefill });
    await load(href.replace(/^[^?]*/, ""));
    expect(store().openRunExperiment).toBe(true);
    expect(store().prefill.row_ids).toEqual(rowIds(60));
    expect(h.snack).not.toHaveBeenCalled();
  });
});

it("opens on the rows the URL names", async () => {
  await load(withExperimentRows("?tab=data", rowIds(150)));
  expect(store().openRunExperiment).toBe(true);
  expect(store().prefill.row_ids).toEqual(rowIds(150));
  expect(h.snack).not.toHaveBeenCalled();
});

it("opens on every row when the link names none", async () => {
  await load("?tab=data&new_experiment=1");
  expect(store().openRunExperiment).toBe(true);
  expect(store().prefill.row_ids).toBeUndefined();
  expect(h.snack).not.toHaveBeenCalled();
});

it("refuses ?new_experiment=1 and strips URL params for a Viewer", async () => {
  window.history.replaceState(
    null,
    "",
    `/dashboard/develop/${DATASET}?tab=data&new_experiment=1`,
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <AuthContext.Provider value={{ authenticated: true, role: "Viewer" }}>
      <QueryClientProvider client={client}>
        <BrowserRouter>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<RunExperiment />}
            />
          </Routes>
        </BrowserRouter>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  await waitFor(() => expect(h.snack).toHaveBeenCalled());
  expect(store().openRunExperiment).toBe(false);
  expect(window.location.search).toBe("?tab=data");
});

it("fails closed on ?new_experiment=1 when dataset access is unavailable", async () => {
  h.get.mockImplementation((url) => {
    if (String(url).includes("/access/")) {
      return Promise.reject(new Error("Access check failed"));
    }
    return Promise.resolve({ data: { status: true, result: {} } });
  });
  await load("?tab=data&new_experiment=1");
  await waitFor(() => expect(h.snack).toHaveBeenCalled());
  expect(store().openRunExperiment).toBe(false);
  expect(window.location.search).toBe("?tab=data");
});

it("keeps ?new_experiment=1 blocked while dataset access is loading and opens only after permission resolves", async () => {
  let resolveAccess;
  const pendingAccess = new Promise((resolve) => {
    resolveAccess = resolve;
  });
  h.get.mockImplementation((url) => {
    if (String(url).includes("/access/")) {
      return pendingAccess;
    }
    return Promise.resolve({ data: { status: true, result: {} } });
  });

  await load("?tab=data&new_experiment=1");
  // While ACL is still loading: drawer MUST remain closed, URL intact, no false-denial snackbar.
  expect(store().openRunExperiment).toBe(false);
  expect(h.snack).not.toHaveBeenCalled();
  expect(window.location.search).toBe("?tab=data&new_experiment=1");

  // Once ACL resolves with run: true, create mode opens cleanly.
  await act(async () => {
    resolveAccess({
      data: {
        me: {
          perms: {
            view: true,
            download: true,
            edit: true,
            run: true,
            manage: false,
          },
        },
      },
    });
  });
  await waitFor(() => expect(store().openRunExperiment).toBe(true));
  expect(h.snack).not.toHaveBeenCalled();
});
