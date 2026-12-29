// One leaderboard run's results (Open full results): the run bar names the
// page as this run's results, with no `Runs` label and no run
// chip whose index (`#3`) clashes with the board rank in the heading, and
// offers one whole button to compare the run with others. Every other
// results view keeps its run bar as it was.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import RunBar from "../RunBar";

vi.mock("src/api/develop/experiment-run-actions", async (importOriginal) => ({
  ...(await importOriginal()),
  stopRuns: async () => ({ status: 200, data: { status: true, result: {} } }),
  resumeRuns: async () => ({ status: 202, data: { status: true, result: {} } }),
}));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({ data: null }),
  useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
  usePinBaseline: () => ({ mutate: () => {} }),
  useUnpinBaseline: () => ({ mutate: () => {} }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "ds", name: "Tickets" }],
  }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: () => ({ data: { rows: [] } }),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { view: true, download: true, edit: true, run: true, manage: false },
    reason: () => null,
    ask: [],
    isLoading: false,
    view: null,
  }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x?iterate=1",
}));
// The shared picker's trigger, by its label.
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: ({ label }) => <button type="button">{label}</button>,
}));
vi.mock("src/sections/common/Runs/BaselinePicker", () => ({
  default: () => <button type="button">Baseline</button>,
}));
vi.mock("../RunDetailsPopover", () => ({ default: () => null }));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));

const upload = {
  run_id: "run-3",
  experiment_id: null,
  experiment_name: null,
  dataset_id: "ds",
  ordinal: 3,
  label: "#3",
  name: "Upload",
  status: "Completed",
  progress: { total: 10, done: 10, errors: 0 },
};

// A phone-width viewport answers the `sm and down` query; nothing else.
function viewport(phone) {
  window.matchMedia.mockImplementation((query) => ({
    matches: phone && /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

function renderBar(extra = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/dashboard/develop/ds/compare/data"]}>
        <RunBar
          datasetId="ds"
          mode="compare"
          runs={[upload]}
          colors={{}}
          baselineId="run-3"
          onBaselineChange={() => {}}
          onAddRuns={() => {}}
          onRemoveRun={() => {}}
          {...extra}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  viewport(false);
});

describe.each([
  ["desktop", false],
  ["phone", true],
])("one leaderboard run's run bar at %s width", (_, phone) => {
  it("names the run's results, with no run label or run chip", () => {
    viewport(phone);
    renderBar({ boardRun: true });
    expect(screen.getByText("Results of this run")).toBeInTheDocument();
    expect(screen.queryByText("Runs")).toBeNull();
    expect(screen.queryByText(/#3/)).toBeNull();
    expect(screen.queryByText("Upload")).toBeNull();
    expect(screen.queryByLabelText("#3 menu")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add runs" })).toBeNull();
  });

  it("offers one whole button to compare with other runs", () => {
    viewport(phone);
    renderBar({ boardRun: true });
    const compare = screen.getByRole("button", {
      name: "Compare with other runs",
    });
    expect(compare.closest("[data-qa-runbar-scroll]")).toBeNull();
    const group = screen.getByRole("group", {
      name: "Compare this run with other runs",
    });
    expect(group).toContainElement(compare);
    expect(group).toHaveStyle({ flexShrink: "0", whiteSpace: "nowrap" });
  });

  it("keeps the run bar of every other results view", () => {
    viewport(phone);
    renderBar();
    expect(screen.getByText("Runs")).toBeInTheDocument();
    expect(screen.getByLabelText("#3 menu")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Add runs" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("group", { name: "Add runs to compare" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Results of this run")).toBeNull();
  });
});
