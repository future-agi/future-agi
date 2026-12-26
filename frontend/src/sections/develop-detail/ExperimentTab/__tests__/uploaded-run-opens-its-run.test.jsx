// Open on a run uploaded by the Your code runner (run_and_upload.py) goes
// where the upload's reply says the run is. The reply (POST
// /model-hub/experiment-runs/) carries `experiment_id` (null when
// EXPERIMENT_ID was not set) and `app_url`, the run's own page: the
// dataset's Experiments tab with `run=<id>`. With an experiment id, Open goes
// to that experiment at this run; without one, Open goes to the run's own
// page. On a phone (390 and 360 px wide) and on a desktop, no Open reaches
// /experiment/null.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ExperimentRunCards from "../ExperimentRunCards";
import NameCellWithActions from "../RowHoverActions";
import { openRowUrl } from "../leaderboardModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));
vi.mock("../RunRowMenu", () => ({ default: () => null }));
vi.mock("../LeaderboardCells", () => ({
  IterationNameCell: () => <span>run name</span>,
}));

const DATASET_ID = "d0000000-0000-4000-8000-000000000201";
const EXPERIMENT_ID = "e0000000-0000-4000-8000-000000000202";
const RUN_ID = "a0000000-0000-4000-8000-000000000203";
const RUN_PAGE = `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${RUN_ID}`;

// The upload's reply (ExternalRunCreateView `_header`), as the runner gets it.
const uploadReply = (experimentId) => ({
  id: RUN_ID,
  ordinal: 3,
  label: "#3",
  app_url: `http://localhost:3100${RUN_PAGE}`,
  dataset_id: DATASET_ID,
  dataset_version_id: "v0000000-0000-4000-8000-000000000204",
  experiment_id: experimentId,
  task_kind: "external",
  status: "completed",
  metadata: { runner: "run_and_upload.py", label: "#3" },
});

// The same run in the dataset's run list (results catalog `project_run`):
// its ids are the reply's ids.
const listedRun = (reply) => ({
  run_id: reply.id,
  dataset_id: reply.dataset_id,
  experiment_id: reply.experiment_id,
  experiment_name: reply.experiment_id ? "nightly sweep" : null,
  label: reply.label,
  name: null,
  task_kind: reply.task_kind,
  status: "Completed",
  listed: true,
  comparison_group: "g1",
  progress: { done: 1, total: 1 },
});

const pathOf = (url) => {
  const u = new URL(url);
  return `${u.pathname}${u.search}`;
};

const wrap = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

// What the Experiments tab does with a card's Open (ExperimentTab openRow).
const openTarget = (run) => openRowUrl(DATASET_ID, run, { allRuns: [run] });

let width;
beforeEach(() => {
  width = window.innerWidth;
});
afterEach(() => {
  cleanup();
  window.innerWidth = width;
});

describe.each([390, 360])(
  "phone card Open of an uploaded run at %i px",
  (px) => {
    beforeEach(() => {
      window.innerWidth = px;
    });

    it("with no experiment in the reply opens the run's own page", () => {
      const reply = uploadReply(null);
      const run = listedRun(reply);
      const onOpenRow = vi.fn();
      wrap(<ExperimentRunCards runs={[run]} onOpenRow={onOpenRow} />);
      const card = screen.getByTestId("experiment-run-card");
      fireEvent.click(within(card).getByRole("button", { name: "Open" }));
      expect(onOpenRow).toHaveBeenCalledExactlyOnceWith(run);
      const to = openTarget(onOpenRow.mock.calls[0][0]);
      expect(to).toBe(pathOf(reply.app_url));
      expect(to).toContain(`run=${reply.id}`);
      expect(to).not.toContain("null");
      expect(document.body.innerHTML).not.toContain("/experiment/null");
    });

    it("with an experiment in the reply opens that experiment at the run", () => {
      const reply = uploadReply(EXPERIMENT_ID);
      const run = listedRun(reply);
      const onOpenRow = vi.fn();
      wrap(<ExperimentRunCards runs={[run]} onOpenRow={onOpenRow} />);
      fireEvent.click(screen.getByRole("button", { name: "Open" }));
      expect(openTarget(onOpenRow.mock.calls[0][0])).toBe(
        `/dashboard/develop/experiment/${reply.experiment_id}/data?datasetId=${DATASET_ID}&run=${reply.id}`,
      );
    });
  },
);

describe("desktop hover Open of an uploaded run", () => {
  it("with no experiment in the reply links to the run's own page", () => {
    const run = listedRun(uploadReply(null));
    wrap(
      <NameCellWithActions
        node={{}}
        data={run}
        context={{ datasetId: DATASET_ID }}
      />,
    );
    const actions = screen.getByTestId("lb-row-actions");
    expect(
      within(actions).getByRole("link", { name: /open/i }),
    ).toHaveAttribute("href", RUN_PAGE);
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });
});

describe("opening an uploaded run with no experiment", () => {
  it("row click and keyboard open go to the run's own page", () => {
    const run = listedRun(uploadReply(null));
    expect(openTarget(run)).toBe(RUN_PAGE);
  });

  it("an experiment-only open has no destination", () => {
    const run = listedRun(uploadReply(null));
    expect(
      openRowUrl(DATASET_ID, run, { experimentOnly: true, allRuns: [run] }),
    ).toBeNull();
  });

  it("a row with neither an experiment nor a run id has no destination", () => {
    const run = { ...listedRun(uploadReply(null)), run_id: null };
    expect(openTarget(run)).toBeNull();
  });
});
