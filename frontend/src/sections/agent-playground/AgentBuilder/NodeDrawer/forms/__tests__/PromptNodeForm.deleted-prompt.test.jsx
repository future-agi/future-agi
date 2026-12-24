import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import { FormProvider, useForm, useFormContext } from "react-hook-form";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import PromptNodeForm from "../PromptNodeForm";

// The form and its name row both read the versions of the prompt. Those reads
// are the real ones here; only the network is not.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));
vi.mock("../usePromptNodeForm", () => ({
  usePromptNodeForm: () => ({
    control: useFormContext().control,
    modelConfig: { model: "gpt-4o-mini" },
    responseFormatField: {},
    isLoadingQueries: false,
  }),
}));
vi.mock("src/components/custom-model-options/CreateResponseSchema", () => ({
  default: () => null,
}));
vi.mock("src/sections/agent-playground/components/ModelSelectionRow", () => ({
  default: () => null,
}));
vi.mock("src/sections/agent-playground/components/OutputToolsRow", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/agent-playground/components/ModelParametersPopover",
  () => ({ default: () => null }),
);
vi.mock("../../../../components/PromptMessageRow", () => ({
  default: () => null,
}));
vi.mock("../../../../components/VariableAccessInfo", () => ({
  default: () => null,
}));
vi.mock("../TestNodePanel", () => ({ default: () => null }));
vi.mock("../../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: vi.fn() }),
}));
vi.mock("../../../../hooks/useConnectedNodeVariables", () => ({
  default: () => ({ isLoading: false }),
}));

const VERSIONS = "/model-hub/prompt-history-executions/";
const versionReads = () =>
  axios.get.mock.calls.filter(([url]) => url.endsWith(VERSIONS)).length;
const saveButton = () => screen.getByRole("button", { name: "Save prompt" });

function Step() {
  const methods = useForm({
    defaultValues: {
      name: "llm_prompt_node_1",
      prompt_template_id: "p1",
      prompt_version_id: "v1",
      messages: [],
    },
  });
  return (
    <FormProvider {...methods}>
      <PromptNodeForm nodeId="n1" />
    </FormProvider>
  );
}

beforeEach(() => {
  axios.get.mockReset();
  // As the server answers (test_deleted_prompt_steps.py).
  axios.get.mockImplementation((url) =>
    Promise.reject(
      url.endsWith(VERSIONS)
        ? { statusCode: 400, detail: "Template not found." }
        : { statusCode: 404, detail: "No PromptVersion matches the query." },
    ),
  );
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Step />
    </QueryClientProvider>,
  );
});
afterEach(() => focusManager.setFocused(undefined));

it("opens the step of a deleted prompt and stops asking for its versions", async () => {
  expect(
    await screen.findByText(/This prompt was deleted from Prompts/),
  ).toBeInTheDocument();
  await act(() => new Promise((done) => setTimeout(done, 200)));

  expect(saveButton()).toBeEnabled();
  // Once for the form, once for its name row.
  expect(versionReads()).toBeLessThanOrEqual(2);
});

it("keeps that step open while the versions are asked for again", async () => {
  await screen.findByText(/This prompt was deleted from Prompts/);
  const before = versionReads();
  axios.get.mockImplementation(() => new Promise(() => {}));

  // Coming back to the browser tab reads them again.
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

  await waitFor(() => expect(versionReads()).toBe(before + 1));
  expect(saveButton()).toBeEnabled();
});
