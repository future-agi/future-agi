import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { runsCatalogFor } from "src/sections/common/filters/runsScope";
import LeaderboardsList from "../LeaderboardsList";
import { LEADERBOARD_TEMPLATES } from "../leaderboardModel";

const h = vi.hoisted(() => ({ list: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardDatasets: () => ({ data: [{ id: "d", name: "Support" }] }),
  useBoardOptions: () => ({
    columns: [],
    catalog: runsCatalogFor([], { metricDefs: [] }),
    loading: false,
  }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

beforeEach(() => {
  h.list = { data: [], isLoading: false };
});
afterEach(cleanup);

describe("the empty list", () => {
  it("keeps the headline and one New leaderboard button, with a preview", () => {
    render(<LeaderboardsList />);
    expect(screen.getByText("No leaderboard yet")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "New leaderboard" }),
    ).toHaveLength(1);
    expect(screen.getByTestId("leaderboards-empty-preview")).toBeVisible();
  });

  it("offers the two templates", () => {
    render(<LeaderboardsList />);
    expect(
      screen.getByText("Compare models on one dataset"),
    ).toBeInTheDocument();
    expect(screen.getByText("Track prompt versions")).toBeInTheDocument();
  });

  it("opens the editor prefilled by a template, with no dataset or eval", () => {
    render(<LeaderboardsList />);
    fireEvent.click(screen.getByTestId("leaderboards-template-track-prompts"));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue(
      "Prompt versions",
    );
    expect(screen.getAllByTestId("leaderboard-filter-row")).toHaveLength(1);
    expect(
      screen.getByRole("button", { name: "Create leaderboard" }),
    ).toBeDisabled();
  });

  it("opens a blank editor from the button after a template was closed", async () => {
    render(<LeaderboardsList />);
    fireEvent.click(screen.getByTestId("leaderboards-template-track-prompts"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "New leaderboard" }));
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("");
  });

  it("templates choose no dataset and no eval", () => {
    LEADERBOARD_TEMPLATES.forEach((t) => {
      expect(t.initial.dataset_ids).toEqual([]);
      expect(t.initial.columns).toEqual([]);
    });
  });
});
