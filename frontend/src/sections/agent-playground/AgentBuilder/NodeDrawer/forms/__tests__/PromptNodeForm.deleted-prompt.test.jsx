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

const openStep = (client) =>
  render(
    <QueryClientProvider client={client}>
      <Step />
    </QueryClientProvider>,
  );
const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
const backToTheTab = () =>
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

beforeEach(() => {
  axios.get.mockReset();
});
afterEach(() => focusManager.setFocused(undefined));

it("asks about a deleted prompt once, however often its step is opened", async () => {
  // As the server answers (test_deleted_prompt_steps.py).
  axios.get.mockImplementation((url) =>
    Promise.reject(
      url.endsWith(VERSIONS)
        ? { statusCode: 400, detail: "Template not found." }
        : { statusCode: 404, detail: "No PromptVersion matches the query." },
    ),
  );
  const client = newClient();
  const { unmount } = openStep(client);
  expect(
    await screen.findByText(/This prompt was deleted from Prompts/),
  ).toBeInTheDocument();
  expect(saveButton()).toBeEnabled();
  backToTheTab();
  unmount();

  openStep(client);
  expect(
    await screen.findByText(/This prompt was deleted from Prompts/),
  ).toBeInTheDocument();
  await act(() => new Promise((done) => setTimeout(done, 200)));

  expect(saveButton()).toBeEnabled();
  expect(axios.get).toHaveBeenCalledTimes(1);
});

it("asks again after another failure, and keeps the step open meanwhile", async () => {
  axios.get.mockRejectedValue({ statusCode: 500, detail: "Server error" });
  openStep(newClient());
  await screen.findByText(/Couldn't load the versions of this prompt/);
  const before = versionReads();
  axios.get.mockImplementation(() => new Promise(() => {}));

  backToTheTab();

  await waitFor(() => expect(versionReads()).toBe(before + 1));
  expect(saveButton()).toBeEnabled();
});
