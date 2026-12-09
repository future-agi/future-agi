// Phone cards (390px) show what the desktop table shows: evaluator names, a
// leader line or a labelled fallback with Retry, and an unavailable source
// that says what it is with a way to Edit datasets.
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

const h = vi.hoisted(() => ({
  list: {},
  leader: vi.fn(),
  get: vi.fn(),
  editor: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: (...args) => h.leader(...args),
}));
vi.mock("../LeaderboardEditor", () => ({
  default: (props) => {
    h.editor(props);
    return props.open ? (
      <div data-testid="editor-stub">{props.initial?.id ?? "new"}</div>
    ) : null;
  },
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const evalId = "2ec15534-363e-4687-88e4-8a294476ec96";
const goneId = "efdf8939-ba09-4e24-83da-cfed355ad1a0";
const answer = {
  key: evalId,
  name: "Answer correctness",
  output_type: "pass_fail",
  higher_is_better: true,
};
const definition = {
  id: "b1",
  name: "Release board",
  dataset_ids: ["d1"],
  columns: [{ key: evalId, label: null }],
  run_filter: "",
  sort: { column: evalId, dir: "desc" },
  updated_at: "2026-01-02T00:00:00Z",
};
const board = (patch = {}) => ({
  id: "b1",
  name: "Release board",
  datasets: [{ id: "d1", name: "Support" }],
  columns: [{ key: evalId, label: null }],
  sort: { column: evalId, dir: "desc" },
  row_count: 3,
  created_by: "Ada Lovelace",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  unavailable_dataset_count: 0,
  read_error: null,
  ...patch,
});
const ready = {
  isLoading: false,
  data: {
    leader: { name: "gpt-4o · concise-v2", values: { [evalId]: 0.95 } },
    columns: [answer],
    definition,
  },
};
const card = () => screen.getByTestId("leaderboards-list-row");

beforeEach(() => {
  vi.clearAllMocks();
  h.list = { data: [board()], isLoading: false };
  h.leader.mockReturnValue(ready);
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe.each([390, 1440])("list rows at %ipx", (width) => {
  beforeEach(() => setViewport(width));

  it("show the evaluator name and the leader line once the read answers", () => {
    render(<LeaderboardsList />);
    expect(within(card()).getByText("Answer correctness")).toBeInTheDocument();
    expect(
      within(card()).getByText(
        "gpt-4o · concise-v2 · 95.0% Answer correctness",
      ),
    ).toBeInTheDocument();
    expect(within(card()).queryByText("Unknown evaluator")).toBeNull();
  });

  it("do not print Unknown evaluator while the name is loading", () => {
    h.leader.mockReturnValue({ isLoading: true, data: undefined });
    render(<LeaderboardsList />);
    expect(within(card()).queryByText("Unknown evaluator")).toBeNull();
    expect(
      within(card()).getByTestId("leaderboards-list-eval-skeleton"),
    ).toBeInTheDocument();
  });

  it("say Evaluator removed for an eval the board read does not name", () => {
    h.list = {
      data: [
        board({
          columns: [
            { key: evalId, label: null },
            { key: goneId, label: null },
          ],
        }),
      ],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(within(card()).getByText("Answer correctness")).toBeInTheDocument();
    expect(within(card()).getByText("Evaluator removed")).toBeInTheDocument();
    expect(within(card()).queryByText("Unknown evaluator")).toBeNull();
  });

  it("keep names already read when a later read fails", () => {
    h.leader.mockReturnValue({ ...ready, isError: true, refetch: vi.fn() });
    render(<LeaderboardsList />);
    expect(within(card()).getByText("Answer correctness")).toBeInTheDocument();
    expect(
      within(card()).getByText(
        "gpt-4o · concise-v2 · 95.0% Answer correctness",
      ),
    ).toBeInTheDocument();
    expect(within(card()).queryByText("Leader unavailable")).toBeNull();
  });

  it("say Evaluator unavailable when the eval may sit on a hidden source", () => {
    h.list = {
      data: [
        board({
          columns: [{ key: goneId, label: null }],
          unavailable_dataset_count: 1,
        }),
      ],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    expect(
      within(card()).getByText("Evaluator unavailable"),
    ).toBeInTheDocument();
    expect(within(card()).queryByText("Evaluator removed")).toBeNull();
  });

  it("label a failed leader read and retry it", () => {
    const refetch = vi.fn();
    h.leader.mockReturnValue({ isError: true, refetch });
    render(<LeaderboardsList />);
    const leader = within(card()).getByTestId("leaderboards-list-leader");
    expect(leader).toHaveTextContent("Leader unavailable");
    expect(
      within(card()).queryByTestId("leaderboards-list-leader-skeleton"),
    ).toBeNull();
    expect(within(card()).queryByText("Unknown evaluator")).toBeNull();
    expect(within(card()).getByText("1 eval")).toBeInTheDocument();
    fireEvent.click(within(leader).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("show no Retry for a board whose runs cannot be read", () => {
    h.list = {
      data: [board({ read_error: "Leaderboard exceeds 10000 runs" })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    const leader = within(card()).getByTestId("leaderboards-list-leader");
    expect(leader).toHaveTextContent("Leader unavailable");
    expect(within(leader).queryByRole("button")).toBeNull();
  });

  it("say what an unavailable source is and open Edit datasets", () => {
    h.list = {
      data: [board({ unavailable_dataset_count: 1 })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    const note = within(card()).getByTestId("leaderboards-list-unavailable");
    expect(note).toHaveTextContent("1 dataset you can't open");
    // The phone card says why; the table keeps it in the chip's tooltip.
    const reason =
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.";
    if (width === 390) expect(note).toHaveTextContent(reason);
    else expect(note).not.toHaveTextContent(reason);
    expect(within(card()).queryByText("1 source unavailable")).toBeNull();
    expect(screen.queryByTestId("editor-stub")).toBeNull();
    fireEvent.click(
      within(note).getByRole("button", { name: "Edit datasets" }),
    );
    expect(screen.getByTestId("editor-stub")).toHaveTextContent("b1");
    expect(h.editor).toHaveBeenLastCalledWith(
      expect.objectContaining({
        open: true,
        initial: definition,
        focusField: "datasets",
        unavailableCount: 1,
      }),
    );
  });

  it.each(["Edit", "Edit datasets"])(
    "opens %s with the source IDs and version from the same read as the unavailable count",
    (action) => {
      const listVersion = "2026-01-01T00:00:00Z";
      const datasets = [
        { id: "d1", name: "Support" },
        { id: "d2", name: "Archive" },
      ];
      h.list = {
        data: [
          board({
            dataset_ids: ["d1", "d2"],
            datasets,
            updated_at: listVersion,
            run_filter: "",
            unavailable_dataset_count: 1,
          }),
        ],
        isLoading: false,
      };
      // The later leader read now omits the Archive. Its definition must not
      // be paired with the older list count or a save could drop two sources
      // while the editor only warned about one.
      render(<LeaderboardsList />);
      if (action === "Edit") {
        fireEvent.click(
          within(card()).getByRole("button", { name: "Release board actions" }),
        );
        fireEvent.click(screen.getByRole("menuitem", { name: action }));
      } else {
        fireEvent.click(within(card()).getByRole("button", { name: action }));
      }
      expect(h.editor).toHaveBeenLastCalledWith(
        expect.objectContaining({
          open: true,
          initial: expect.objectContaining({
            dataset_ids: ["d1", "d2"],
            updated_at: listVersion,
          }),
          knownDatasets: datasets,
          unavailableCount: 1,
        }),
      );
    },
  );

  it("link Edit datasets to the board when its rule has not loaded", () => {
    h.leader.mockReturnValue({ isError: true, refetch: vi.fn() });
    h.list = {
      data: [board({ unavailable_dataset_count: 2 })],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    const note = within(card()).getByTestId("leaderboards-list-unavailable");
    expect(note).toHaveTextContent("2 datasets you can't open");
    expect(
      within(note).getByRole("link", { name: "Edit datasets" }),
    ).toHaveAttribute("href", "/dashboard/develop/leaderboards/b1");
  });
});

it("reserves the measured Ask AI footprint on phone cards", () => {
  setViewport(390);
  render(<LeaderboardsList />);
  const cardClass = [...card().classList].find((name) =>
    name.startsWith("css-"),
  );
  const css = [...document.querySelectorAll("style")]
    .map((style) => style.textContent)
    .join("");
  expect(css.match(new RegExp(`\\.${cardClass}\\{([^}]*)\\}`))?.[1]).toContain(
    "padding-right:max(calc(6px + 36px), var(--fa-fab-inset, 0px))",
  );
});

describe("the leader read", () => {
  it("gives up after a time limit so a row cannot load forever", async () => {
    const actual = await vi.importActual("../useLeaderboards");
    h.get.mockResolvedValueOnce({
      data: { status: true, result: { rows: [], columns: [] } },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { result } = renderHook(() => actual.useBoardLeader("b9"), {
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    });
    await hookWait(() => expect(result.current.data).toBeTruthy());
    expect(h.get.mock.calls[0][1].timeout).toBeGreaterThan(0);
    expect(h.get.mock.calls[0][1].timeout).toBeLessThanOrEqual(20_000);
  });

  it("does not retry a read that timed out", async () => {
    const actual = await vi.importActual("../useLeaderboards");
    expect(actual.retryLeaderRead(0, { transportCode: "ECONNABORTED" })).toBe(
      false,
    );
    expect(actual.retryLeaderRead(0, { statusCode: 500 })).toBe(true);
    expect(actual.retryLeaderRead(0, { statusCode: 404 })).toBe(false);
  });
});
