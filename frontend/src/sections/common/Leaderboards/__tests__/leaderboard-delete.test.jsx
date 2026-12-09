import React, { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import LeaderboardBoard from "../LeaderboardBoard";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  delete: vi.fn(),
  patch: vi.fn(),
  navigate: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    default: {
      ...real.default,
      get: http.get,
      delete: http.delete,
      patch: http.patch,
    },
  };
});
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => http.navigate,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const ID = "11111111-1111-4111-8111-111111111111";
const board = {
  definition: {
    id: ID,
    name: "Release",
    dataset_ids: [],
    columns: [{ key: "eval:quality", label: null }],
    run_filter: "",
    sort: { column: "eval:quality", dir: "desc" },
    updated_at: "2026-01-01T00:00:00Z",
  },
  datasets: [],
  columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
  rows: [],
  unranked: [],
  matched: 0,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 0,
  count: 0,
  next: null,
  snapshot: "a".repeat(64),
};
const detailUrl = endpoints.develop.w5.leaderboard(ID);
const detailReads = () =>
  http.get.mock.calls.filter(([url]) => url === detailUrl).length;

let client;
beforeEach(() => {
  vi.clearAllMocks();
  let deleted = false;
  http.get.mockImplementation((url) => {
    if (url === detailUrl)
      return deleted
        ? Promise.reject({
            status: false,
            result: "Leaderboard not found",
            statusCode: 404,
          })
        : Promise.resolve({ data: { status: true, result: board } });
    return Promise.resolve({
      data: { status: true, result: { datasets: [] } },
    });
  });
  http.delete.mockImplementation(() => {
    deleted = true;
    return Promise.resolve({ data: { status: true, result: { deleted: ID } } });
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

describe("deleting a leaderboard from its page", () => {
  it("goes back to the list without reading the deleted board again", async () => {
    const view = render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(LeaderboardBoard, { id: ID }),
      ),
    );
    await screen.findByTestId("leaderboard-board");
    expect(detailReads()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(http.navigate).toHaveBeenCalledWith(
        "/dashboard/develop/leaderboards",
      ),
    );
    expect(http.delete).toHaveBeenCalledTimes(1);
    expect(detailReads()).toBe(1);
    expect(
      screen.queryByText("Could not load this leaderboard"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("leaderboard-refresh-error"),
    ).not.toBeInTheDocument();
    view.unmount();
    expect(
      client.getQueryCache().find({
        queryKey: ["w5", "leaderboards", "one", ID],
        exact: true,
      }),
    ).toBeUndefined();
    expect(detailReads()).toBe(1);
  });

  it("asks with the shared confirm: an X, Cancel, and a line that it can't be undone", async () => {
    render(
      createElement(
        QueryClientProvider,
        { client },
        createElement(LeaderboardBoard, { id: ID }),
      ),
    );
    await screen.findByTestId("leaderboard-board");
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Delete “Release”?",
    });
    expect(dialog).toHaveTextContent(
      "The board and its link are removed. Runs, tags and datasets stay as they are.",
    );
    expect(dialog).toHaveTextContent("This can't be undone.");
    expect(dialog).not.toHaveTextContent("go away");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveClass(
      "MuiButton-outlined",
    );
    expect(within(dialog).getByRole("button", { name: "Delete" })).toHaveClass(
      "MuiButton-containedError",
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Close dialog" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(http.delete).not.toHaveBeenCalled();
  });
});
