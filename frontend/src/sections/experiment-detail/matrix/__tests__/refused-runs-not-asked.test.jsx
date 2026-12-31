// A fix run on some of the rows can't be compared with the runs before it.
// The analysis read refuses such a mix (409), and the experiment's own run
// records already say so: no reader of the page asks, and the page says why.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ experiment: null, get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useExperimentDetail: () => ({ data: h.experiment }),
  useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
}));
// The dataset's runs come late (seconds on a large dataset).
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: undefined }),
}));
vi.mock("../../ExperimentRow", () => ({ default: () => null }));
vi.mock("../../ExperimentBar", () => ({ default: () => null }));
vi.mock("../../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("../../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/Experiment/ExternalRunWaitingBanner",
  () => ({ default: () => null }),
);

import ExperimentWrapperView from "../../ExperimentWrapperView";
import ExperimentRunHistory, {
  useExperimentRunHistory,
} from "../../ExperimentRunHistory";
import usePagePair from "../../paths/usePagePair";
import { refusedTogether } from "../comparableRuns";
import { useRootCauses } from "../useMatrixData";

const DATASET = "2d9f674c-fd9a-4f6f-a9c0-e42a6956ca26";
const VERSION = {
  id: "269c53ab-e7f1-4887-8d70-230a8677acae",
  content_hash: "19b63b9bfc8f27524815d391ac283987c9ecf4d5c86dd0cc2114ca37e6ce",
};
// The fields of a run record these readers use, as a server sent them
// (results_catalog.project_run, results_grid.progress_by_run).
const run = (id, ordinal, tries, group, version = VERSION) => ({
  run_id: id,
  dataset_id: DATASET,
  dataset_version_id: version.id,
  dataset_version: version,
  comparison_group: group,
  ordinal,
  label: `#${ordinal}`,
  name: "Describe v1-gpt-4o",
  status: "completed",
  task_kind: "prompt",
  trials: 1,
  progress: {
    status: "Completed",
    unit: "examples",
    total: tries,
    done: tries,
    recorded: tries,
    recorded_unit: "trials",
    trial_total: tries,
  },
});
const FIX = run("21ad507f-9455-5c2c-893c-6f9bce4bced9", 8, 6, "5e637d");
const SEVEN = run("f8c78b7d-8388-59c1-8101-503ba6e9ae89", 7, 40, "d46276");
const FOUR = run("95e0dd1a-8388-59c1-8101-503ba6e9ae89", 4, 40, "d46276");
const OTHER_EVALUATORS = { ...FOUR, comparison_group: "a11ce5" };
const OLD_RECORD = { ...FIX, comparison_group: undefined };
const NO_PLAN = { ...FIX, comparison_group: null };

/** What the Data, Matrix and Paths tabs read of the page's runs. */
function Readers() {
  const runIds = h.experiment.runs.map((r) => r.run_id);
  const pair = usePagePair({
    datasetId: DATASET,
    experimentId: "exp-1",
    runIds,
    search: "",
  });
  useRootCauses({ datasetId: DATASET, runIds, baselineId: pair.baselineId });
  return <output data-testid="candidate">{pair.candidateId}</output>;
}
const open = (runs) => {
  h.experiment = { dataset_id: DATASET, runs };
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter initialEntries={["/experiment/exp-1/paths"]}>
        <Routes>
          <Route
            path="/experiment/:experimentId"
            element={<ExperimentWrapperView />}
          >
            <Route path="paths" element={<Readers />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};
const asked = () =>
  h.get.mock.calls.filter(([url]) =>
    String(url).endsWith(`/${DATASET}/results/analysis/`),
  );
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

beforeEach(() => {
  h.get.mockReset();
  h.get.mockImplementation(() => new Promise(() => {}));
});
afterEach(cleanup);

describe("refusedTogether", () => {
  it.each([
    ["a fix run on some of the rows", [FIX, SEVEN, FOUR], true],
    ["runs of one set-up", [SEVEN, FOUR], false],
    ["one run", [FIX], false],
    ["no runs", [], false],
    // The server compares the evaluators such runs share.
    ["other evaluators only", [SEVEN, OTHER_EVALUATORS], false],
    ["a record from before the field", [OLD_RECORD, SEVEN], false],
    ["a run without its plan", [NO_PLAN, SEVEN], false],
    [
      "another dataset version",
      [SEVEN, run("x", 9, 40, "9", { id: "v2", content_hash: "other" })],
      true,
    ],
    [
      "the same rows uploaded again",
      [SEVEN, { ...FOUR, dataset_version: { ...VERSION, id: "v2" } }],
      false,
    ],
  ])("%s", (_name, runs, refused) => {
    expect(refusedTogether(runs)).toBe(refused);
  });
});

describe("The experiment page after a fix run on some of the rows", () => {
  it("asks for no comparison and still names its candidate", async () => {
    open([FIX, SEVEN, FOUR]);
    expect(await screen.findByTestId("candidate")).toHaveTextContent(
      SEVEN.run_id,
    );
    await settle();
    expect(asked()).toEqual([]);
  });

  it.each([
    ["only the evaluators differ", [SEVEN, FOUR, OTHER_EVALUATORS]],
    ["a record can't tell", [OLD_RECORD, SEVEN, FOUR]],
  ])("asks when %s", async (_name, runs) => {
    open(runs.map((r, i) => ({ ...r, run_id: `run-${i}` })));
    // The comparison, once for the page and its tab, and its causes.
    await waitFor(() => expect(asked()).toHaveLength(2));
  });
});

describe("Run history", () => {
  // eslint-disable-next-line react/prop-types
  const History = ({ runs }) => (
    <ExperimentRunHistory history={useExperimentRunHistory(runs)} />
  );
  const show = (runs) =>
    render(
      <MemoryRouter>
        <History runs={runs} />
      </MemoryRouter>,
    );
  const LINE =
    "#8 isn't compared: the other runs use a different dataset version, trial plan or evaluators.";

  it("says why a run shown alone is not compared", () => {
    show([FIX, SEVEN, FOUR]);
    expect(screen.getByText(LINE)).toBeInTheDocument();
  });

  it("says nothing of it when runs line up or a record can't tell", () => {
    show([SEVEN, FOUR, FIX]);
    expect(screen.queryByText(/isn't compared/)).toBeNull();
    cleanup();
    show([OLD_RECORD, SEVEN, FOUR]);
    expect(screen.queryByText(/isn't compared/)).toBeNull();
    cleanup();
    show([NO_PLAN, SEVEN, FOUR]);
    expect(screen.queryByText(/isn't compared/)).toBeNull();
  });
});
