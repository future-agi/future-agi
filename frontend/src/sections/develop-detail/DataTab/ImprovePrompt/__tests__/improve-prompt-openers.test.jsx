/* eslint-disable react/prop-types */
// "Improve prompt" opens from an evaluation cell's reason popup in the grid
// ({...cell, ...column}, in the server's names) and from the row panel
// (EvalDetail.jsx, camelCase). Shapes:
//   cell and column: futureagi/model_hub/views/develop_dataset.py
//     process_single_column and services/dataset_table_format.py
//   prompt config: views/run_prompt.py RetrieveRunPromptColumnConfigView
//   suggestion: views/prompt_template.py analyze_prompt
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [
    { field: "col-prompt", headerName: "Answer", originType: "run_prompt" },
    { field: "col-input", headerName: "question", originType: "OTHERS" },
  ],
}));
vi.mock("src/components/prompt-section", () => ({
  PromptSection: ({ control }) => (
    <output data-testid="prompt-text">
      {control._formValues.userPrompt.content}
    </output>
  ),
}));

import ImprovePrompt from "../ImprovePrompt";
import { useImprovePromptStore } from "../../../states";

const REASON = "The answer names no refund window.";
const gridCell = {
  cell_id: "cell-1",
  cell_value: "Failed",
  status: "pass",
  value_infos: { reason: REASON, output: "Pass/Fail" },
  metadata: { run_prompt: true, run_prompt_id: ["col-prompt"] },
  id: "col-eval",
  name: "Correct",
  origin_type: "evaluation",
  originType: "evaluation",
};
const rowPanel = {
  id: "col-prompt",
  name: "Answer",
  originType: "run_prompt",
  metadata: {},
  valueInfos: { reason: REASON },
};

const open = (data) => {
  useImprovePromptStore.getState().setImprovePrompt(data);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ImprovePrompt />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  mocks.get.mockReset().mockResolvedValue({
    data: {
      status: true,
      result: {
        config: {
          name: "Answer",
          messages: [
            { role: "system", content: "Be brief." },
            { role: "user", content: [{ type: "text", text: "Help {{q}}" }] },
          ],
        },
      },
    },
  });
  mocks.post.mockReset().mockResolvedValue({
    data: {
      status: true,
      result: { improvement_suggestions: "State the refund window." },
    },
  });
});

describe("Improve prompt", () => {
  it.each([
    ["an evaluation cell of the grid", gridCell],
    ["the row panel", rowPanel],
  ])("opened from %s, loads prompt, reason and advice", async (_, data) => {
    open(data);

    expect(
      await screen.findByDisplayValue("State the refund window."),
    ).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get.mock.calls[0][1]).toEqual({
      params: { column_id: "col-prompt" },
    });
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(mocks.post.mock.calls[0][1]).toEqual({
      prompt: "Help {{q}}",
      explanation: REASON,
    });
    expect(screen.getByTestId("prompt-text")).toHaveTextContent("Help {{q}}");
  });

  it("loads nothing for an evaluation that judged no prompt column", async () => {
    open({ ...gridCell, metadata: { run_prompt: false, run_prompt_id: [] } });
    expect(await screen.findByText("Improve AI")).toBeInTheDocument();
    await waitFor(() => expect(mocks.get).not.toHaveBeenCalled());
  });
});
