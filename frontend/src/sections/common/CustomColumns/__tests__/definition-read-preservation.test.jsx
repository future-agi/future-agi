import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CustomColumnDialog from "../CustomColumnDialog";
import useCustomColumns, { customColumnsKey } from "../useCustomColumns";

const h = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), toast: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get, put: h.put } };
});
vi.mock("src/sections/common/Collab/routeOffer", () => ({
  routeOffered: () => true,
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: h.toast }));

const URL = "/model-hub/datasets/dataset-a/result-columns/";
const KEPT = {
  id: "kept",
  name: "kept",
  kind: "path",
  path: "output.text",
  applies_to: "run",
  type: "text",
  created_by: "author",
  created_at: "saved-at",
};
const EDITED = {
  id: "edited",
  name: "elapsed",
  kind: "expression",
  expr: "latency_ms",
  applies_to: "run",
  type: "number",
  created_by: "author",
  created_at: "saved-at",
};
const VIEW = { runIds: ["run-a"], baselineId: "none" };
const LABELS = { "run-a": "Run A" };
const DEFS = [KEPT, EDITED];
const response = (columns) => ({ data: { status: true, result: { columns } } });
const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};
let client;
let stored;
let read;
let onClose;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const definitionCalls = () => h.get.mock.calls.filter(([url]) => url === URL);
const showDialog = (initial = EDITED) =>
  render(
    <CustomColumnDialog
      open
      onClose={onClose}
      datasetId="dataset-a"
      view={VIEW}
      runLabels={LABELS}
      initial={initial}
    />,
    { wrapper },
  );
const previewDone = async () => {
  await waitFor(() =>
    expect(
      within(screen.getByTestId("custom-column-preview")).getByText("12", {
        exact: true,
      }),
    ).toBeVisible(),
  );
};
const assertBlocked = () => {
  const save = screen.getByRole("button", { name: "Save column", exact: true });
  const remove = screen.getByRole("button", {
    name: "Remove column",
    exact: true,
  });
  expect(save).toBeDisabled();
  expect(remove).toBeDisabled();
  fireEvent.click(save);
  fireEvent.click(remove);
  expect(h.put.mock.calls).toEqual([]);
  expect(stored).toEqual(DEFS);
  expect(h.toast.mock.calls).toEqual([]);
  expect(onClose.mock.calls).toEqual([]);
};
const finish = async (action) => {
  const button = screen.getByRole("button", {
    name: `${action} column`,
    exact: true,
  });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  const expected =
    action === "Save"
      ? [
          KEPT,
          {
            ...EDITED,
            type: "text",
            created_by: null,
            created_at: null,
          },
        ]
      : [KEPT];
  await waitFor(() =>
    expect(h.put.mock.calls).toEqual([[URL, { columns: expected }]]),
  );
  expect(stored).toEqual(expected);
  expect(stored[0]).toEqual(KEPT);
  await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
};

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
      mutations: { retry: false },
    },
  });
  stored = DEFS;
  read = deferred();
  onClose = vi.fn();
  h.toast.mockReset();
  h.get.mockReset().mockImplementation((url) => {
    if (url === URL) return read.promise;
    if (url === `${URL}values/`)
      return Promise.resolve({
        data: {
          result: {
            example_ids: ["row-a"],
            row_orders: { "row-a": 1 },
            values: { "row-a": { "run-a": { draft: 12 } } },
            errors: {},
            cell_errors: {},
            columns: [{ type: "number" }],
          },
        },
      });
    throw new Error(`Unexpected GET ${url}`);
  });
  h.put.mockReset().mockImplementation(async (url, { columns }) => {
    expect(url).toBe(URL);
    stored = columns;
    return response(columns);
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

describe("saved definition reads", () => {
  it.each(["Save", "Remove"])(
    "preserves other definitions on %s after a delayed read",
    async (action) => {
      showDialog();
      await previewDone();
      assertBlocked();
      expect(screen.getByRole("status")).toHaveTextContent(
        "Loading saved columns…",
      );
      expect(definitionCalls()).toEqual([[URL]]);
      await act(async () => {
        read.resolve(response(stored));
      });
      await finish(action);
    },
  );

  it.each(["Save", "Remove"])(
    "preserves other definitions on %s after a failed read and retry",
    async (action) => {
      showDialog();
      await act(async () => {
        read.reject(new Error("Read unavailable"));
      });
      await previewDone();
      assertBlocked();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Could not load saved columns. Retry before saving or removing a column.",
      );
      read = deferred();
      fireEvent.click(
        screen.getByRole("button", { name: "Retry loading columns" }),
      );
      await waitFor(() => expect(definitionCalls()).toEqual([[URL], [URL]]));
      assertBlocked();
      await act(async () => {
        read.resolve(response(stored));
      });
      await finish(action);
    },
  );

  it("allows the first column only after an authoritative empty read", async () => {
    const initial = { name: "first", kind: "expression", expr: "latency_ms" };
    showDialog(initial);
    await previewDone();
    expect(screen.getByRole("button", { name: "Save column" })).toBeDisabled();
    await act(async () => {
      stored = [];
      read.resolve(response([]));
    });
    const save = screen.getByRole("button", { name: "Save column" });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() =>
      expect(h.put.mock.calls).toEqual([
        [
          URL,
          {
            columns: [
              {
                id: null,
                ...initial,
                applies_to: "run",
                type: "text",
                created_by: null,
                created_at: null,
              },
            ],
          },
        ],
      ]),
    );
  });

  it.each([undefined, null, {}])(
    "refuses an incomplete definition response (%s)",
    async (columns) => {
      showDialog();
      await act(async () => {
        read.resolve(response(columns));
      });
      await previewDone();
      assertBlocked();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Could not load saved columns.",
      );
    },
  );

  it("refuses a direct replacement while the read is pending or failed", async () => {
    const { result } = renderHook(() => useCustomColumns("dataset-a"), {
      wrapper,
    });
    await act(async () => {
      await expect(result.current.save([])).rejects.toThrow(
        "Load saved columns before saving or removing a column.",
      );
    });
    await act(async () => {
      read.reject(new Error("Read unavailable"));
    });
    await waitFor(() =>
      expect(result.current.error?.message).toBe("Read unavailable"),
    );
    await act(async () => {
      await expect(result.current.save([])).rejects.toThrow(
        "Load saved columns before saving or removing a column.",
      );
    });
    expect(h.put.mock.calls).toEqual([]);
    expect(stored).toEqual(DEFS);
  });

  it("blocks replacement when a cached definition refresh fails", async () => {
    client.setQueryData(customColumnsKey("dataset-a"), DEFS);
    const { result } = renderHook(() => useCustomColumns("dataset-a"), {
      wrapper,
    });
    expect(result.current.isReady).toBe(true);
    await act(async () => {
      read.resolve(response(DEFS));
      await result.current.retry();
    });
    read = deferred();
    let refresh;
    act(() => {
      refresh = result.current.retry();
    });
    await waitFor(() => expect(result.current.isReady).toBe(false));
    await act(async () => {
      read.reject(new Error("Refresh unavailable"));
      await refresh;
    });
    await waitFor(() =>
      expect(result.current.error?.message).toBe("Refresh unavailable"),
    );
    expect(result.current.columns).toEqual(DEFS);
    await act(async () => {
      await expect(result.current.save([])).rejects.toThrow(
        "Load saved columns before saving or removing a column.",
      );
    });
    expect(h.put.mock.calls).toEqual([]);
    expect(stored).toEqual(DEFS);
  });
});
