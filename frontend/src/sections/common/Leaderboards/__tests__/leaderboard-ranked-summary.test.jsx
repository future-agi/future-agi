// Locks the ranked board summary, column header, row values and best-marker
// legend contract shared with e2e/flows/dsx-walks/exp.leaderboards.spec.ts.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "src/utils/test-utils";
import { http } from "./board-http";
import { ID, renderBoard, setViewport } from "./board-test-kit";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const { http: h } = await import("./board-http");
  return {
    ...real,
    default: { ...real.default, get: h.get, delete: h.delete, patch: h.patch },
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

const DATASET_ID = "33333333-3333-4333-8333-333333333333";
const METRIC_ID = "22222222-2222-4222-8222-222222222222";
const CANDIDATE_ID = "44444444-4444-4444-8444-444444444444";
const BASELINE_ID = "55555555-5555-4555-8555-555555555555";

const fixtureBoard = {
  definition: {
    id: ID,
    name: "Walk ranking",
    dataset_ids: [DATASET_ID],
    columns: [{ key: METRIC_ID, label: null }],
    run_filter: "",
    sort: { column: METRIC_ID, dir: "desc" },
    updated_at: "2026-01-01T00:00:00Z",
  },
  datasets: [{ id: DATASET_ID, name: "Walk examples" }],
  columns: [
    {
      key: METRIC_ID,
      label: "walk-quality",
      output_type: "pass_fail",
      higher_is_better: true,
    },
  ],
  rows: [
    {
      run_id: CANDIDATE_ID,
      label: "#2",
      name: "walk-candidate",
      experiment_id: null,
      dataset_id: DATASET_ID,
      dataset: "Walk examples",
      tags: [],
      status: "Completed",
      created_at: new Date(Date.now() - 120000).toISOString(),
      rank: 1,
      values: { [METRIC_ID]: 1 },
      n: { [METRIC_ID]: 2 },
    },
    {
      run_id: BASELINE_ID,
      label: "#1",
      name: "walk-baseline",
      experiment_id: null,
      dataset_id: DATASET_ID,
      dataset: "Walk examples",
      tags: [],
      status: "Completed",
      created_at: new Date(Date.now() - 3600000).toISOString(),
      rank: 2,
      values: { [METRIC_ID]: 0.5 },
      n: { [METRIC_ID]: 2 },
    },
  ],
  unranked: [],
  matched: 2,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 0,
  count: 2,
  next: null,
  snapshot: "a".repeat(64),
};

beforeEach(() => {
  vi.clearAllMocks();
  setViewport(1440);
  window.history.replaceState(null, "", "/");
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe("ranked leaderboard summary and table", () => {
  it("renders the counts sentence, plain direction header, ranked pass rates, and legend marker without the removed leader strip", async () => {
    renderBoard(fixtureBoard);
    const board = await screen.findByTestId("leaderboard-board");

    expect(
      within(board).getByRole("heading", { name: "Walk ranking" }),
    ).toBeVisible();
    expect(within(board).getByTestId("leaderboard-counts")).toHaveTextContent(
      /^2 runs ranked by Walk quality, highest first$/,
    );
    expect(within(board).getByTestId("leaderboard-rule")).toHaveTextContent(
      /^Includes every finished run$/,
    );
    expect(within(board).queryByTestId("leaderboard-leader-summary")).toBeNull();

    expect(
      within(board)
        .getAllByRole("columnheader")
        .map((cell) => cell.textContent),
    ).toEqual([
      "#",
      "Run",
      "Walk quality, highest firstn = 2Higher is better",
    ]);

    const rows = within(board).getAllByTestId("leaderboard-row");
    expect(rows).toHaveLength(2);
    expect(
      within(rows[0])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["1", "walk-candidate", "100%"]);
    expect(
      within(rows[1])
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["2", "walk-baseline", "50.0%"]);

    const table = within(board).getByTestId("leaderboard-table");
    expect(
      within(table).getAllByTestId("leaderboard-best-marker"),
    ).toHaveLength(1);
    expect(
      within(rows[0]).getAllByTestId("leaderboard-best-marker"),
    ).toHaveLength(1);
    expect(within(rows[1]).queryByTestId("leaderboard-best-marker")).toBeNull();

    const legend = within(board).getByTestId("leaderboard-best-legend");
    expect(legend).toHaveTextContent(/^best value in each column$/);
    expect(
      within(legend).getAllByTestId("leaderboard-best-marker"),
    ).toHaveLength(1);
    expect(
      within(board).getAllByTestId("leaderboard-best-marker"),
    ).toHaveLength(2);

    expect(
      within(rows[0]).getByRole("link", { name: "walk-candidate" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}/compare/data?runs=${CANDIDATE_ID}`,
    );
    expect(
      within(rows[1]).getByRole("link", { name: "walk-baseline" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}/compare/data?runs=${BASELINE_ID}`,
    );
  });
});
