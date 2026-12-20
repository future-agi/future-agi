import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { render } from "src/utils/test-utils";
import { benchmarkImportFromApi } from "src/api/harness/publicBenchmarks.adapters";
import {
  AboutThisImport,
  ImportOutcomeSummary,
  ImportScopeSummary,
} from "../ImportExplainer";
import { lockProgressCopyOf, parityProgressCopyOf } from "../benchmarkCopy";
import { aboutImportOf } from "../importExplainerCopy";

const BENCHMARK = {
  id: "tau-bench",
  name: "τ-bench",
  graderKind: "tau_bench_db_hash",
  graderLabel: null,
  upstreamTotalTasks: 80,
  testOnly: false,
  defaultSplits: { train: 40, validation: 0, test: 40 },
  availableRevisions: [{ revision: "abc123", label: "v1.2" }],
  subsetPresets: [
    {
      id: "s20",
      label: "Subset · 20",
      size: 20,
      splits: { train: 0, test: 20 },
    },
  ],
  upstreamRuntimeConfig: { max_turns: 50, timeout_seconds: 300 },
};

const importOf = (overrides = {}) =>
  benchmarkImportFromApi({
    id: "imp-1",
    upstream: "sierra-research/tau-bench",
    upstream_revision: "abc123",
    grader_kind: "tau_bench_db_hash",
    world_runtime: "tau_bench_world",
    is_subset: false,
    selected_task_count: 80,
    upstream_total_tasks: 80,
    runtime_config: { max_turns: 50, timeout_seconds: 300 },
    parity: { is_matched: true, matched: 20, total: 20 },
    ...overrides,
  });

const aboutPanel = () =>
  screen.getByRole("region", { name: "About this import" });

describe("ImportOutcomeSummary (benchmark pick)", () => {
  it("names the environment, the grader and the locked release", () => {
    render(<ImportOutcomeSummary benchmark={BENCHMARK} />);
    expect(
      screen.getByText("Environment with its 80 tasks"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Graded by its own grader (τ-bench DB-hash grader)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Locked release, so scores stay comparable"),
    ).toBeInTheDocument();
  });
});

describe("ImportScopeSummary (task selection)", () => {
  it("shows version, split and all tasks", () => {
    render(
      <ImportScopeSummary
        benchmark={BENCHMARK}
        revision="abc123"
        taskSelectionMode="all"
        subsetCount={20}
      />,
    );
    const summary = screen.getByTestId("import-scope-summary");
    expect(summary).toHaveTextContent("Version: v1.2");
    expect(summary).toHaveTextContent("Split: Train and test splits");
    expect(summary).toHaveTextContent("Tasks: All 80 tasks");
  });

  it("says test split when all tasks come from the test split", () => {
    render(
      <ImportScopeSummary
        benchmark={{
          ...BENCHMARK,
          upstreamTotalTasks: 115,
          defaultSplits: { train: 500, validation: 0, test: 115 },
        }}
        revision="abc123"
        taskSelectionMode="all"
        subsetCount={20}
      />,
    );
    const summary = screen.getByTestId("import-scope-summary");
    expect(summary).toHaveTextContent("Split: Test split");
    expect(summary).toHaveTextContent("Tasks: All 115 tasks");
  });

  it("labels a subset as a subset with its own split", () => {
    render(
      <ImportScopeSummary
        benchmark={BENCHMARK}
        revision="abc123"
        taskSelectionMode="subset"
        subsetCount={20}
      />,
    );
    const summary = screen.getByTestId("import-scope-summary");
    expect(summary).toHaveTextContent("Split: Test split");
    expect(summary).toHaveTextContent("Tasks: Subset · 20 of 80 tasks");
  });
});

describe("import progress steps", () => {
  it("uses plain-language steps, no vendor names", () => {
    expect(parityProgressCopyOf("queued")).toBe(
      "Step 1 of 4 · Adapting tasks…",
    );
    expect(parityProgressCopyOf("admitted")).toBe(
      "Step 2 of 4 · Setting up graders…",
    );
    expect(parityProgressCopyOf("running")).toBe(
      "Step 3 of 4 · Preparing the run environment…",
    );
    expect(lockProgressCopyOf("running")).toBe(
      "Step 4 of 4 · Building the environment…",
    );
  });
});

describe("AboutThisImport", () => {
  it("says nothing differs for a full, matching import", () => {
    render(<AboutThisImport importDetail={importOf()} benchmark={BENCHMARK} />);
    const panel = aboutPanel();
    expect(
      within(panel).getByText("τ-bench DB-hash grader (benchmark's own)"),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText(
        "80 tasks from sierra-research/tau-bench @ abc123, set up to run in a sandbox",
      ),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText("None. Scores compare with published results."),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText("Next: connect your agent on the environment."),
    ).toBeInTheDocument();
  });

  it("names a subset", () => {
    render(
      <AboutThisImport
        importDetail={importOf({
          is_subset: true,
          subset_label: "Subset · 20 of 80 tasks",
          selected_task_count: 20,
        })}
        benchmark={BENCHMARK}
      />,
    );
    const panel = aboutPanel();
    expect(
      within(panel).getByText("Scores may not match published results."),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText(
        "Subset · 20 of 80 tasks — scores are for this subset, not the full benchmark",
      ),
    ).toBeInTheDocument();
  });

  it("names tasks that couldn't be adapted", () => {
    render(
      <AboutThisImport
        importDetail={importOf({
          selected_task_count: 76,
          unadapted_tasks: [
            { task: "t-01", reason: "needs network" },
            "t-02",
            "t-03",
            "t-04",
          ],
        })}
        benchmark={BENCHMARK}
      />,
    );
    expect(
      within(aboutPanel()).getByText(
        "4 tasks couldn't be adapted, left out: t-01, t-02, t-03 and 1 more",
      ),
    ).toBeInTheDocument();
  });

  it("infers dropped tasks when a full import has fewer tasks than upstream", () => {
    const about = aboutImportOf(
      importOf({ selected_task_count: 77 }),
      BENCHMARK,
    );
    expect(about.differences.map((item) => item.text)).toContain(
      "3 of 80 tasks couldn't be adapted, left out",
    );
  });

  it("names a substituted grader and changed run limits", () => {
    const about = aboutImportOf(
      importOf({
        runtime_config: { max_turns: 30, timeout_seconds: 300 },
        grader_substitutions: [
          {
            original: "GPT-4 judge",
            used: "Pinned judge",
            reason: "model retired",
          },
        ],
      }),
      BENCHMARK,
    );
    const texts = about.differences.map((item) => item.text);
    expect(texts).toContain(
      "Grader swapped: Pinned judge for GPT-4 judge (model retired)",
    );
    expect(texts).toContain("Max turns: 30 here, 50 upstream");
  });
});
