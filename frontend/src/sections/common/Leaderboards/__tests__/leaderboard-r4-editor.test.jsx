import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";

const h = vi.hoisted(() => ({ options: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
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

const acc = {
  key: "eval:acc",
  name: "Accuracy",
  kind: "eval",
  output_type: "pass_fail",
  higher_is_better: true,
};
beforeEach(() => {
  h.options = { columns: [acc], catalog: [], loading: false, runs: [] };
});
afterEach(cleanup);

describe("editor Create hint", () => {
  it("names everything that is missing while Create is disabled", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const hint = screen.getByTestId("leaderboard-create-hint");
    expect(hint).toHaveTextContent("name");
    expect(hint).toHaveTextContent("dataset");
    expect(hint).toHaveTextContent("eval");
    expect(
      screen.getByRole("button", { name: "Create leaderboard" }),
    ).toBeDisabled();
  });

  it("drops the parts that are done", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Release" },
    });
    const hint = screen.getByTestId("leaderboard-create-hint");
    expect(hint).not.toHaveTextContent("name");
    expect(hint).toHaveTextContent("dataset");
  });

  it("is gone once the board can be created", () => {
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "Release",
          dataset_ids: ["dataset"],
          columns: [{ key: acc.key, label: null }],
          run_filter: "",
          sort: { column: acc.key, dir: "desc" },
        }}
      />,
    );
    expect(screen.queryByTestId("leaderboard-create-hint")).toBeNull();
  });

  it("keeps the three fields required and marks only the optional rule", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    expect(screen.getByRole("textbox", { name: "Name" })).toBeRequired();
    expect(screen.getByRole("combobox", { name: "Datasets" })).toBeRequired();
    expect(screen.getByRole("combobox", { name: "Rank by" })).toBeRequired();
    expect(screen.getByTestId("leaderboard-filter-label")).toHaveTextContent(
      "Only include runs where (optional)",
    );
  });

  it("leaves room under the live match line", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    const pb = getComputedStyle(
      screen.getByTestId("leaderboard-editor"),
    ).paddingBottom;
    expect(Number.parseFloat(pb)).toBeGreaterThanOrEqual(16);
  });
});
