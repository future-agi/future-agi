/* eslint-disable react/prop-types */
// The drawer's votes in an experiment's view of two runs are the votes of the
// grid's Human preference column: the same request, for the same ordered pair
// (the server counts per run_a, run_b), whichever run is the baseline here.
// The answers have the shape of PairwisePreferenceView
// (model_hub/views/pairwise_preferences.py).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: http,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" }, role: "Member" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ValueViewer/ValueViewer", () => ({
  default: ({ value }) => <div>{String(value)}</div>,
}));
vi.mock("src/sections/common/ValueViewer/useValueViewMode", () => ({
  default: () => ["text"],
}));
vi.mock("src/sections/common/Runs/runColors", () => ({
  useRunColors: () => ({}),
}));
vi.mock("src/sections/common/Collab/RunCommentsSection", () => ({
  default: () => null,
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  useAnnotationLabelsList: () => ({ data: { results: [] }, isLoading: false }),
}));
vi.mock("src/api/develop/review", async (original) => ({
  ...(await original()),
  useReviewQueueFor: () => ({ queue: null }),
}));

import { usePairwise } from "src/api/develop/pairwise";
import PairVoteStrip from "src/sections/develop-detail/Review/PairVoteStrip";
import ReviewTab from "../ReviewTab";
import { usePairVote } from "../usePairVote";

const EXPERIMENT = "5c1f4f0e-0000-4000-8000-00000000e001";
const FIRST = { run_id: "run-first", label: "#1A", name: "Bot v1" };
const SECOND = { run_id: "run-second", label: "#2A", name: "Bot v2" };
const RUN_IDS = [FIRST.run_id, SECOND.run_id];
const PAIRWISE = `/model-hub/experiments/v2/${EXPERIMENT}/pairwise/`;
const ROW = {
  example_id: "ex-1",
  row_order: 0,
  results: {
    [FIRST.run_id]: { status: "ok", output: "Refund issued" },
    [SECOND.run_id]: { status: "ok", output: "Refund issued on 3 March" },
  },
};
const COUNTS = "Votes are saved and count in the Human preference column.";

// The server's votes: one per reviewer and row of an ordered pair.
let mine;
const summary = () => ({
  a_wins: Object.values(mine).filter((w) => w === "a").length,
  b_wins: Object.values(mine).filter((w) => w === "b").length,
  ties: Object.values(mine).filter((w) => w === "tie").length,
  rows_reviewed: Object.keys(mine).length,
  mine: { ...mine },
  rows_total: 2,
});

function Drawer({ tab, runIds, experimentId = EXPERIMENT, ...props }) {
  // As ResultDrawer does for its tabs.
  const pairwise = { ...usePairwise(experimentId, runIds), runIds };
  const shared = { runs: [FIRST, SECOND], pairwise, ...props };
  if (tab === "review")
    return (
      <ReviewTab
        datasetId="dataset-1"
        row={ROW}
        rowIds={["ex-1", "ex-2"]}
        {...shared}
      />
    );
  return <Strip {...shared} />;
}
const Strip = (props) => (
  <PairVoteStrip vote={usePairVote({ exampleId: ROW.example_id, ...props })} />
);

const noMove = () => {};
const open = (props) =>
  renderWithRouter(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <Drawer
        runIds={RUN_IDS}
        baselineId={FIRST.run_id}
        focusedRunId={SECOND.run_id}
        // Another row follows; a mocked move stays on this one.
        onNext={noMove}
        {...props}
      />
    </QueryClientProvider>,
    { route: "/?row=ex-1" },
  );
const vote = async (name) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
};
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  mine = {};
  http.get.mockImplementation((url) =>
    Promise.resolve({
      data: String(url).includes("/pairwise/summary/") ? summary() : {},
    }),
  );
  http.post.mockImplementation((_url, { row_id, winner }) => {
    mine[row_id] = winner;
    return Promise.resolve({ status: 204, data: "" });
  });
});

describe.each(["compare", "review"])("the %s tab's vote", (tab) => {
  it("is sent for the column's ordered pair and shows as picked", async () => {
    open({ tab });
    await vote("#2A is better");
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(PAIRWISE, {
        run_a: FIRST.run_id,
        run_b: SECOND.run_id,
        row_id: "ex-1",
        winner: "b",
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "#2A is better" }),
      ).toHaveAttribute("aria-pressed", "true"),
    );
    expect(screen.getByText(COUNTS)).toBeInTheDocument();
    expect(http.post).toHaveBeenCalledTimes(1);
  });

  it("keeps that order when the second run is the baseline", async () => {
    open({
      tab,
      baselineId: SECOND.run_id,
      focusedRunId: FIRST.run_id,
    });
    await vote("#2A is better");
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(PAIRWISE, {
        run_a: FIRST.run_id,
        run_b: SECOND.run_id,
        row_id: "ex-1",
        winner: "b",
      }),
    );
  });

  it("shows a vote saved in the column before", async () => {
    mine = { "ex-1": "a" };
    open({ tab, baselineId: SECOND.run_id, focusedRunId: FIRST.run_id });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "#1A is better" }),
      ).toHaveAttribute("aria-pressed", "true"),
    );
    expect(http.post).not.toHaveBeenCalled();
  });

  it("does not say that a row without a vote has one", async () => {
    mine = { "ex-2": "a" };
    open({ tab });
    expect(await screen.findByText(COUNTS)).toBeInTheDocument();
    expect(screen.queryByText(/your vote is saved/i)).toBeNull();
    expect(
      screen.queryByRole("button", { pressed: true, name: /better|Tie/ }),
    ).toBeNull();
  });

  it("says that a vote was not saved", async () => {
    http.post.mockRejectedValue({ statusCode: 400 });
    open({ tab });
    await vote("Tie");
    expect(
      await screen.findByText("Could not save your vote. Try again."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Tie" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("is off for a person who may only read, who still sees their vote", async () => {
    mine = { "ex-1": "tie" };
    open({ tab, readOnly: true });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Tie" })).toHaveAttribute(
        "aria-pressed",
        "true",
      ),
    );
    expect(screen.getByRole("button", { name: "Tie" })).toBeDisabled();
    expect(
      screen.getByText("Voting needs edit access to this dataset."),
    ).toBeInTheDocument();
  });

  it.each([
    ["with three runs in view", { runIds: [...RUN_IDS, "run-third"] }],
    ["outside an experiment", { experimentId: null }],
  ])("is off %s and says where to vote", async (_when, props) => {
    open({ tab, ...props });
    expect(
      screen.getByText(
        "To vote, open the experiment's Data tab with exactly two runs in view.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Tie" }));
    await settle();
    expect(http.post).not.toHaveBeenCalled();
    expect(http.get).not.toHaveBeenCalled();
  });
});

describe("the review tab after a saved vote", () => {
  it("opens the next row, unless Auto-advance is off", async () => {
    const onNext = vi.fn();
    const { unmount } = open({ tab: "review", onNext });
    await vote("Tie");
    await waitFor(() => expect(onNext).toHaveBeenCalledTimes(1));
    unmount();

    open({ tab: "review", onNext });
    const toggle = screen.getByLabelText("Auto-advance to the next row");
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    expect(window.localStorage.getItem("fa.review.autoAdvance")).toBe("0");
    await vote("#1A is better");
    await waitFor(() => expect(mine["ex-1"]).toBe("a"));
    await settle();
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("does not open anything when the tab was closed meanwhile", async () => {
    const onNext = vi.fn();
    let save;
    http.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          save = () => resolve({ status: 204, data: "" });
        }),
    );
    const { unmount } = open({ tab: "review", onNext });
    await vote("Tie");
    await waitFor(() => expect(save).toBeTypeOf("function"));
    unmount();
    save();
    await settle();
    expect(onNext).not.toHaveBeenCalled();
  });

  it("counts the votes at the end of the rows and offers the skipped", async () => {
    open({ tab: "review", onNext: undefined });
    await vote("#2A is better");
    expect(
      await screen.findByText(
        "You voted on 1 of 2 rows in view: #2A better 1, #1A better 0, tie 0.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Review the skipped" }));
    await waitFor(() => expect(window.location.search).toContain("row=ex-2"));
  });
});
