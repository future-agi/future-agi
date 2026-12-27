/* eslint-disable react/prop-types */
import React from "react";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import ProviderList from "../ProviderList";
import {
  formatProviderTestError,
  summarizeProviderRowTestResult,
} from "../hooks/useTestProviderCredential";

// AG Grid keeps a drawn cell until its row or its columns change, or until the page
// asks for it. The shared stand-in draws every cell each time, so it could not show
// that a running test and its result were never drawn. This one keeps them.
const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", async () => {
  const { useEffect, useMemo, useState } = await import("react");
  return {
    AgGridReact: function KeepingGrid(props) {
      const { rowData, columnDefs, context, onGridReady } = props;
      grid.props = props;
      const [asked, setAsked] = useState(0);
      useEffect(() => {
        onGridReady?.({
          api: { refreshCells: () => setAsked((count) => count + 1) },
        });
        // eslint-disable-next-line react-hooks/exhaustive-deps
      }, []);
      return useMemo(
        () =>
          rowData.map((data) => (
            <div key={data.id}>
              {columnDefs
                .filter((column) => column.cellRenderer)
                .map(({ colId, cellRenderer: Cell }) => (
                  <Cell key={colId} data={data} context={context} />
                ))}
            </div>
          )),
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [rowData, columnDefs, asked],
      );
    },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("../ProviderDetailDrawer", () => ({
  default: ({ row }) => (row ? <div>details of {row.name}</div> : null),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post: vi.fn() } };
});

const ROWS = ["first", "second"].map((name) => ({
  id: name,
  name,
  displayName: name,
  baseUrl: "https://llm.example.com",
  apiFormat: "openai",
  models: [],
  status: "unhealthy",
  statusReason: "Most recent requests failed.",
  config: { id: `id-${name}` },
}));
const show = () =>
  render(<ProviderList rows={ROWS} loading={false} canWrite />);
const testButton = (name) =>
  screen.getByRole("button", { name: `Test provider ${name}` });

beforeEach(() => vi.clearAllMocks());

describe("Test on a row of the provider list", () => {
  it("shows that the test runs, takes no second press, and then shows the result", async () => {
    let answer;
    axios.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    show();
    await userEvent.click(testButton("first"));

    expect(testButton("first")).toBeDisabled();
    expect(testButton("first")).not.toHaveTextContent("Test");
    expect(testButton("second")).toHaveTextContent("Test");
    await userEvent.click(testButton("second"));
    expect(axios.post).toHaveBeenCalledTimes(1);
    // A disabled button takes no click, so the browser gives a second press to the
    // element around it. The row must not take that for its own and open Details.
    act(() =>
      grid.props.onRowClicked({
        data: ROWS[0],
        event: { target: testButton("first").parentElement },
      }),
    );
    expect(screen.queryByText("details of first")).toBeNull();

    await act(async () =>
      answer({ data: { result: { outcome: "connected", message: "" } } }),
    );
    expect(await screen.findByTestId("test-result-first")).toHaveTextContent(
      /^Connected · \d+ms$/,
    );
    expect(testButton("first")).toBeEnabled();
    expect(testButton("first")).toHaveTextContent("Test");
  });

  it("says over the limit when to try again, and nothing about the provider", async () => {
    // As src/utils/axios hands on a refusal: no `response`.
    axios.post.mockRejectedValue({
      statusCode: 429,
      detail: "Request was throttled. Expected available in 9 seconds.",
      retryAfterSeconds: 9,
    });
    show();
    await userEvent.click(testButton("first"));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "first: Too many connection tests in a minute. Try again in 9 seconds.",
        { variant: "warning" },
      ),
    );
    expect(screen.queryByTestId("test-result-first")).toBeNull();
    expect(testButton("first")).toBeEnabled();
  });
});

it("grows with its rows, so that no provider is hidden below the fourth", () => {
  show();
  expect(grid.props.domLayout).toBe("autoHeight");
  expect(screen.getByTestId("gateway-grid")).toHaveStyle({ height: "auto" });
});

it("still opens Details for a click on the row", () => {
  show();
  act(() =>
    grid.props.onRowClicked({
      data: ROWS[0],
      event: { target: document.body },
    }),
  );
  expect(screen.getByText("details of first")).toBeInTheDocument();
});

it("shows a long test in seconds", () => {
  expect(summarizeProviderRowTestResult({ outcome: "timeout" }, 15064)).toEqual(
    expect.objectContaining({ label: "Timed out · 15.1 s" }),
  );
  expect(summarizeProviderRowTestResult({ outcome: "connected" }, 49)).toEqual(
    expect.objectContaining({
      label: "Connected · 49ms",
      snackbar: "Connected (49ms)",
    }),
  );
});

describe("formatProviderTestError", () => {
  it.each([
    [
      { statusCode: 429, retryAfterSeconds: 1 },
      "Too many connection tests in a minute. Try again in 1 second.",
    ],
    [
      {
        statusCode: 429,
        detail: "Request was throttled. Expected available in 53 seconds.",
      },
      "Too many connection tests in a minute. Try again in 53 seconds.",
    ],
    [
      { statusCode: 429, detail: "Request was throttled." },
      "Request was throttled.",
    ],
    [
      { statusCode: 403, message: "Only an owner or admin can test." },
      "Only an owner or admin can test.",
    ],
    [
      { statusCode: 404, result: "Credential not found." },
      "Credential not found.",
    ],
    // No answer: the browser's own words help nobody.
    [
      { message: "timeout of 30000ms exceeded", transportCode: "ECONNABORTED" },
      "Could not test the connection.",
    ],
    [{ statusCode: 500, detail: { a: 1 } }, "Could not test the connection."],
    [undefined, "Could not test the connection."],
  ])("%j", (error, says) => {
    expect(formatProviderTestError(error)).toBe(says);
  });
});
