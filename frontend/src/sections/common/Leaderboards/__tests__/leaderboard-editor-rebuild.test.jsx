import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import LeaderboardEditor from "../LeaderboardEditor";
import { previewBoard } from "../boardPreview";
import { parseRows, serializeRows } from "../runFilterRows";
import { runsCatalogFor } from "src/sections/common/filters/runsScope";
import { compileExpression } from "src/sections/common/filters/expression";

const h = vi.hoisted(() => ({
  options: {},
  update: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => h.update,
  useCreateLeaderboard: () => h.create,
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => h.options,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const columns = [
  {
    key: "eval:answer_correctness",
    name: "Answer correctness",
    kind: "eval",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  {
    key: "ops:latency",
    name: "Latency",
    unit: "ms",
    kind: "system",
    higher_is_better: false,
  },
];
const run = (id, name, avg, extra = {}) => ({
  id,
  name,
  label: `#${id}`,
  status: "Completed",
  dataset_id: "dataset",
  tags: [],
  metrics: { aggregates: { "eval:answer_correctness": { avg, n: 10 } } },
  ...extra,
});
const runs = [
  run("1", "gpt-4o · concise-v2", 0.95),
  run("2", "gpt-4o-mini · concise-v2", 0.8),
  run("3", "claude · terse", 0.99, { status: "Running" }),
];
const full = {
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:answer_correctness", label: null }],
  run_filter: "",
  sort: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  h.options = {
    columns,
    catalog: runsCatalogFor(runs, { metricDefs: columns }),
    runs,
    loading: false,
  };
});
afterEach(() => {
  cleanup();
  delete window.matchMedia;
});

describe("run filter rows", () => {
  it("serialise to expression text that compiles, joined with and", () => {
    const text = serializeRows([
      { id: "a", field: "kind", op: "=", value: "prompt" },
      { id: "b", field: "tags", op: "contains", value: "baseline" },
      { id: "c", field: "latency_p50", op: "<", value: "800" },
      { id: "d", field: "is_baseline", op: "=", value: "false" },
      { id: "e", field: "name", op: "=", value: "" },
    ]);
    expect(text).toBe(
      'kind = "prompt" and tags contains "baseline" and latency_p50 < 800 and is_baseline = false',
    );
    expect(
      compileExpression(text, runsCatalogFor(runs, { metricDefs: columns }))
        .error,
    ).toBeUndefined();
  });

  it("parse simple text back, and refuse text the rows cannot reproduce", () => {
    const text = 'model = "gpt-4o" and cost_usd <= 0.5';
    expect(serializeRows(parseRows(text))).toBe(text);
    expect(parseRows("")).toEqual([]);
    expect(parseRows('kind = "a" or kind = "b"')).toBeNull();
    expect(parseRows("cost_usd<1")).toBeNull();
    expect(parseRows('tags contains "x and y"')).toHaveLength(1);
  });
});

describe("the live line's numbers", () => {
  it("counts finished matching runs and names the leader", () => {
    const res = previewBoard({
      runs,
      filter: 'name contains "gpt"',
      rankDef: columns[0],
      columns,
    });
    expect(res.matched).toBe(2);
    expect(res.leader).toMatchObject({
      name: "gpt-4o · concise-v2",
      text: "95.0%",
    });
  });

  it("reports a rule it cannot read instead of guessing", () => {
    expect(
      previewBoard({ runs, filter: "nope = 1", rankDef: columns[0], columns })
        .error,
    ).toBeTruthy();
  });
});

describe("the rebuilt editor", () => {
  it("keeps Create disabled until a name, a dataset and an eval are set", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const create = screen.getByRole("button", { name: "Create leaderboard" });
    expect(create).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Release" },
    });
    expect(create).toBeDisabled();
  });

  it("shows the name error once touched, and no gap before", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const name = screen.getByRole("textbox", { name: "Name" });
    expect(screen.queryByText("Give the leaderboard a name.")).toBeNull();
    fireEvent.blur(name);
    expect(
      screen.getByText("Give the leaderboard a name."),
    ).toBeInTheDocument();
  });

  it("marks which picked eval ranks and lets another rank", async () => {
    const initial = {
      ...full,
      id: "b",
      columns: [
        { key: "eval:answer_correctness", label: null },
        { key: "ops:latency", label: null },
      ],
      updated_at: "2026-01-01T00:00:00Z",
    };
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    const chips = screen.getAllByTestId("leaderboard-rank-chip");
    expect(chips.map((c) => c.dataset.ranks)).toEqual(["true", "false"]);
    fireEvent.click(chips[1]);
    expect(
      screen
        .getAllByTestId("leaderboard-rank-chip")
        .map((c) => c.dataset.ranks),
    ).toEqual(["false", "true"]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.update.mutateAsync).toHaveBeenCalled());
    expect(h.update.mutateAsync.mock.calls[0][0].sort).toEqual({
      column: "ops:latency",
      dir: "asc",
    });
  });

  it("has one ranking control: no second picker, a chip click ranks", async () => {
    const initial = {
      ...full,
      id: "b",
      columns: [
        { key: "eval:answer_correctness", label: null },
        { key: "ops:latency", label: null },
      ],
      updated_at: "2026-01-01T00:00:00Z",
    };
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    expect(screen.queryByRole("combobox", { name: "Ranking eval" })).toBeNull();
    expect(screen.getAllByRole("combobox")).toHaveLength(2);
    fireEvent.click(screen.getAllByTestId("leaderboard-rank-chip")[1]);
    expect(
      screen
        .getAllByTestId("leaderboard-rank-chip")
        .map((c) => c.dataset.ranks),
    ).toEqual(["false", "true"]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.update.mutateAsync).toHaveBeenCalled());
    expect(h.update.mutateAsync.mock.calls[0][0].sort).toEqual({
      column: "ops:latency",
      dir: "asc",
    });
  });

  it("turns condition rows into the run filter in the saved body and toasts", async () => {
    h.create.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={full} onClose={onClose} />);
    fireEvent.click(screen.getByTestId("leaderboard-filter-add"));
    const row = screen.getByTestId("leaderboard-filter-row");
    fireEvent.change(within(row).getByRole("textbox", { name: "Value" }), {
      target: { value: "gpt" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create leaderboard" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.create.mutateAsync.mock.calls[0][0]).toEqual({
      name: "Release",
      dataset_ids: ["dataset"],
      columns: [{ key: "eval:answer_correctness", label: null }],
      run_filter: 'name = "gpt"',
      sort: { column: "eval:answer_correctness", dir: "desc" },
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Leaderboard created",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("blocks Create while a condition row has no value", () => {
    render(<LeaderboardEditor open initial={full} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("leaderboard-filter-add"));
    expect(screen.getByTestId("leaderboard-rows-incomplete")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Create leaderboard" }),
    ).toBeDisabled();
  });

  it("says saved after saving an edit", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    const onClose = vi.fn();
    render(
      <LeaderboardEditor
        open
        initial={{ ...full, id: "b", updated_at: "2026-01-01T00:00:00Z" }}
        onClose={onClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Leaderboard saved",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("opens a simple filter as rows and a complex one as a query", () => {
    const view = render(
      <LeaderboardEditor
        open
        initial={{ ...full, run_filter: 'kind = "prompt"' }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getAllByTestId("leaderboard-filter-row")).toHaveLength(1);
    fireEvent.click(screen.getByTestId("leaderboard-filter-mode"));
    expect(screen.getByRole("textbox", { name: "Runs where" })).toHaveValue(
      'kind = "prompt"',
    );
    view.rerender(
      <LeaderboardEditor open={false} initial={full} onClose={vi.fn()} />,
    );
    view.rerender(
      <LeaderboardEditor
        open
        initial={{ ...full, run_filter: 'kind = "a" or kind = "b"' }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("textbox", { name: "Runs where" })).toBeVisible();
    expect(screen.getByTestId("leaderboard-filter-mode")).toBeDisabled();
  });

  it("shows how many runs match and who leads", () => {
    render(<LeaderboardEditor open initial={full} onClose={vi.fn()} />);
    expect(screen.getByTestId("leaderboard-live-line")).toHaveTextContent(
      "2 runs match · leader: gpt-4o · concise-v2 (95.0%)",
    );
  });

  it("is a full-screen dialog on a phone with Create in the actions", () => {
    window.matchMedia = (query) => ({
      matches: query.includes("max-width:639"),
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    });
    render(<LeaderboardEditor open initial={full} onClose={vi.fn()} />);
    expect(
      screen.getByRole("dialog").closest(".MuiDialog-paperFullScreen") ??
        document.querySelector(".MuiDialog-paperFullScreen"),
    ).not.toBeNull();
    expect(
      screen.getByRole("button", { name: "Create leaderboard" }),
    ).toBeInTheDocument();
  });

  it("is not full screen on a wide screen", () => {
    render(<LeaderboardEditor open initial={full} onClose={vi.fn()} />);
    expect(document.querySelector(".MuiDialog-paperFullScreen")).toBeNull();
  });
});
