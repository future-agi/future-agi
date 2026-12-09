// Expression filters are served on the live backend and prototype alike.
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
} from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import {
  getDataGridFilters,
  getDataGridView,
  useDataGridUrlSync,
  useDataGridView,
  useDataGridViewStore,
} from "src/sections/develop-detail/DataTab/DataGrid/useDataGridView";
import ExpressionFilterButton from "../ExpressionFilterButton";
import { expressionColumnOffered } from "src/sections/develop-detail/AddColumn/Expression/expressionColumnModel";

const h = vi.hoisted(() => ({ request: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: h.request, post: h.request },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
/* eslint-disable react/prop-types */
vi.mock("../ExpressionFilterDialog", () => ({
  default: ({ open }) =>
    open ? <div role="dialog" aria-label="Filter by expression" /> : null,
}));
/* eslint-enable react/prop-types */

const EXPR = "len(question) > 3";
const hasExpression = (datasetId) =>
  getDataGridFilters(datasetId).some(
    (f) => f.column_id === "system:expression",
  );

// The grid's URL sync writes back against window.location, as the app's
// BrowserRouter keeps it. So the link is opened in the window's own history,
// under a BrowserRouter, with one split list for every render as the grid
// passes. A render loop fails the case instead of hanging the file.
const NO_SPLITS = [];
const MAX_RENDERS = 50;
const hydrateFrom = (datasetId, search) => {
  window.history.replaceState(
    {},
    "",
    `/dashboard/develop/${datasetId}${search}`,
  );
  let renders = 0;
  return renderHook(
    () => {
      renders += 1;
      if (renders > MAX_RENDERS)
        throw new Error(
          `The grid's URL sync rendered more than ${MAX_RENDERS} times`,
        );
      return useDataGridUrlSync(datasetId, NO_SPLITS);
    },
    {
      wrapper: ({ children }) => <BrowserRouter>{children}</BrowserRouter>,
    },
  );
};

let client;
beforeEach(() => {
  h.request.mockReset().mockResolvedValue({
    data: { result: { column_config: [], table: [], metadata: { total_rows: 0 } } },
  });
  useDataGridViewStore.setState({ views: {} });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setRealBackendForTests(null);
  window.history.replaceState({}, "", "/");
});

describe("the grid's Expression filter on this server", () => {
  it("opens the served expression filter and requests dataset hints", async () => {
    setRealBackendForTests(true);
    render(
      <QueryClientProvider client={client}>
        <ExpressionFilterButton datasetId="ds-expr-button" />
      </QueryClientProvider>,
    );

    const button = screen.getByRole("button", { name: "Expression filter" });
    expect(button).toBeVisible();
    expect(button).toHaveTextContent("Expression");
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(h.request).not.toHaveBeenCalled();

    fireEvent.click(button);
    expect(
      screen.queryByRole("dialog", { name: "Filter by expression" }),
    ).toBeInTheDocument();
    await waitFor(() => expect(h.request).toHaveBeenCalledTimes(1));
    expect(h.request).toHaveBeenCalledWith(
      expect.stringContaining("ds-expr-button/get-dataset-table/"),
      { params: { current_page_index: 0, page_size: 500, filters: "[]", sort: "[]" } },
    );
  });

  it("applies a link's expr= as the table filter", () => {
    setRealBackendForTests(true);
    hydrateFrom("ds-expr-link", `?tab=data&expr=${encodeURIComponent(EXPR)}`);

    expect(getDataGridView("ds-expr-link").expression).toBe(EXPR);
    expect(hasExpression("ds-expr-link")).toBe(true);
  });

  it("applies a filters= link's expression", () => {
    setRealBackendForTests(true);
    const list = [
      {
        column_id: "system:expression",
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: EXPR,
        },
      },
    ];
    hydrateFrom(
      "ds-expr-drill",
      `?tab=data&filters=${encodeURIComponent(JSON.stringify(list))}`,
    );

    expect(getDataGridView("ds-expr-drill").expression).toBe(EXPR);
    expect(hasExpression("ds-expr-drill")).toBe(true);
  });

  it("keeps the dialog expression and offers computed columns", () => {
    setRealBackendForTests(true);
    const { result } = renderHook(() => useDataGridView("ds-expr-set"));

    act(() => result.current.setExpression(EXPR));

    expect(getDataGridView("ds-expr-set").expression).toBe(EXPR);
    expect(getDataGridFilters("ds-expr-set")).toEqual([
      {
        column_id: "system:expression",
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: EXPR,
        },
      },
    ]);
    expect(expressionColumnOffered()).toBe(true);
    expect(expressionColumnOffered(false)).toBe(false);
  });
});

// Guards (green before and after): the prototype applies expressions.
describe("the grid's Expression filter in the prototype", () => {
  it("reads a link's expr= and filters by it", () => {
    setRealBackendForTests(false);
    hydrateFrom("ds-expr-proto", `?tab=data&expr=${encodeURIComponent(EXPR)}`);

    expect(getDataGridView("ds-expr-proto").expression).toBe(EXPR);
    expect(hasExpression("ds-expr-proto")).toBe(true);
  });

  it("keeps the button working", () => {
    setRealBackendForTests(false);
    render(
      <QueryClientProvider client={client}>
        <ExpressionFilterButton datasetId="ds-expr-proto-button" />
      </QueryClientProvider>,
    );

    const button = screen.getByRole("button", { name: "Expression filter" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(
      screen.getByRole("dialog", { name: "Filter by expression" }),
    ).toBeInTheDocument();
  });
});
