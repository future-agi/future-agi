import { readFileSync } from "node:fs";
import React from "react";
import PropTypes from "prop-types";
import { Controller, useController } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { normalizeModelOption } from "src/components/custom-model-dropdown/common";

// Records what the create form, an untouched edit form and a renamed edit form
// send, in futureagi/model_hub/tests/run_prompt_form/<case>.form.json. The
// backend's test_run_prompt_selective_rerun.py replays those payloads and
// proves none of them bills an unchanged row. If the form changes, refresh the
// files with `vitest run <this file> -u` and run that backend test.
// <case>.api.json holds the API responses the form loads; the backend test
// checks its `saved` config against the real endpoint.
const { Null, page } = vi.hoisted(() => ({
  Null: () => null,
  page: { openRunPrompt: true, api: {} },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      modelParams: "/model-params",
      runPrompt: {
        getRunPrompt: () => "/run-prompt/config",
        editRunPrompt: () => "/run-prompt/edit",
        preview: "/run-prompt/preview",
        create: "/run-prompt/create",
        responseSchema: "/response-schema",
      },
    },
  },
}));
vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "dataset-1" }),
}));
vi.mock("../../states", () => ({
  useRunPromptStore: () => ({
    openRunPrompt: page.openRunPrompt,
    setOpenRunPrompt: vi.fn(),
  }),
  useCustomAudioDialog: () => ({
    isCustomAudioModalOpen: false,
    setIsCustomAudioModalOpen: vi.fn(),
  }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", () => {
  const columns = [
    { field: "question-column", headerName: "Question", dataType: "text" },
  ];
  return {
    useDatasetColumnConfig: () => columns,
    useGetJsonColumnSchema: () => ({ data: {} }),
    useDatasetDerivedVariables: () => ({ data: {} }),
    useVoiceOptions: ({ enabled }) => ({
      data: enabled ? page.api.voices : undefined,
      isLoading: false,
    }),
  };
});
vi.mock("../executionEligibility", () => ({
  useExecutionEligibilityGate: () => async () => true,
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  useDrawerCovered: () => false,
  coveredDrawerSx: () => ({}),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: Null }));
vi.mock("src/components/svg-color", () => ({ default: Null }));
vi.mock("src/components/tooltip", () => ({ default: PassThrough }));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: Null }));
vi.mock("src/components/IncrementerButton/IncrementerButton", () => ({
  default: Null,
}));
vi.mock("src/components/GeneratePromptDrawer", () => ({ default: Null }));
vi.mock("src/components/ImprovePromptDrawer", () => ({ default: Null }));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: PickOption,
}));
// The real picker control stays; only its list is replaced.
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: PickModel,
}));
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: PassThrough }),
);
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: TextInput,
}));
vi.mock("../Components/PromptTemplateSection", () => ({ default: PromptText }));
vi.mock("../Components/PromptTTSInput", () => ({ default: PromptText }));
vi.mock("../Components/PromptImageInput", () => ({ default: PromptText }));
vi.mock("../Components/PromptSTTInput", () => ({ default: Null }));
vi.mock("../ToolConfig/ToolsConfigSection", () => ({ default: Null }));
vi.mock("../TestRunPrompt", () => ({ default: Null }));
vi.mock("../Modals/SavePromptModal", () => ({ default: Null }));
vi.mock("../Modals/CustomToolModal", () => ({ default: Null }));
vi.mock("../Modals/ImportPrompt", () => ({ default: Null }));
vi.mock("../Modals/RunPreviewModal", () => ({ default: Null }));
vi.mock("../../CustomAudioDialog", () => ({ default: Null }));
vi.mock("../../Common/ModelOptionsState", () => ({ default: Null }));

function PickModel({ onChange }) {
  return (
    <button
      type="button"
      onClick={() =>
        onChange({ target: { value: normalizeModelOption(page.api.row) } })
      }
    >
      Pick model
    </button>
  );
}
PickModel.propTypes = { onChange: PropTypes.func };

function PickOption({ control, fieldName, label, options, onChange }) {
  const { field } = useController({ control, name: fieldName });
  const pick = () => {
    field.onChange(options[0].value);
    onChange({ target: { value: options[0].value, option: options[0] } });
  };
  return (
    <button type="button" onClick={pick}>
      Pick {label}
    </button>
  );
}
PickOption.propTypes = {
  control: PropTypes.object.isRequired,
  fieldName: PropTypes.string.isRequired,
  label: PropTypes.string,
  options: PropTypes.array,
  onChange: PropTypes.func,
};

function PassThrough({ children }) {
  return children;
}
PassThrough.propTypes = { children: PropTypes.node };

function TextInput({ control, fieldName, label }) {
  return (
    <Controller
      control={control}
      name={fieldName}
      render={({ field }) => (
        <input {...field} aria-label={label} value={field.value ?? ""} />
      )}
    />
  );
}
TextInput.propTypes = {
  control: PropTypes.object.isRequired,
  fieldName: PropTypes.string.isRequired,
  label: PropTypes.string,
};

function PromptText({ control }) {
  return (
    <TextInput
      control={control}
      fieldName="config.messages.1.content.0.text"
      label="Prompt text"
    />
  );
}
PromptText.propTypes = { control: PropTypes.object.isRequired };

const { default: RunPrompt } = await import("../RunPrompt");
const FIXTURES = "../futureagi/model_hub/tests/run_prompt_form";
let client;

const loadApi = (name) =>
  JSON.parse(readFileSync(`${FIXTURES}/${name}.api.json`, "utf8"));

function open(openRunPrompt) {
  cleanup();
  client?.clear();
  axios.post.mockClear();
  page.openRunPrompt = openRunPrompt;
  axios.get.mockImplementation(async (url) => {
    if (url === "/run-prompt/config")
      return {
        data: { result: { config: structuredClone(page.api.saved) } },
      };
    if (url === "/model-params")
      return { data: { result: structuredClone(page.api.model_params) } };
    if (url === "/response-schema") return { data: { results: [] } };
    throw new Error(`Unexpected request: ${url}`);
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <RunPrompt />
    </QueryClientProvider>,
  );
}

const type = (label, value) =>
  fireEvent.change(screen.getByRole("textbox", { name: label }), {
    target: { value },
  });

// Model options are enabled once the model's parameters have loaded.
const parametersLoaded = () =>
  waitFor(() =>
    expect(screen.getByRole("button", { name: "Model options" })).toBeEnabled(),
  );

async function submit(button, url) {
  await parametersLoaded();
  fireEvent.click(screen.getByRole("button", { name: button }));
  await waitFor(() =>
    expect(axios.post).toHaveBeenCalledWith(url, expect.any(Object)),
  );
  return JSON.parse(JSON.stringify(axios.post.mock.calls[0][1]));
}

async function create({ model_type }) {
  open(true);
  await screen.findByRole("button", { name: "Apply and Run" });
  if (model_type !== "llm")
    fireEvent.click(document.querySelector(`input[value="${model_type}"]`));
  type("Name", "Answer 2");
  fireEvent.click(screen.getByRole("button", { name: "Pick model" }));
  if (model_type === "tts")
    fireEvent.click(await screen.findByRole("button", { name: "Pick Voice" }));
  type("Prompt text", "Reply to {{Question}}");
  return submit("Apply and Run", "/run-prompt/create");
}

async function saveEdit(change) {
  open({ id: "column-1" });
  await screen.findByRole("button", { name: "Update and Run" });
  fireEvent.click(
    screen.getByRole("radio", { name: "Only rows whose inputs changed" }),
  );
  if (change) {
    change();
    // The rename makes the form dirty, which rebuilds its model parameters.
    await parametersLoaded();
  }
  return submit("Update and Run", "/run-prompt/edit");
}

beforeEach(() => {
  vi.clearAllMocks();
  axios.post.mockResolvedValue({ data: { result: {} } });
});
afterEach(() => {
  cleanup();
  client?.clear();
});

describe("Run Prompt form payloads replayed by the backend billing test", () => {
  it.each(["llm", "reasoning", "tts", "image"])(
    "sends the recorded %s payloads",
    async (name) => {
      page.api = loadApi(name);
      const payloads = {
        created: await create(page.api),
        edited: await saveEdit(),
        renamed: await saveEdit(() => type("Name", "Renamed answer")),
      };
      await expect(
        `${JSON.stringify(payloads, null, 2)}\n`,
      ).toMatchFileSnapshot(`../../../../../${FIXTURES}/${name}.form.json`);
    },
  );

  it("keeps the reasoning process hidden when it was saved hidden", async () => {
    page.api = loadApi("reasoning");
    page.api.saved.run_prompt_config.reasoning.show_reasoning_process = false;
    const edited = await saveEdit();
    expect(edited.config.run_prompt_config.reasoning).toEqual(
      page.api.saved.run_prompt_config.reasoning,
    );
  });
});
