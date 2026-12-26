/* eslint-disable react/prop-types */
// "Re-run with changes" of a prompt variant that the server refuses. A 4xx
// started nothing: the reason is shown and the form can be changed. An answer
// that never came keeps the request, to be repeated as it is.
import React from "react";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

const put = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn(), put } };
});
// ExperimentPromptConfigOutputSerializer, the keys the form reads.
const SOURCE = vi.hoisted(() => ({
  id: "11111111-1111-4111-8111-111111111111",
  name: "Plain bot",
  prompt_id: "22222222-2222-4222-8222-222222222222",
  prompt_name: "Support",
  prompt_version: "33333333-3333-4333-8333-333333333333",
  prompt_version_name: "v1",
  model: "gpt-4o",
  model_config: {},
  model_params: {},
  configuration: {},
  output_format: "string",
}));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: {
      experiment_type: "llm",
      status: "Completed",
      prompt_configs: [SOURCE],
      http_configs: [],
    },
  }),
}));
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] } }),
  usePromptVersions: () => ({ data: { pages: [] } }),
}));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: ({ onChange }) => (
    <button
      onClick={() => onChange({ target: { value: { model_name: "gpt-5" } } })}
    >
      Other model
    </button>
  ),
}));

import ClassicRerunAction from "../ClassicRerunAction";

const submit = async () => {
  render(<ClassicRerunAction experimentId="e1" />);
  fireEvent.click(screen.getByRole("button", { name: "Re-run with changes" }));
  fireEvent.click(await screen.findByRole("button", { name: "Other model" }));
  fireEvent.click(screen.getByRole("button", { name: "Run new variant" }));
  await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
  return screen.findByRole("alert");
};

beforeEach(() => {
  put.mockReset();
});

describe("a refused re-run with changes", () => {
  it("says why and lets the person change the form", async () => {
    // GeneralMethods.bad_request, as src/utils/axios.js rejects with it.
    const why =
      "Select an accessible published version of the selected prompt.";
    put.mockRejectedValue({
      status: false,
      type: "validation_error",
      code: "invalid",
      detail: why,
      message: why,
      error: why,
      result: why,
      statusCode: 400,
    });
    expect((await submit()).textContent).toBe(why);
    expect(screen.getByLabelText("Variant name")).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Run new variant" }),
    ).toBeEnabled();
  });

  it("keeps the same request when no answer came", async () => {
    put.mockRejectedValue({
      message: "Network Error",
      transportCode: "ERR_NETWORK",
    });
    expect((await submit()).textContent).toMatch(/Retry this submission/);
    expect(screen.getByLabelText("Variant name")).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Retry submission" }),
    ).toBeEnabled();
  });
});
