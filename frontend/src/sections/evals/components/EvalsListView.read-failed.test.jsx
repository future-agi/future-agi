/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import EvalsListView from "./EvalsListView";

// A failed evaluations read is not an empty list: the page says it could not
// load them and offers Try again, instead of "No evaluations found".
const state = vi.hoisted(() => ({
  refetch: vi.fn(),
  list: {
    data: undefined,
    isLoading: false,
    isError: true,
    error: { statusCode: 500, message: "Request failed with status code 500" },
  },
}));
vi.mock("../hooks/useEvalsList", () => ({
  useEvalsList: () => ({ ...state.list, refetch: state.refetch }),
  useEvalsListCharts: () => ({ data: null, isLoading: false }),
  useBulkDeleteEvals: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQuery: () => ({ data: [] }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { develop: { eval: { getEvalNames: "/eval-names/" } } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, isLoading, emptyMessage }) => (
    <div data-testid="evals-table">
      {isLoading ? "loading" : data.length ? "rows" : emptyMessage}
    </div>
  ),
  DataTablePagination: () => <div data-testid="evals-pagination" />,
}));
vi.mock("src/components/filter", async (importOriginal) => ({
  ...(await importOriginal()),
  ObjectFilterPanel: () => null,
}));
vi.mock("./DisplayOptionsPopover", () => ({
  default: () => null,
  DEFAULT_COLUMN_ORDER: ["name"],
}));
vi.mock("src/sections/project/VolumeBarChart", () => ({ default: () => null }));
vi.mock("./ErrorRateSparkline", () => ({ default: () => null }));

beforeEach(() => {
  state.refetch.mockClear();
  localStorage.clear();
});
afterEach(cleanup);

describe("evaluations list when its read fails", () => {
  it("says it could not load the evaluations, not that there are none", () => {
    render(<EvalsListView />);
    expect(screen.getByText("Couldn't load evaluations")).toBeVisible();
    expect(screen.getByText("Try again in a moment.")).toBeVisible();
    expect(screen.queryByText("No evaluations found")).toBeNull();
    expect(screen.queryByTestId("evals-table")).toBeNull();
    expect(screen.queryByTestId("evals-pagination")).toBeNull();
    // No status code or raw message.
    expect(screen.getByRole("alert").textContent).not.toMatch(
      /500|status code/,
    );
  });

  it("Try again reads the list again", () => {
    render(<EvalsListView />);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(state.refetch).toHaveBeenCalledTimes(1);
  });
});
