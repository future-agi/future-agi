// An uploaded run whose upload response carried no experiment id
// (experiment_id null) must never link or navigate to /experiment/null from
// any Open entry point: its Open goes to the run's own page, as the upload's
// reply does. A run with a real experiment id opens it.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ExperimentNameCell from "../ExperimentNameCell";
import NameCellWithActions from "../RowHoverActions";
import RunRowMenu from "../RunRowMenu";
import { openRowUrl } from "../leaderboardModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/RecordRuns/NotRecordedLink", () => ({
  default: () => null,
}));
vi.mock("src/sections/experiment-detail/iterate/useQuickTests", () => ({
  default: () => ({ data: [] }),
  QUICK_TESTS_PARAM: "quick",
}));
vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Tags/ExperimentTagChips", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useExperimentDetail: () => ({
    data: { runs: [] },
    isFetching: false,
    isError: false,
  }),
}));
vi.mock("src/sections/common/Runs/useRunActions", () => ({
  default: () => ({}),
}));
vi.mock("../LeaderboardCells", () => ({
  IterationNameCell: () => <span>run name</span>,
}));

const DATASET_ID = "d0000000-0000-4000-8000-000000000101";
const EXPERIMENT_ID = "e0000000-0000-4000-8000-000000000102";
const RUN_ID = "a0000000-0000-4000-8000-000000000103";

const uploadedRun = (experimentId) => ({
  run_id: RUN_ID,
  dataset_id: DATASET_ID,
  label: "#12",
  name: "SDK upload",
  experiment_id: experimentId,
  experiment_name: experimentId ? "nightly sweep" : null,
  target_type: "external",
  task_kind: "external",
  status: "completed",
  config: { kind: "code" },
  success_rate: { passed: 4, total: 4 },
});

const contextFor = (data) => ({
  datasetId: DATASET_ID,
  group: "experiment",
  pinnedRunId: null,
  baselineRun: null,
  canEdit: true,
  canRun: true,
  navigate: vi.fn(),
  pinBaseline: vi.fn(),
  requestRerun: vi.fn(),
  allRuns: [data],
  visibleByExperiment: {},
  runsPerExperiment: data.experiment_id ? { [data.experiment_id]: 1 } : {},
});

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

const groupNode = (data) => ({
  group: true,
  key: data.experiment_id,
  allLeafChildren: [{ data }],
  childrenAfterFilter: [{ data }],
});

afterEach(() => cleanup());

describe("desktop name link of an uploaded run", () => {
  it("run row with experiment_id null links to the run's own page", () => {
    const data = uploadedRun(null);
    wrap(
      <ExperimentNameCell node={{}} data={data} context={contextFor(data)} />,
    );
    expect(screen.getAllByRole("link")[0]).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${RUN_ID}`,
    );
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });

  it("run row with a real experiment id links to it", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    wrap(
      <ExperimentNameCell node={{}} data={data} context={contextFor(data)} />,
    );
    expect(screen.getAllByRole("link")[0]).toHaveAttribute(
      "href",
      `/dashboard/develop/experiment/${EXPERIMENT_ID}/data?datasetId=${DATASET_ID}&run=${RUN_ID}`,
    );
  });

  it("group row with experiment_id null is plain text", () => {
    const data = uploadedRun(null);
    wrap(
      <ExperimentNameCell
        node={groupNode(data)}
        data={undefined}
        context={contextFor(data)}
      />,
    );
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });

  it("group row with a real experiment id links to it", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    wrap(
      <ExperimentNameCell
        node={groupNode(data)}
        data={undefined}
        context={contextFor(data)}
      />,
    );
    expect(screen.getByRole("link", { name: /nightly sweep/ })).toHaveAttribute(
      "href",
      expect.stringContaining(
        `/dashboard/develop/experiment/${EXPERIMENT_ID}/`,
      ),
    );
  });
});

describe("hover Open of an uploaded run", () => {
  it("links Open to the run's own page when experiment_id is null", () => {
    const data = uploadedRun(null);
    wrap(
      <NameCellWithActions node={{}} data={data} context={contextFor(data)} />,
    );
    const actions = screen.getByTestId("lb-row-actions");
    expect(
      within(actions).getByRole("link", { name: /open/i }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${RUN_ID}`,
    );
    expect(document.body.innerHTML).not.toContain("/experiment/null");
  });

  it("links Open to the real experiment and run", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    wrap(
      <NameCellWithActions node={{}} data={data} context={contextFor(data)} />,
    );
    const actions = screen.getByTestId("lb-row-actions");
    expect(
      within(actions).getByRole("link", { name: /open/i }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/experiment/${EXPERIMENT_ID}/data?datasetId=${DATASET_ID}&run=${RUN_ID}`,
    );
  });
});

describe("row menu Open experiment on a group row", () => {
  it("is disabled with a reason and does not navigate when experiment_id is null", () => {
    const data = uploadedRun(null);
    const context = contextFor(data);
    wrap(
      <RunRowMenu node={groupNode(data)} data={undefined} context={context} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Experiment actions" }));
    const open = screen.getByRole("menuitem", { name: "Open experiment" });
    expect(open).toHaveAttribute("aria-disabled", "true");
    expect(open).toHaveAccessibleDescription("No linked experiment");
    fireEvent.click(open);
    expect(context.navigate).not.toHaveBeenCalled();
  });

  it("navigates to the real experiment", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    const context = contextFor(data);
    wrap(
      <RunRowMenu node={groupNode(data)} data={undefined} context={context} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Experiment actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open experiment" }));
    expect(context.navigate).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining(
        `/dashboard/develop/experiment/${EXPERIMENT_ID}/`,
      ),
    );
  });
});

describe("row menu Open on an uploaded run row", () => {
  it("goes to the run's own page when experiment_id is null", () => {
    const data = uploadedRun(null);
    const context = contextFor(data);
    wrap(<RunRowMenu node={{}} data={data} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "#12 actions" }));
    const open = screen.getByRole("menuitem", { name: "Open" });
    expect(open).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(open);
    expect(context.navigate).toHaveBeenCalledExactlyOnceWith(
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${RUN_ID}`,
    );
  });

  it("goes to the real experiment at the run", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    const context = contextFor(data);
    wrap(<RunRowMenu node={{}} data={data} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "#12 actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open" }));
    expect(context.navigate).toHaveBeenCalledExactlyOnceWith(
      `/dashboard/develop/experiment/${EXPERIMENT_ID}/data?datasetId=${DATASET_ID}&run=${RUN_ID}`,
    );
  });
});

describe("keyboard open, row click and phone Open (openRow)", () => {
  it("opens the run's own page when experiment_id is null, and an experiment-only open has no destination", () => {
    const data = uploadedRun(null);
    expect(openRowUrl(DATASET_ID, data, { allRuns: [data] })).toBe(
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${RUN_ID}`,
    );
    expect(
      openRowUrl(DATASET_ID, data, { experimentOnly: true, allRuns: [data] }),
    ).toBeNull();
  });

  it("opens the real experiment, with the run unless experiment-only", () => {
    const data = uploadedRun(EXPERIMENT_ID);
    expect(openRowUrl(DATASET_ID, data, { allRuns: [data] })).toBe(
      `/dashboard/develop/experiment/${EXPERIMENT_ID}/data?datasetId=${DATASET_ID}&run=${RUN_ID}`,
    );
    expect(
      openRowUrl(DATASET_ID, data, { experimentOnly: true, allRuns: [data] }),
    ).toMatch(
      new RegExp(
        `^/dashboard/develop/experiment/${EXPERIMENT_ID}/\\w+\\?datasetId=${DATASET_ID}$`,
      ),
    );
  });
});
