import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import DatasetTestMode from "../DatasetTestMode";
import DatasetPreviewRankNotice from "../DatasetPreviewRankNotice";
import { EVAL_TASK_DATASET_SOURCE_URL } from "src/sections/tasks/datasetSourceApi";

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
const CREATED_EVAL_CONFIG_ID = "88888888-8888-4888-8888-888888888888";
const PROJECT_ID = "99999999-9999-4999-8999-999999999999";
const RUN_ID = "66666666-6666-4666-8666-666666666666";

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

  it("resolves workspace CustomEvalConfig id, sends it (not templateId), and distinguishes persisted task progress from local preview score", async () => {
    axios.get.mockImplementation(
      baseGetMock(async (url, config) => {
        if (url === endpoints.project.createEvalTaskConfig()) {
          expect(config?.params).toEqual({ eval_template_id: TEMPLATE_ID });
          return {
            data: {
              results: [
                {
                  id: CUSTOM_EVAL_CONFIG_ID,
                  eval_template: TEMPLATE_ID,
                  project: PROJECT_ID,
                  name: "Support QA Eval",
                },
              ],
            },
          };
        }
        return undefined;
      }),
    );

    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.92, reason: "Strong" } },
        };
      }
      if (url === EVAL_TASK_DATASET_SOURCE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              name: "Support QA ranked run",
              source_type: "dataset",
              dataset_source: {
                source_type: "dataset",
                dataset_id: DATASET_ID,
                dataset_name: "Support QA",
                column_mapping: { input: "input" },
              },
              progress: {
                source_type: "dataset",
                dataset_id: DATASET_ID,
                dataset_name: "Support QA",
                total_rows: 1,
                scored_rows: 1,
                failed_rows: 0,
                pending_rows: 0,
                percent_complete: 100,
                status: "completed",
                newly_scored_rows: 1,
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
    expect(
      screen.getByTestId("open-dataset-experiments-link"),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}?tab=experiments&evalTemplateId=${TEMPLATE_ID}`,
    );

    fireEvent.click(promoteBtn);

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        EVAL_TASK_DATASET_SOURCE_URL,
        expect.objectContaining({
          dataset_id: DATASET_ID,
          project: PROJECT_ID,
          evals: [CUSTOM_EVAL_CONFIG_ID],
          column_mapping: { input: "input" },
          run_immediately: true,
        }),
      ),
    );

    // Must never send raw templateId in evals
    const datasetSourceCall = axios.post.mock.calls.find(
      ([u]) => u === EVAL_TASK_DATASET_SOURCE_URL,
    );
    expect(datasetSourceCall[1].evals).not.toContain(TEMPLATE_ID);

    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent(CUSTOM_EVAL_CONFIG_ID);
    expect(confirmation).toHaveTextContent(/status completed/i);
    expect(confirmation).toHaveTextContent(/1\/1 rows scored/i);
    expect(confirmation).toHaveTextContent(
      /local preview score \(0\.92\) is not persisted/i,
    );
  });

  it("creates a workspace CustomEvalConfig when none exists for the template before creating the dataset task", async () => {
    axios.get.mockImplementation(
      baseGetMock(async (url) => {
        if (url === endpoints.project.createEvalTaskConfig()) {
          return { data: { results: [] } };
        }
        if (url === endpoints.project.listProjects()) {
          return {
            data: {
              status: true,
              result: { projects: [{ id: PROJECT_ID, name: "Observe Main" }] },
            },
          };
        }
        return undefined;
      }),
    );

    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.88, reason: "Good" } },
        };
      }
      if (url === endpoints.project.createEvalTaskConfig()) {
        return {
          data: { status: true, result: { id: CREATED_EVAL_CONFIG_ID } },
        };
      }
      if (url === EVAL_TASK_DATASET_SOURCE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              name: "Support QA ranked run",
              source_type: "dataset",
              progress: {
                status: "running",
                total_rows: 10,
                scored_rows: 2,
                failed_rows: 0,
                pending_rows: 8,
                percent_complete: 20,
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
    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest();
    });
    await screen.findByTestId("eval-result-display");

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        endpoints.project.createEvalTaskConfig(),
        expect.objectContaining({
          project: PROJECT_ID,
          eval_template: TEMPLATE_ID,
          mapping: { input: "input" },
        }),
      ),
    );

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        EVAL_TASK_DATASET_SOURCE_URL,
        expect.objectContaining({
          dataset_id: DATASET_ID,
          project: PROJECT_ID,
          evals: [CREATED_EVAL_CONFIG_ID],
          run_immediately: true,
        }),
      ),
    );

    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent(CREATED_EVAL_CONFIG_ID);
    expect(confirmation).toHaveTextContent(/status running \(2\/10 rows scored\)/i);
  });

  it("refuses to send templateId as CustomEvalConfig id when no workspace eval config can be resolved or created", async () => {
    axios.get.mockImplementation(
      baseGetMock(async (url) => {
        if (url === endpoints.project.createEvalTaskConfig()) {
          return { data: { results: [] } };
        }
        if (url === endpoints.project.listProjects()) {
          return { data: { status: true, result: { projects: [] } } };
        }
        return undefined;
      }),
    );

    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.75, reason: "Ok" } },
        };
      }
      throw new Error(`Should not POST ${url}`);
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
    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest();
    });
    await screen.findByTestId("eval-result-display");

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(axios.post).not.toHaveBeenCalledWith(
      EVAL_TASK_DATASET_SOURCE_URL,
      expect.anything(),
    );
  });

  it("refuses templateId-less and blank-templateId promotion without a workspace CustomEvalConfig and never posts to dataset-source", async () => {
    axios.post.mockImplementation(async (url) => {
      throw new Error(`Should not POST ${url}`);
    });
    axios.get.mockImplementation(async (url) => {
      throw new Error(`Should not GET ${url}`);
    });

    const { rerender } = render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        result={{ output: 0.81 }}
        mapping={{ input: "col-input" }}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(errorAlert).toHaveTextContent(/configure dataset task|dataset experiments/i);
    expect(
      screen.queryByTestId("promoted-ranked-run-confirmation"),
    ).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalledWith(
      EVAL_TASK_DATASET_SOURCE_URL,
      expect.anything(),
    );
    expect(axios.post).not.toHaveBeenCalled();

    // Blank / whitespace-only templateId and customEvalConfigId must also abort without POSTing
    rerender(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId="   "
        customEvalConfigId="   "
        result={{ output: 0.81 }}
        mapping={{ input: "col-input" }}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const blankErrorAlert = await screen.findByTestId("promote-preview-error");
    expect(blankErrorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(
      screen.queryByTestId("promoted-ranked-run-confirmation"),
    ).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("blocks promotion in DatasetTestMode when rendered without templateId prop (e.g. imperative preview) and never posts to dataset-source", async () => {
    axios.get.mockImplementation(baseGetMock());
    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.64, reason: "Preview only" } },
        };
      }
      throw new Error(`Should not POST ${url}`);
    });

    const ref = React.createRef();
    render(
      <DatasetTestMode
        ref={ref}
        initialDatasetId={DATASET_ID}
        variables={["input"]}
      />,
    );

    await screen.findByTitle("Hello world");
    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest(TEMPLATE_ID);
    });
    await screen.findByTestId("eval-result-display");

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(
      screen.queryByTestId("promoted-ranked-run-confirmation"),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalledWith(
      EVAL_TASK_DATASET_SOURCE_URL,
      expect.anything(),
    );
  });

  it("refuses promotion when workspace config creation returns no id and never posts to dataset-source", async () => {
    axios.get.mockImplementation(
      baseGetMock(async (url) => {
        if (url === endpoints.project.createEvalTaskConfig()) {
          return { data: { results: [] } };
        }
        if (url === endpoints.project.listProjects()) {
          return {
            data: {
              status: true,
              result: { projects: [{ id: PROJECT_ID, name: "Observe Main" }] },
            },
          };
        }
        return undefined;
      }),
    );

    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.72, reason: "Ok" } },
        };
      }
      if (url === endpoints.project.createEvalTaskConfig()) {
        return { data: { status: true, result: {} } };
      }
      throw new Error(`Should not POST ${url}`);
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
    await waitFor(() => expect(ref.current.isReady).toBe(true));
    await act(async () => {
      ref.current.runTest();
    });
    await screen.findByTestId("eval-result-display");

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(
      screen.queryByTestId("promoted-ranked-run-confirmation"),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalledWith(
      EVAL_TASK_DATASET_SOURCE_URL,
      expect.anything(),
    );
  });

  it("blocks onPromoteToRankedRun callback when templateId is non-empty, customEvalConfigId is blank, and workspace config resolution fails", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url === endpoints.project.createEvalTaskConfig()) {
        return { data: { results: [] } };
      }
      if (url === endpoints.project.listProjects()) {
        return { data: { status: true, result: { projects: [] } } };
      }
      throw new Error(`Unexpected GET ${url}`);
    });
    axios.post.mockImplementation(async (url) => {
      throw new Error(`Should not POST ${url}`);
    });

    const onPromoteToRankedRun = vi.fn();

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId={TEMPLATE_ID}
        customEvalConfigId="   "
        result={{ output: 0.84 }}
        mapping={{ input: "col-input" }}
        onPromoteToRankedRun={onPromoteToRankedRun}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    const errorAlert = await screen.findByTestId("promote-preview-error");
    expect(errorAlert).toHaveTextContent(/workspace evaluation config/i);
    expect(onPromoteToRankedRun).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("promoted-ranked-run-confirmation"),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("resolves workspace CustomEvalConfig before invoking onPromoteToRankedRun when templateId is non-empty and customEvalConfigId is blank", async () => {
    axios.get.mockImplementation(async (url, config) => {
      if (url === endpoints.project.createEvalTaskConfig()) {
        expect(config?.params).toEqual({ eval_template_id: TEMPLATE_ID });
        return {
          data: {
            results: [
              {
                id: CUSTOM_EVAL_CONFIG_ID,
                eval_template: TEMPLATE_ID,
                project: PROJECT_ID,
                name: "Support QA Eval",
              },
            ],
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });
    axios.post.mockImplementation(async (url) => {
      throw new Error(`Should not POST ${url}`);
    });

    const onPromoteToRankedRun = vi.fn().mockResolvedValue({
      id: RUN_ID,
      progress: {
        status: "running",
        total_rows: 5,
        scored_rows: 1,
        failed_rows: 0,
        pending_rows: 4,
        percent_complete: 20,
      },
    });

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId={TEMPLATE_ID}
        customEvalConfigId="   "
        result={{ output: 0.84 }}
        mapping={{ input: "col-input" }}
        onPromoteToRankedRun={onPromoteToRankedRun}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() => expect(onPromoteToRankedRun).toHaveBeenCalledTimes(1));
    expect(onPromoteToRankedRun).toHaveBeenCalledWith(
      expect.objectContaining({
        dataset_id: DATASET_ID,
        dataset_name: "Support QA",
        project: PROJECT_ID,
        evals: [CUSTOM_EVAL_CONFIG_ID],
        customEvalConfigId: CUSTOM_EVAL_CONFIG_ID,
        templateId: TEMPLATE_ID,
        column_mapping: { input: "col-input" },
        run_immediately: true,
      }),
    );
    expect(onPromoteToRankedRun.mock.calls[0][0].evals).not.toContain(
      TEMPLATE_ID,
    );
    expect(axios.post).not.toHaveBeenCalled();

    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent(CUSTOM_EVAL_CONFIG_ID);
    expect(confirmation).toHaveTextContent(/status running \(1\/5 rows scored\)/i);
  });

  it("sends dataset column display names (never backend column UUIDs) in column_mapping when promoting a run", async () => {
    const COL_UUID = "col-uuid-123";
    const COL_NAME = "prompt_text";

    axios.get.mockImplementation(async (url, config) => {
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
      if (url === endpoints.project.createEvalTaskConfig()) {
        expect(config?.params).toEqual({ eval_template_id: TEMPLATE_ID });
        return {
          data: {
            results: [
              {
                id: CUSTOM_EVAL_CONFIG_ID,
                eval_template: TEMPLATE_ID,
                project: PROJECT_ID,
                name: "Support QA Eval",
              },
            ],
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
      if (url === EVAL_TASK_DATASET_SOURCE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
              name: "Support QA ranked run",
              source_type: "dataset",
              dataset_source: {
                source_type: "dataset",
                dataset_id: DATASET_ID,
                dataset_name: "Support QA",
                column_mapping: { input: COL_NAME },
              },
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
        EVAL_TASK_DATASET_SOURCE_URL,
        expect.objectContaining({
          dataset_id: DATASET_ID,
          evals: [CUSTOM_EVAL_CONFIG_ID],
          column_mapping: { input: COL_NAME },
          run_immediately: true,
        }),
      ),
    );

    const datasetSourceCall = axios.post.mock.calls.find(
      ([u]) => u === EVAL_TASK_DATASET_SOURCE_URL,
    );
    expect(datasetSourceCall[1].column_mapping).toEqual({ input: COL_NAME });
    expect(datasetSourceCall[1].column_mapping.input).not.toBe(COL_UUID);
  });

  it("resolves ID-keyed column_mapping values to column names inside DatasetPreviewRankNotice when columns are provided", async () => {
    const COL_UUID = "col-uuid-123";
    const COL_NAME = "prompt_text";

    axios.post.mockImplementation(async (url) => {
      if (url === EVAL_TASK_DATASET_SOURCE_URL) {
        return {
          data: {
            status: true,
            result: {
              id: RUN_ID,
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

    render(
      <DatasetPreviewRankNotice
        datasetId={DATASET_ID}
        datasetName="Support QA"
        templateId={TEMPLATE_ID}
        customEvalConfigId={CUSTOM_EVAL_CONFIG_ID}
        projectId={PROJECT_ID}
        result={{ output: 0.91 }}
        mapping={{ input: COL_UUID }}
        columns={[{ id: COL_UUID, name: COL_NAME, data_type: "text" }]}
      />,
    );

    fireEvent.click(screen.getByTestId("promote-preview-to-ranked-run"));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        EVAL_TASK_DATASET_SOURCE_URL,
        expect.objectContaining({
          dataset_id: DATASET_ID,
          column_mapping: { input: COL_NAME },
          run_immediately: true,
        }),
      ),
    );

    const datasetSourceCall = axios.post.mock.calls.find(
      ([u]) => u === EVAL_TASK_DATASET_SOURCE_URL,
    );
    expect(datasetSourceCall[1].column_mapping).toEqual({ input: COL_NAME });
    expect(datasetSourceCall[1].column_mapping.input).not.toBe(COL_UUID);
  });
});
