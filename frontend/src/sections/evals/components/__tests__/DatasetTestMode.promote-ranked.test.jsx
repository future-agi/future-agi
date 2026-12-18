import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import DatasetTestMode from "../DatasetTestMode";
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
const RUN_ID = "66666666-6666-4666-8666-666666666666";

describe("DatasetTestMode preview clarity and promote-to-ranked-run flow", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockImplementation(async (url) => {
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
    });
  });

  it("explains that preview output is not ranked and promotes completed preview to a persisted ranked run", async () => {
    axios.post.mockImplementation(async (url) => {
      if (url === endpoints.develop.eval.evalPlayground) {
        return {
          data: { status: true, result: { output: 0.92, reason: "Strong" } },
        };
      }
      if (url === EVAL_TASK_DATASET_SOURCE_URL) {
        return { data: { status: true, result: { id: RUN_ID } } };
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
          evals: [TEMPLATE_ID],
          column_mapping: { input: "col-input" },
          run_immediately: true,
        }),
      ),
    );

    const confirmation = await screen.findByTestId(
      "promoted-ranked-run-confirmation",
    );
    expect(confirmation).toHaveTextContent(TEMPLATE_ID);
    expect(confirmation).toHaveTextContent("0.92");
  });
});
