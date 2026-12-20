import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import DatasetTestMode from "../DatasetTestMode";
import DatasetPreviewRankNotice from "../DatasetPreviewRankNotice";
import { EVAL_TASK_DATASET_SOURCE_URL } from "src/sections/tasks/datasetSourceApi";
import LeaderboardTable from "src/sections/common/Leaderboards/LeaderboardTable";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("../useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../EvalResultDisplay", () => ({
  default: ({ result }) => (
    <div data-testid="eval-result-display">Score: {String(result?.output)}</div>
  ),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET_ID = "44444444-4444-4444-8444-444444444444";
const TEMPLATE_ID = "55555555-5555-4555-8555-555555555555";
const CUSTOM_EVAL_CONFIG_ID = "77777777-7777-4777-8777-777777777777";
const PROJECT_ID = "99999999-9999-4999-8999-999999999999";
const RUN_ID = "66666666-6666-4666-8666-666666666666";
const METRIC_KEY = "eval:answer_quality";

const PROMOTE_URL = endpoints.develop.w5.promotePreviewRun(DATASET_ID);

function baseGetMock(extraHandler) {
  return async (url, config) => {
    if (extraHandler) {
      const handled = await extraHandler(url, config);
      if (handled !== undefined) return handled;
    }
    if (url === endpoints.develop.getDatasetDetail(DATASET_ID)) {
      return {
        data: {
          result: {
            column_config: [
              { id: "col-input", name: "input", data_type: "text" },
            ],
            table: [
              {
                "col-input": {
                  cell_id: "cell-1",
                  cell_value: "Hello world",
                },
              },
            ],
            metadata: { total_rows: 1 },
          },
        },
      };
    }
    return {
      data: {
        status: true,
        result: { datasets: [{ id: DATASET_ID, name: "Support QA" }] },
      },
    };
  };
}

describe("DatasetTestMode preview clarity and promote-to-ranked-run flow", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("promotes directly to a persisted ExperimentRun endpoint (never EvalTask dataset-source) and links to the dataset run and leaderboards", async () => {
    axios.get.mockImplementation(baseGetMock());
    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.92, reason: "Strong" } },
        };
      }
      if (url === PROMOTE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              run_id: RUN_ID,
              ordinal: 1,
              label: "#1",
              name: "Support QA ranked run",
              status: "completed",
              dataset_id: DATASET_ID,
              dataset_version_id: "11111111-1111-4111-8111-111111111111",
              evaluator_metric_id: "22222222-2222-4222-8222-222222222222",
              evaluator_version_id: "33333333-3333-4333-8333-333333333333",
              metric_key: METRIC_KEY,
              app_url: `/dashboard/develop/${DATASET_ID}/compare/data?runs=${RUN_ID}`,
              persisted_score: 0.84,
              progress: {
                status: "completed",
                total_rows: 1,
                scored_rows: 1,
                failed_rows: 0,
                pending_rows: 0,
                percent_complete: 100,
              },
            },
          },
        };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    const ref = React.createRef();
    render(
      <DatasetTestMode
        ref={ref}
        templateId={TEMPLATE_ID}
        initialDatasetId={DATASET_ID}
        variables={["input"]}
      />,
    );

    await screen.findByTitle("Hello world");
    const notice = screen.getByTestId("dataset-preview-rank-notice");
    expect(notice).toHaveTextContent(/not ranked on leaderboards/i);
    expect(notice).toHaveTextContent(
      /local preview scores are not copied to leaderboards/i,
    );
    expect(
      screen.queryByTestId("promote-preview-to-ranked-run"),
    ).not.toBeInTheDocument();

    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest();
    });

    await screen.findByTestId("eval-result-display");
    const promoteBtn = screen.getByTestId("promote-preview-to-ranked-run");
    expect(promoteBtn).toBeEnabled();
    expect(screen.getByTestId("open-dataset-experiments-link")).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}?tab=experiments&evalTemplateId=${TEMPLATE_ID}`,
    );
    expect(screen.getByTestId("open-leaderboards-link")).toHaveAttribute(
      "href",
      paths.dashboard.leaderboards,
    );
    expect(paths.dashboard.leaderboards).toBe(
      "/dashboard/develop/leaderboards",
    );

    fireEvent.click(promoteBtn);

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        PROMOTE_URL,
        expect.objectContaining({
          eval_template_id: TEMPLATE_ID,
          column_mapping: { input: "input" },
        }),
      ),
    );

    // Must never post to legacy EvalTask dataset-source endpoint or send local preview score
    expect(axios.post).not.toHaveBeenCalledWith(
      EVAL_TASK_DATASET_SOURCE_URL,
      expect.anything(),
    );
    const promoteCall = axios.post.mock.calls.find(([u]) => u === PROMOTE_URL);
    expect(promoteCall[1]).not.toHaveProperty("preview_score");
    expect(promoteCall[1]).not.toHaveProperty("score");

    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent("#1");
    expect(confirmation).toHaveTextContent(RUN_ID);
    expect(confirmation).toHaveTextContent(/status completed/i);
    expect(confirmation).toHaveTextContent(/1\/1 rows scored/i);
    expect(confirmation).toHaveTextContent(/persisted score 0\.84/i);
    expect(confirmation).toHaveTextContent(
      /local preview score 0\.92 was not copied/i,
    );

    expect(screen.getByTestId("promoted-run-view-link")).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}/compare/data?runs=${RUN_ID}`,
    );
    expect(
      screen.getByTestId("promoted-run-leaderboards-link"),
    ).toHaveAttribute("href", paths.dashboard.leaderboards);
  });

  it("supports promoting with customEvalConfigId when templateId is omitted", async () => {
    axios.post.mockImplementation(async (url) => {
      if (url === PROMOTE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              run_id: RUN_ID,
              ordinal: 3,
              label: "#3",
              name: "Support QA ranked run",
              status: "completed",
              dataset_id: DATASET_ID,
              persisted_score: 0.77,
              progress: {
                status: "completed",
                total_rows: 2,
                scored_rows: 2,
                failed_rows: 0,
                pending_rows: 0,
                percent_complete: 100,
              },
            },
          },
        };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        customEvalConfigId={CUSTOM_EVAL_CONFIG_ID}
        result={{ output: 0.99 }}
        mapping={{ input: "prompt_text" }}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        PROMOTE_URL,
        expect.objectContaining({
          custom_eval_config_id: CUSTOM_EVAL_CONFIG_ID,
          column_mapping: { input: "prompt_text" },
        }),
      ),
    );
    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent("#3");
    expect(confirmation).toHaveTextContent(/persisted score 0\.77/i);
  });

  it("refuses promotion when neither templateId nor customEvalConfigId is provided", async () => {
    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId="   "
        result={{ output: 0.8 }}
        mapping={{ input: "prompt_text" }}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(
      /without an evaluation template or evaluation config/i,
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("invokes onPromoteToRankedRun callback with resolved payload when provided", async () => {
    const onPromoteToRankedRun = vi.fn().mockResolvedValue({
      run_id: RUN_ID,
      ordinal: 2,
      label: "#2",
      persisted_score: 0.88,
      progress: { status: "completed", total_rows: 2, scored_rows: 2 },
    });

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId={TEMPLATE_ID}
        projectId={PROJECT_ID}
        result={{ output: 0.91 }}
        mapping={{ input: "prompt_text" }}
        onPromoteToRankedRun={onPromoteToRankedRun}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(onPromoteToRankedRun).toHaveBeenCalledWith(
        expect.objectContaining({
          dataset_id: DATASET_ID,
          eval_template_id: TEMPLATE_ID,
          column_mapping: { input: "prompt_text" },
          previewScore: "0.91",
        }),
      ),
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("sends dataset column display names (never backend column UUIDs) in column_mapping when promoting a run", async () => {
    const COL_UUID = "col-uuid-123";
    const COL_NAME = "prompt_text";

    axios.get.mockImplementation(async (url) => {
      if (url === endpoints.develop.getDatasetDetail(DATASET_ID)) {
        return {
          data: {
            result: {
              column_config: [
                { id: COL_UUID, name: COL_NAME, data_type: "text" },
              ],
              table: [
                {
                  [COL_UUID]: {
                    cell_id: "cell-1",
                    cell_value: "How do I reset my password?",
                  },
                },
              ],
              metadata: { total_rows: 1 },
            },
          },
        };
      }
      return {
        data: {
          status: true,
          result: { datasets: [{ id: DATASET_ID, name: "Support QA" }] },
        },
      };
    });

    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.95, reason: "Accurate" } },
        };
      }
      if (url === PROMOTE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              run_id: RUN_ID,
              ordinal: 1,
              label: "#1",
              status: "completed",
              persisted_score: 0.9,
              progress: {
                status: "completed",
                total_rows: 1,
                scored_rows: 1,
                failed_rows: 0,
                pending_rows: 0,
                percent_complete: 100,
              },
            },
          },
        };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    const ref = React.createRef();
    render(
      <DatasetTestMode
        ref={ref}
        templateId={TEMPLATE_ID}
        initialDatasetId={DATASET_ID}
        variables={["input"]}
        initialMapping={{ input: COL_NAME }}
      />,
    );

    await screen.findByTitle("How do I reset my password?");
    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest();
    });
    await screen.findByTestId("eval-result-display");

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        PROMOTE_URL,
        expect.objectContaining({
          eval_template_id: TEMPLATE_ID,
          column_mapping: { input: COL_NAME },
        }),
      ),
    );
    const promoteCall = axios.post.mock.calls.find(([u]) => u === PROMOTE_URL);
    expect(promoteCall[1].column_mapping).toEqual({ input: COL_NAME });
    expect(promoteCall[1].column_mapping.input).not.toBe(COL_UUID);
  });

  it("resolves ID-keyed column_mapping values to column names inside DatasetPreviewRankNotice and renders the promoted run contract in LeaderboardTable", async () => {
    const COL_UUID = "col-uuid-123";
    const COL_NAME = "prompt_text";

    axios.post.mockImplementation(async (url) => {
      if (url === PROMOTE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              run_id: RUN_ID,
              ordinal: 1,
              label: "#1",
              name: "Support QA ranked run",
              status: "completed",
              dataset_id: DATASET_ID,
              metric_key: METRIC_KEY,
              persisted_score: 0.85,
              progress: {
                status: "completed",
                total_rows: 2,
                scored_rows: 2,
                failed_rows: 0,
                pending_rows: 0,
                percent_complete: 100,
              },
            },
          },
        };
      }
      throw new Error(`Unexpected POST ${url}`);
    });

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId={TEMPLATE_ID}
        result={{ output: 0.91 }}
        mapping={{ input: COL_UUID }}
        columns={[{ id: COL_UUID, name: COL_NAME, data_type: "text" }]}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        PROMOTE_URL,
        expect.objectContaining({
          eval_template_id: TEMPLATE_ID,
          column_mapping: { input: COL_NAME },
        }),
      ),
    );

    // Verify the promoted ExperimentRun contract renders cleanly as rank #1 in LeaderboardTable
    const promotedRow = {
      rank: 1,
      run_id: RUN_ID,
      label: "#1",
      name: "Support QA ranked run",
      experiment_id: null,
      experiment_name: null,
      dataset_id: DATASET_ID,
      dataset: "Support QA",
      tags: [],
      status: "completed",
      created_at: "2026-12-19T00:00:00Z",
      values: { [METRIC_KEY]: 0.85 },
      n: { [METRIC_KEY]: 2 },
    };

    render(
      <LeaderboardTable
        board={{
          definition: {
            id: "board-1",
            name: "Support QA Leaderboard",
            dataset_ids: [DATASET_ID],
            sort: { column: METRIC_KEY, dir: "desc" },
          },
          datasets: [{ id: DATASET_ID, name: "Support QA" }],
          columns: [
            {
              key: METRIC_KEY,
              label: "Answer Quality",
              kind: "eval",
              higher_is_better: true,
            },
          ],
          rows: [promotedRow],
          unranked: [],
        }}
        onOpenRun={vi.fn()}
      />,
    );

    const leaderboardRow = screen.getByTestId("leaderboard-row");
    expect(leaderboardRow).toHaveAttribute("data-run-id", RUN_ID);
    expect(screen.getByLabelText("Rank 1")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Support QA ranked run" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}/compare/data?runs=${RUN_ID}`,
    );
    expect(leaderboardRow).toHaveTextContent("0.9");
  });
});
