import React, { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor as hookWait } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardsList from "../LeaderboardsList";
import { leaderLine } from "../leaderboardModel";

const h = vi.hoisted(() => ({ list: {}, leader: vi.fn(), get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: (...args) => h.leader(...args),
  useBoardDatasets: () => ({ data: [] }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const answer = {
  key: "eval:answer_correctness",
  name: "Answer correctness",
  output_type: "pass_fail",
  higher_is_better: true,
};
const readOf = (row) => ({
  leader: row,
  columns: [answer],
  definition: { sort: { column: answer.key, dir: "desc" } },
});
const mk = (i, patch = {}) => ({
  id: `b${i}`,
  name: `Board ${i}`,
  datasets: [{ id: "d", name: "Support" }],
  columns: [{ key: answer.key, label: null }],
  sort: { column: answer.key, dir: "desc" },
  row_count: i,
  created_by: "Ada Lovelace",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  unavailable_dataset_count: 0,
  read_error: null,
  ...patch,
});

beforeEach(() => {
  vi.clearAllMocks();
  h.list = { data: [mk(1), mk(2)], isLoading: false };
  h.leader.mockReturnValue({
    isLoading: false,
    data: readOf({
      name: "gpt-4o · concise-v2",
      values: { [answer.key]: 0.95 },
    }),
  });
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe("list rows show value at a glance", () => {
  it("shows the leader with its formatted score and the eval name", () => {
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(
      within(row).getByText("gpt-4o · concise-v2 · 95.0% Answer correctness"),
    ).toBeInTheDocument();
  });

  it("shows eval chips, dataset chips, updated time and the creator", () => {
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(within(row).getByText("Answer correctness")).toBeInTheDocument();
    expect(within(row).getByText("Support")).toBeInTheDocument();
    expect(within(row).getByText(/^Updated .* ago$/)).toBeInTheDocument();
    expect(
      within(row).getByText("Created by Ada Lovelace"),
    ).toBeInTheDocument();
  });

  it("falls back to the created time when there is no update time", () => {
    h.list = {
      data: [mk(1, { updated_at: null })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(screen.getByText(/^Updated .* ago$/)).toBeInTheDocument();
  });

  it("gives each row its own skeleton while its leader loads", () => {
    h.leader.mockReturnValueOnce({ isLoading: true }).mockReturnValue({
      isLoading: false,
      data: readOf(null),
    });
    render(<LeaderboardsList />);
    expect(
      screen.getAllByTestId("leaderboards-list-leader-skeleton"),
    ).toHaveLength(1);
    expect(screen.getByText("No ranked runs yet")).toBeInTheDocument();
  });

  it("says Leader unavailable with Retry when a row's read fails", () => {
    const refetch = vi.fn();
    h.leader.mockReturnValue({ isError: true, refetch });
    render(<LeaderboardsList />);
    const cells = screen.getAllByTestId("leaderboards-list-leader");
    expect(cells.map((c) => c.textContent)).toEqual([
      "Leader unavailableRetry",
      "Leader unavailableRetry",
    ]);
    fireEvent.click(within(cells[0]).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("does not read a board that has a read error", () => {
    h.list = {
      data: [mk(1, { read_error: "Not readable" })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(h.leader).toHaveBeenCalledWith("b1", false);
  });

  it("reads leaders only for the rows on screen, 20 at a time", () => {
    h.list = {
      data: Array.from({ length: 25 }, (_, i) => mk(i + 1)),
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(screen.getAllByTestId("leaderboards-list-row")).toHaveLength(20);
    const ids = new Set(h.leader.mock.calls.map((c) => c[0]));
    expect(ids.size).toBe(20);
    expect(ids.has("b25")).toBe(false);
    fireEvent.click(screen.getByTestId("leaderboards-list-more"));
    expect(screen.getAllByTestId("leaderboards-list-row")).toHaveLength(25);
  });

  it("keeps the unavailable chip", () => {
    h.list = {
      data: [mk(1, { unavailable_dataset_count: 1 })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(screen.getByText("1 dataset you can't open")).toBeInTheDocument();
  });
});

describe("search and footer", () => {
  it("counts the leaderboards in a footer", () => {
    render(<LeaderboardsList />);
    expect(screen.getByTestId("leaderboards-list-count")).toHaveTextContent(
      "2 leaderboards",
    );
  });

  it("filters by name and says how many match", () => {
    render(<LeaderboardsList />);
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search leaderboards" }),
      { target: { value: "board 2" } },
    );
    expect(screen.getAllByTestId("leaderboards-list-row")).toHaveLength(1);
    expect(screen.getByTestId("leaderboards-list-count")).toHaveTextContent(
      '1 leaderboard match "board 2"',
    );
  });

  it("says so when nothing matches", () => {
    render(<LeaderboardsList />);
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search leaderboards" }),
      { target: { value: "zzz" } },
    );
    expect(
      screen.getByTestId("leaderboards-list-no-match"),
    ).toBeInTheDocument();
  });
});

describe("phone", () => {
  it("lists cards instead of a table below 640px", () => {
    window.matchMedia = (query) => ({
      matches: query.includes("max-width:639"),
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    });
    render(<LeaderboardsList />);
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getAllByTestId("leaderboards-list-row")).toHaveLength(2);
  });
});

describe("leaderLine", () => {
  it("formats by the column the server returned", () => {
    expect(
      leaderLine(readOf({ name: "a", values: { [answer.key]: 0.5 } })),
    ).toBe("a · 50.0% Answer correctness");
    expect(leaderLine(readOf(null))).toBeNull();
  });
});

describe("the leader read", () => {
  it("uses the existing board read with limit=1", async () => {
    const { useBoardLeader: realUseBoardLeader } =
      await vi.importActual("../useLeaderboards");
    h.get.mockResolvedValueOnce({
      data: { status: true, result: { rows: [{ name: "x" }], columns: [] } },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { result } = renderHook(() => realUseBoardLeader("b9"), {
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    });
    await hookWait(() => expect(result.current.data).toBeTruthy());
    expect(h.get.mock.calls[0][1].params).toEqual({ limit: 1 });
    expect(h.get.mock.calls[0][0]).toContain("b9");
    expect(result.current.data.leader).toEqual({ name: "x" });
  });

  it("does not read while disabled", async () => {
    const { useBoardLeader: realUseBoardLeader } =
      await vi.importActual("../useLeaderboards");
    const client = new QueryClient();
    renderHook(() => realUseBoardLeader("b9", false), {
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    });
    expect(h.get).not.toHaveBeenCalled();
  });
});

describe("list rows name every evaluator", () => {
  const uuid = "2ec15534-363e-4687-88e4-8a294476ec96";
  const other = "efdf8939-ba09-4e24-83da-cfed355ad1a0";

  it("resolves evaluator ids to their names from the board read", () => {
    h.list = {
      data: [
        mk(1, {
          columns: [
            { key: uuid, label: null },
            { key: other, label: null },
          ],
        }),
      ],
      isLoading: false,
    };
    h.leader.mockReturnValue({
      isLoading: false,
      data: {
        leader: null,
        columns: [
          { key: uuid, name: "answer_correctness" },
          { key: other, name: "Helpfulness" },
        ],
        definition: { sort: { column: uuid, dir: "desc" } },
      },
    });
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(within(row).getByText("Answer correctness")).toBeInTheDocument();
    expect(within(row).getByText("Helpfulness")).toBeInTheDocument();
    expect(within(row).queryByText(new RegExp(uuid.slice(0, 8)))).toBeNull();
  });

  it("shows a placeholder, not Unknown evaluator, while the name loads", () => {
    h.list = {
      data: [mk(1, { columns: [{ key: uuid, label: null }] })],
      isLoading: false,
    };
    h.leader.mockReturnValue({ isLoading: true, data: undefined });
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(
      within(row).getByTestId("leaderboards-list-eval-skeleton"),
    ).toBeInTheDocument();
    expect(within(row).queryByText("Unknown evaluator")).toBeNull();
    expect(within(row).queryByText(new RegExp(uuid.slice(0, 8)))).toBeNull();
  });

  it("says Evaluator removed when the board read has no name for it", () => {
    h.list = {
      data: [mk(1, { columns: [{ key: uuid, label: null }] })],
      isLoading: false,
    };
    h.leader.mockReturnValue({
      isLoading: false,
      data: { leader: null, columns: [], definition: null },
    });
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(within(row).getByText("Evaluator removed")).toBeInTheDocument();
    expect(within(row).queryByText("Unknown evaluator")).toBeNull();
  });
});

describe("list design rules", () => {
  it("keeps list rows 40px", () => {
    render(<LeaderboardsList />);
    const row = screen.getAllByTestId("leaderboards-list-row")[0];
    expect(getComputedStyle(row).height).toBe("40px");
  });
});
