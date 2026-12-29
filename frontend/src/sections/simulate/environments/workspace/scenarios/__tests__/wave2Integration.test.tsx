import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";

import {
  scenarioFromApi,
  bulkArchiveScenarios,
} from "src/api/simulate-environments/scenarios";
import ScenarioTable from "../ScenarioTable";
import ScenarioDrawer from "../ScenarioDrawer";
import ScenariosStep from "../ScenariosStep";
import {
  TEST_ENV,
  envStateFor,
  makeServerRows,
  renderWithClient,
} from "./scenariosTestUtils";

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal<typeof import("notistack")>();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn(), closeSnackbar: vi.fn() }),
  };
});

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      get: vi.fn(async (url: string) => {
        if (String(url).includes("/named-suites/")) {
          return { data: { suites: mockSuitesState } };
        }
        if (String(url).includes("/scenarios/history/")) {
          return {
            data: {
              results: [
                {
                  id: "run-1",
                  kind: "run",
                  occurred_at: "2026-12-03T10:00:00Z",
                  title: "Run #1",
                  summary: "",
                  actor: { id: "u1", name: "Atharva" },
                  origin: null,
                  version_label: "v1",
                  status: "completed",
                  scenario_count: 3,
                  run_id: "run-1",
                  test_execution_id: "exec-1",
                  run_number: 1,
                  pass_rate: 67,
                  outcome_status: "failed",
                },
              ],
              next_before: null,
              has_more: false,
            },
          };
        }
        if (String(url).includes("/runs/")) {
          return {
            data: {
              scenario_key: "key-0",
              runs: [
                {
                  test_execution_id: "exec-1",
                  run_number: 2,
                  outcome: "flaky",
                  passed_trials: 1,
                  failed_trials: 1,
                  inconclusive_trials: 0,
                  total_trials: 2,
                  suite_version_id: "sv-1",
                  suite_version_label: "v1",
                  agent_version_label: "v1",
                  stale: false,
                  completed_at: "2026-12-03T10:00:00Z",
                  trials: [
                    {
                      trial_index: 1,
                      call_execution_id: "call-1",
                      outcome: "passed",
                      comparable: true,
                    },
                    {
                      trial_index: 2,
                      call_execution_id: "call-2",
                      outcome: "failed",
                      comparable: true,
                    },
                  ],
                },
              ],
              truncated: false,
            },
          };
        }
        if (String(url).includes("/scenario-tags/")) {
          return { data: { tags: ["risk=refund"] } };
        }
        if (String(url).includes("/evidence-imports/")) {
          return { data: [] };
        }
        return { data: {} };
      }),
      post: vi.fn(async (url: string, body: Record<string, unknown>) => {
        if (String(url).includes("/named-suites/")) {
          const created = {
            id: "suite-created-1",
            name: String(body.name || "New suite"),
            description: String(body.description || ""),
            version: 1,
            scenario_keys: Array.isArray(body.scenario_keys)
              ? (body.scenario_keys as string[])
              : [],
            revs: {},
            updated_at: "2026-12-03T10:00:00Z",
          };
          mockSuitesState = [...mockSuitesState, created];
          return { data: created };
        }
        if (String(url).includes("/scenarios/archive/")) {
          return {
            data: {
              archived: ((body.scenario_keys as string[]) || []).map((key) => ({
                scenario_key: key,
                lifecycle: { state: "archived", must_pass: false },
              })),
              skipped: [],
            },
          };
        }
        return { data: {} };
      }),
      patch: vi.fn(async () => ({ data: {} })),
      put: vi.fn(async (url: string, body: Record<string, unknown>) => {
        if (String(url).includes("/quality-review/")) {
          return {
            data: {
              scenario_key: "key-0",
              quality_review: {
                status: body.status,
                note: body.note ?? "",
                reviewed_by: { id: "u1", name: "Atharva" },
                reviewed_at: "2026-12-03T10:00:00Z",
                stale: false,
              },
            },
          };
        }
        return { data: {} };
      }),
      delete: vi.fn(async () => ({ data: null })),
    },
  };
});

vi.mock("src/api/simulate-environments/scenarios", async () => {
  const actual = await vi.importActual<
    typeof import("src/api/simulate-environments/scenarios")
  >("src/api/simulate-environments/scenarios");
  return {
    ...actual,
    listScenarios: vi.fn(),
    amendScenarios: vi.fn(),
    validateScenarios: vi.fn(),
    archiveScenario: vi.fn(),
    restoreScenario: vi.fn(),
    getRunningScenarioValidation: vi.fn(async () => ({ job_id: null })),
    scenarioCoverage: vi.fn(async () => ({
      axes: [],
      per_axis: [],
      rows: [],
      columns: [],
      cells: [],
    })),
  };
});

let mockSuitesState: Array<{
  id: string;
  name: string;
  description: string;
  version: number;
  scenario_keys: string[];
  revs: Record<string, unknown>;
  updated_at: string;
}> = [];

const axios = (await import("src/utils/axios")).default;
const {
  listScenarios,
  amendScenarios,
  archiveScenario,
  getRunningScenarioValidation,
} = await import("src/api/simulate-environments/scenarios");
const { queryScenarioFixture, resetScenarioFixture } = await import(
  "src/api/simulate-environments/_fixtures/scenariosFixtures"
);

const BATCH_MANUAL = {
  id: "batch-manual-1",
  label: "Manual additions",
  source: "manual",
  version_label: "v2",
  added_by: { id: "u1", name: "Arjun Kapoor" },
  added_at: "2026-12-03T09:00:00Z",
};
const BATCH_DERIVED = {
  id: "batch-derived-1",
  label: "Initial build",
  source: "derived",
  version_label: "v1",
  added_by: { id: "u2", name: "Vel" },
  added_at: "2026-12-02T09:00:00Z",
};

const API_ROWS = makeServerRows(3).map((row, index) => ({
  ...row,
  recent_runs:
    index === 0
      ? [
          {
            test_execution_id: "exec-2",
            run_number: 2,
            outcome: "failed",
            passed_trials: 0,
            failed_trials: 2,
            inconclusive_trials: 0,
            total_trials: 2,
            suite_version_id: "sv-1",
            suite_version_label: "v1",
            agent_version_label: "v1",
            stale: false,
            completed_at: "2026-12-03T10:00:00Z",
          },
          {
            test_execution_id: "exec-1",
            run_number: 1,
            outcome: "passed",
            passed_trials: 2,
            failed_trials: 0,
            inconclusive_trials: 0,
            total_trials: 2,
            suite_version_id: "sv-1",
            suite_version_label: "v1",
            agent_version_label: "v1",
            stale: false,
            completed_at: "2026-12-03T09:00:00Z",
          },
        ]
      : [],
  batch: index === 0 ? BATCH_MANUAL : BATCH_DERIVED,
  provenance_source: index === 0 ? "manual" : "derived",
  added_by: index === 0 ? BATCH_MANUAL.added_by : BATCH_DERIVED.added_by,
  added_at: index === 0 ? BATCH_MANUAL.added_at : BATCH_DERIVED.added_at,
  named_suites:
    index === 0
      ? [{ id: "suite-1", name: "Refund gate", version: 2, behind_latest: false }]
      : [],
  quality_review:
    index === 0
      ? {
          status: "looks_good",
          note: "Verified",
          reviewed_by: { id: "u1", name: "Atharva" },
          reviewed_at: "2026-12-03T09:30:00Z",
          stale: false,
        }
      : null,
  lifecycle: {
    state: index === 2 ? "draft" : "active",
    must_pass: index === 0,
    sources: [],
    negative_controls: [],
  },
}));

const VERSIONED_ENV = {
  ...TEST_ENV,
  versioning: { enabled: true },
};

function renderWithQuery(ui: ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderWithClient(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  resetScenarioFixture();
  mockSuitesState = [
    {
      id: "suite-1",
      name: "Refund gate",
      description: "",
      version: 2,
      scenario_keys: [API_ROWS[0].scenario_key],
      revs: {},
      updated_at: "2026-12-03T09:00:00Z",
    },
  ];
  vi.mocked(listScenarios).mockImplementation(
    async (_jobId: string, params: Record<string, unknown> = {}) => {
      let scopedRows = API_ROWS;
      if (params.named_suite_id === "suite-1") {
        scopedRows = [API_ROWS[0]];
      }
      const response = queryScenarioFixture(params, scopedRows);
      return {
        ...response,
        lifecycle_counts: {
          proved: 2,
          kept_as_written: 0,
          not_proved: 1,
        },
        must_pass_summary: {
          total: 1,
          not_protected: 1,
          failing_now: 1,
          not_proved: 1,
          unrun: 0,
        },
        scenario_editing: {
          ...response.scenario_editing,
          editable_fields: [
            ...(response.scenario_editing?.editable_fields || []),
            "must_pass",
          ],
        },
      };
    },
  );
  vi.mocked(amendScenarios).mockResolvedValue({
    receipts: API_ROWS.map((row) => ({
      scenario: row.name,
      outcome: "applied",
      why: "",
    })),
  });
  vi.mocked(archiveScenario).mockResolvedValue({
    scenario_key: API_ROWS[2].scenario_key,
    lifecycle: { ...API_ROWS[2].lifecycle, state: "archived" },
  });
});

describe("Wave 2 API mapper & bulk archive", () => {
  it("maps recent_runs, batch, named_suites, quality_review, and provenance fields in scenarioFromApi", () => {
    const mapped = scenarioFromApi(API_ROWS[0]);
    expect(mapped.recentRuns).toHaveLength(2);
    expect(mapped.batch).toEqual(BATCH_MANUAL);
    expect(mapped.namedSuites).toEqual([
      { id: "suite-1", name: "Refund gate", version: 2, behind_latest: false },
    ]);
    expect(mapped.qualityReview?.status).toBe("looks_good");
    expect(mapped.provenanceSource).toBe("manual");
    expect(mapped.addedBy).toEqual(BATCH_MANUAL.added_by);
    expect(mapped.addedAt).toBe(BATCH_MANUAL.added_at);
  });

  it("posts bulkArchiveScenarios to /scenarios/archive/", async () => {
    await bulkArchiveScenarios("env-1", {
      scenarioKeys: ["key-0", "key-1"],
      reason: "Outdated",
    });
    expect(axios.post).toHaveBeenCalledWith(
      expect.stringContaining("/harness-environments/env-1/scenarios/archive/"),
      { scenario_keys: ["key-0", "key-1"], reason: "Outdated" },
    );
  });
});

describe("Wave 2 Table & Drawer mounting", () => {
  it("renders Suites and Recent runs columns in ScenarioTable", () => {
    const mappedRows = API_ROWS.map(scenarioFromApi);
    renderWithQuery(
      <ScenarioTable
        rows={mappedRows}
        selectedIds={[]}
        onSelectionChange={vi.fn()}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("columnheader", { name: "Suites" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("columnheader", { name: "Recent runs" }),
    ).toBeInTheDocument();
    expect(screen.getByText("1 suite")).toBeInTheDocument();
    expect(screen.getAllByTestId("recent-runs-dots")).toHaveLength(1);
  });

  it("mounts TrialsByRunPanel, namedSuites, and qualityReview badge in ScenarioDrawer", async () => {
    const mappedRow = scenarioFromApi(API_ROWS[0]);
    renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />,
    );

    const trialsPanel = await screen.findByTestId("trials-by-run-panel");
    expect(trialsPanel).toBeInTheDocument();
    expect(await within(trialsPanel).findByText("Run 2")).toBeInTheDocument();
    expect(screen.getByText("Refund gate")).toBeInTheDocument();
    expect(screen.getByText("Looks good")).toBeInTheDocument();
  });
});

describe("Wave 2 ScenariosStep full integration", () => {
  it("mounts GroupsBar, MustPassProtectionBar, collapsible Batches, History drawer, NeedsReview + QualityReview, and Organise Archive/Promote", async () => {
    renderWithClient(
      <ScenariosStep
        env={VERSIONED_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    // 1. GroupsBar + filtering by named_suite_id
    const suitesBar = await screen.findByTestId("scenarios-suites-bar");
    expect(suitesBar).toBeInTheDocument();
    const suitePill = await within(suitesBar).findByRole("button", {
      name: /Refund gate\s+1/,
    });
    fireEvent.click(suitePill);
    await waitFor(() =>
      expect(listScenarios).toHaveBeenCalledWith(
        VERSIONED_ENV.id,
        expect.objectContaining({ named_suite_id: "suite-1" }),
        { signal: expect.any(AbortSignal) },
      ),
    );
    fireEvent.click(within(suitesBar).getByRole("button", { name: /All scenarios/ }));

    // 2. MustPassProtectionBar
    const protectionBar = screen.getByTestId("must-pass-protection-bar");
    expect(within(protectionBar).getByText(/Must-pass 1/)).toBeInTheDocument();
    expect(
      within(protectionBar).getByText(/1 not protected/),
    ).toBeInTheDocument();
    expect(
      within(protectionBar).getByText(/1 must-pass failing now/),
    ).toBeInTheDocument();

    // 3. Collapsible per-scenario Batch containers
    const manualBatch = await screen.findByTestId(
      `scenario-batch-container-${BATCH_MANUAL.id}`,
    );
    expect(manualBatch).toBeInTheDocument();
    fireEvent.click(
      within(manualBatch).getByRole("button", { name: "Hide 1" }),
    );
    expect(
      within(manualBatch).getByRole("button", { name: "Show 1 scenario" }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(manualBatch).getByRole("button", { name: "Show 1 scenario" }),
    );

    // 4. History drawer
    fireEvent.click(screen.getByRole("button", { name: /History/i }));
    expect(await screen.findByText("Scenario history")).toBeInTheDocument();
    fireEvent.keyDown(document.activeElement || document.body, {
      key: "Escape",
    });

    // 5. Suites modal
    fireEvent.click(screen.getByRole("button", { name: "Suites" }));
    expect(
      await screen.findByRole("tab", { name: /Suites/ }),
    ).toBeInTheDocument();
    const suitesDialog = screen.getByRole("dialog");
    const closeBtn = within(suitesDialog).queryByRole("button", {
      name: /close/i,
    });
    if (closeBtn) {
      fireEvent.click(closeBtn);
    } else {
      fireEvent.keyDown(suitesDialog, { key: "Escape" });
    }
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // 6. Needs review + Quality review drawer
    fireEvent.click(screen.getByRole("button", { name: /Needs review/i }));
    expect(await screen.findByText("1 to rewrite")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByTestId("needs-review-row-quality-review")).getByRole(
        "button",
        { name: "Review" },
      ),
    );
    expect(
      await screen.findByTestId(`quality-row-${API_ROWS[0].scenario_key}`),
    ).toBeInTheDocument();
    fireEvent.keyDown(document.activeElement || document.body, {
      key: "Escape",
    });

    // 7. Organise -> Archive bulk flow
    const checkboxes = screen.getAllByRole("checkbox");
    fireEvent.click(checkboxes[1]);
    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    fireEvent.click(screen.getByRole("button", { name: /^Archive/ }));
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/scenarios/archive/"),
        expect.objectContaining({
          scenario_keys: expect.any(Array),
        }),
      ),
    );
  });

  it("opens confirmation dialog when Archive… is clicked from the row kebab menu", async () => {
    renderWithClient(
      <ScenariosStep
        env={VERSIONED_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[2].name);
    fireEvent.click(
      screen.getByRole("button", {
        name: `More actions for ${API_ROWS[2].name}`,
      }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive…" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: /^Archive/,
      }),
    );
    await waitFor(() => expect(archiveScenario).toHaveBeenCalledTimes(1));
  });
});

describe("Benchmark-imported environments in ScenariosStep", () => {
  const BENCHMARK_ENV = {
    ...VERSIONED_ENV,
    benchmarkRelease: { isLocked: true, repeats: 0 },
  };

  it("keeps quality review in Needs review but drops the not-proved count and the validation poll", async () => {
    renderWithClient(
      <ScenariosStep
        env={BENCHMARK_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[2].name);
    expect(screen.getByText("Graded by the benchmark")).toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", {
        name: /^(Needs review|Quality review)/,
      }),
    );
    expect(
      await screen.findByTestId("needs-review-row-quality-review"),
    ).toBeInTheDocument();
    expect(screen.queryByText("1 to rewrite")).toBeNull();
    expect(getRunningScenarioValidation).not.toHaveBeenCalled();
  });

  it("still polls a running validation for a versioned environment that is not a benchmark", async () => {
    renderWithClient(
      <ScenariosStep
        env={VERSIONED_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[2].name);
    await waitFor(() =>
      expect(getRunningScenarioValidation).toHaveBeenCalledWith(
        VERSIONED_ENV.id,
        { signal: expect.any(AbortSignal) },
      ),
    );
  });
});
