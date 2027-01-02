import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm, useWatch } from "react-hook-form";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import RunTargetPicker from "../RunTargetPicker";
import FirstPromptComposer from "../FirstPromptComposer";
import ConfigureStepLLM from "../StepperComponentExperiment/ConfigureStepLLM";
import { ExperimentFormContext } from "../ExperimentFormContext";

// JRN-EXP-NO-PROMPT-DEADEND (first-user journey, step 3): a brand-new user
// opens New experiment on their first dataset. The Prompt card said "No
// saved prompts" and sent them to Prompts in a new tab. Now the prompt is
// written in the wizard and saved as a real prompt (a saved v1), so the run
// card is the same one a saved prompt makes. Seams: the prompt catalogue
// read, the create request and the model menu; the picker, the composer and
// the Configuration step are the real components.
const { reads, post, MODEL } = vi.hoisted(() => ({
  reads: { prompts: null },
  post: vi.fn(),
  MODEL: {
    model_name: "gpt-4o-mini",
    providers: "openai",
    logoUrl: "",
    isAvailable: true,
    id: "model-1",
    type: "chat",
  },
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(() =>
        Promise.reject(
          new Error("Unexpected GET in the first-experiment test"),
        ),
      ),
      post: (...args) => post(...args),
    },
  };
});
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => reads.prompts,
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({
    isPending: true,
    isError: false,
    data: undefined,
    refetch: () => {},
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  // eslint-disable-next-line react/prop-types
  default: function ModelMenuStub({ value, onChange, onOpenChange }) {
    return (
      <>
        <button type="button" onClick={() => onOpenChange?.(true)}>
          Open models
        </button>
        <button type="button" onClick={() => onOpenChange?.(false)}>
          Close models
        </button>
        <button
          type="button"
          onClick={() => onChange({ target: { value: MODEL } })}
        >
          {value || "Choose model"}
        </button>
      </>
    );
  },
}));
vi.mock("../StepperComponentExperiment/AgentPromptRenderer", () => ({
  // eslint-disable-next-line react/prop-types
  default: function PromptRunCardStub({ prompt }) {
    return <div data-testid="prompt-run-card">{prompt?.name}</div>;
  },
}));

const columns = [
  { id: "c1", name: "question" },
  { id: "c2", name: "customer tier" },
];
const formContext = {
  datasetId: null,
  datasetName: "support-faq",
  isEditing: false,
  nextOrdinal: null,
  columns: [],
  mappingColumns: columns,
  inputColumn: "question",
  jsonSchemas: {},
  rows: [],
  sampleRow: null,
  sampleRowLabel: "",
  setSampleRowId: () => {},
  exampleCount: 3,
  versions: [],
  splits: [],
};
const settledRead = (pages) => ({
  isPending: false,
  isError: false,
  isFetching: false,
  data: { pages },
  refetch: vi.fn(),
});
const created = {
  data: {
    status: true,
    result: {
      id: "p-new",
      root_template: "p-new",
      name: "support-faq prompt",
      created_version: "v1",
    },
  },
};

function FirstRunProbe({ control }) {
  const cards = useWatch({ control, name: "promptConfig" }) ?? [];
  return (
    <output aria-label="runs">
      {JSON.stringify(
        cards.map((c) => [
          c.targetType,
          c.promptId,
          c.name,
          c.model?.[0]?.value,
        ]),
      )}
    </output>
  );
}
FirstRunProbe.propTypes = { control: PropTypes.object.isRequired };

function ConfigureHarness({ name = "" }) {
  const { control, setValue, getValues, watch, unregister } = useForm({
    defaultValues: { promptConfig: [], name },
  });
  return (
    <>
      <ConfigureStepLLM
        control={control}
        setValue={setValue}
        getValues={getValues}
        watch={watch}
        unregister={unregister}
      />
      <FirstRunProbe control={control} />
    </>
  );
}

ConfigureHarness.propTypes = { name: PropTypes.string };

const clients = [];
function renderWithClient(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <ExperimentFormContext.Provider value={formContext}>
        {ui}
      </ExperimentFormContext.Provider>
    </QueryClientProvider>,
  );
}

let anchor;
beforeEach(() => {
  anchor = document.createElement("button");
  anchor.textContent = "Prompt";
  document.body.appendChild(anchor);
  reads.prompts = settledRead([{ results: [] }]);
  post.mockReset();
});
afterEach(() => {
  cleanup();
  anchor.remove();
  clients.splice(0).forEach((client) => client.clear());
  setLaunchOverrideForTest(null);
  vi.clearAllMocks();
});

describe("first experiment without a saved prompt (JRN-EXP-NO-PROMPT-DEADEND)", () => {
  it("FED-1: no saved prompts offers Write a prompt, which hands off to the wizard", () => {
    const onWrite = vi.fn();
    const onClose = vi.fn();
    const onPick = vi.fn();
    renderWithClient(
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={onPick}
        onClose={onClose}
        onWrite={onWrite}
      />,
    );

    expect(screen.getByText("No saved prompts")).toBeInTheDocument();
    expect(
      screen.getByText(/write one here without leaving this experiment/i),
    ).toBeInTheDocument();
    // Prompts stays one click away, in a new tab, for those who want it.
    const open = screen.getByRole("link", { name: /open prompts/i });
    expect(open.getAttribute("href")).toMatch(/^\/dashboard\/workbench/);
    expect(open).toHaveAttribute("target", "_blank");

    fireEvent.click(
      screen.getByRole("button", { name: "Write a prompt here" }),
    );
    expect(onWrite).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onPick).not.toHaveBeenCalled();
  });

  it("FED-1b: saved prompts are listed as before, and a picker without a write handler is unchanged", () => {
    const item = { id: "p1", name: "Support triage", model: "gpt-4o-mini" };
    reads.prompts = settledRead([{ results: [item] }]);
    const onPick = vi.fn();
    const view = renderWithClient(
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={onPick}
        onClose={vi.fn()}
        onWrite={vi.fn()}
      />,
    );
    // Write a prompt here stays offered above the saved list.
    const write = screen.getByRole("button", { name: "Write a prompt here" });
    const saved = screen.getByRole("menuitem", { name: /support triage/i });
    expect(
      write.compareDocumentPosition(saved) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(saved);
    expect(onPick).toHaveBeenCalledWith(item);
    view.unmount();

    reads.prompts = settledRead([{ results: [] }]);
    renderWithClient(
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Write a prompt here" }),
    ).toBeNull();
    expect(
      screen.getByRole("link", { name: /create a prompt/i }),
    ).toHaveAttribute("target", "_blank");
  });

  it("FED-2: writes a prompt with the dataset's columns as variables and saves it as a real prompt", async () => {
    post.mockResolvedValueOnce(created);
    const onSaved = vi.fn();
    const onCancel = vi.fn();
    renderWithClient(
      <FirstPromptComposer onSaved={onSaved} onCancel={onCancel} />,
    );

    expect(screen.getByLabelText("Prompt name")).toHaveValue(
      "support-faq prompt",
    );
    const message = screen.getByLabelText("Message");
    expect(message).toHaveValue("{{question}}");
    fireEvent.change(message, { target: { value: "Answer briefly:" } });
    fireEvent.click(screen.getByRole("button", { name: "{{customer tier}}" }));
    expect(message).toHaveValue("Answer briefly: {{customer tier}}");

    // Nothing is sent before a model is picked; the card says so.
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    expect(screen.getByTestId("first-prompt-model-error")).toHaveTextContent(
      "Choose a model to run this prompt.",
    );
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Choose model" }));
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));

    expect(post).toHaveBeenCalledTimes(1);
    const [url, body] = post.mock.calls[0];
    expect(url).toBe(endpoints.develop.runPrompt.createPromptDraft);
    expect(body).toMatchObject({
      name: "support-faq prompt",
      is_draft: false,
      prompt_config: [
        {
          messages: [
            {
              role: "user",
              content: [
                { type: "text", text: "Answer briefly: {{customer tier}}" },
              ],
            },
          ],
          // A chat prompt: the Prompt picker lists it from now on.
          configuration: {
            model: "gpt-4o-mini",
            model_detail: { type: "chat" },
          },
        },
      ],
    });
    expect(onSaved).toHaveBeenCalledWith({
      id: "p-new",
      name: "support-faq prompt",
      model: "gpt-4o-mini",
      model_detail: { logo_url: "", providers: "openai" },
    });
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("FED-2b: a refused save keeps what was written and says why", async () => {
    post.mockRejectedValueOnce({
      status: false,
      result: "Failed to create draft",
      statusCode: 400,
    });
    const onSaved = vi.fn();
    renderWithClient(
      <FirstPromptComposer onSaved={onSaved} onCancel={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Choose model" }));
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Failed to create draft",
    );
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Message")).toHaveValue("{{question}}");
  });

  it("FED-2c: a variable that is not a column blocks saving; Cancel leaves", () => {
    const onCancel = vi.fn();
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={onCancel} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Choose model" }));
    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "Answer {{questoin}}" },
    });
    expect(
      screen.getByText(
        "{{questoin}} isn't a column in this dataset. Pick one from the list below.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    expect(post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("FED-3: from the Prompt card, the first run is written and added without leaving the wizard", async () => {
    // The wizard as the launch build shows it (New experiment enhancements on).
    setLaunchOverrideForTest({ launch: false });
    post.mockResolvedValueOnce(created);
    renderWithClient(<ConfigureHarness />);

    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Write a prompt here" }),
    );
    expect(
      await screen.findByTestId("first-prompt-composer"),
    ).toBeInTheDocument();
    // The picker has closed, so the drawer is in reach again.
    fireEvent.click(
      await screen.findByRole("button", { name: "Choose model" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));

    await waitFor(() =>
      expect(screen.getByLabelText("runs")).toHaveTextContent(
        JSON.stringify([
          ["prompt", "p-new", "support-faq prompt", "gpt-4o-mini"],
        ]),
      ),
    );
    expect(screen.queryByTestId("first-prompt-composer")).toBeNull();
    expect(screen.getByTestId("prompt-run-card")).toHaveTextContent(
      "support-faq prompt",
    );
  });

  it("FED-4: with saved prompts, Write a prompt here still opens the composer, named from the dataset", async () => {
    setLaunchOverrideForTest({ launch: false });
    reads.prompts = settledRead([
      { results: [{ id: "p1", name: "Support triage", model: "gpt-4o-mini" }] },
    ]);
    post.mockResolvedValueOnce({
      data: {
        status: true,
        result: { id: "p-new", name: "support-faq prompt" },
      },
    });
    renderWithClient(<ConfigureHarness name="Spring launch" />);

    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Write a prompt here" }),
    );
    expect(await screen.findByLabelText("Prompt name")).toHaveValue(
      "support-faq prompt",
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Choose model" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));

    await waitFor(() =>
      expect(screen.getByLabelText("runs")).toHaveTextContent(
        JSON.stringify([
          ["prompt", "p-new", "support-faq prompt", "gpt-4o-mini"],
        ]),
      ),
    );
    const [url, body] = post.mock.calls[0];
    expect(url).toBe(endpoints.develop.runPrompt.createPromptDraft);
    // A saved V1, not a draft.
    expect(body).toMatchObject({
      name: "support-faq prompt",
      is_draft: false,
    });
  });

  it("FED-5: without an experiment name the prompt name falls back to the dataset's", () => {
    renderWithClient(
      <FirstPromptComposer
        experimentName="  "
        onSaved={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    expect(screen.getByLabelText("Prompt name")).toHaveValue(
      "support-faq prompt",
    );
  });

  it("FED-6: the composer ignores the experiment name; one rule names the prompt after the dataset", () => {
    renderWithClient(
      <FirstPromptComposer
        experimentName=" Spring launch "
        onSaved={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    expect(screen.getByLabelText("Prompt name")).toHaveValue(
      "support-faq prompt",
    );
  });

  it("FED-15: a long dataset name is kept whole in the prompt name", () => {
    const longCtx = {
      ...formContext,
      datasetName: "support-qa-w1r4nokey1440light",
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ExperimentFormContext.Provider value={longCtx}>
          <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />
        </ExperimentFormContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByLabelText("Prompt name")).toHaveValue(
      "support-qa-w1r4nokey1440light prompt",
    );
  });

  it("FED-16: a name that was not typed follows the dataset once it has loaded", () => {
    const view = render(
      <QueryClientProvider client={new QueryClient()}>
        <ExperimentFormContext.Provider
          value={{ ...formContext, datasetName: "" }}
        >
          <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />
        </ExperimentFormContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByLabelText("Prompt name")).toHaveValue("First prompt");
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ExperimentFormContext.Provider value={formContext}>
          <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />
        </ExperimentFormContext.Provider>
      </QueryClientProvider>,
    );
    expect(screen.getByLabelText("Prompt name")).toHaveValue(
      "support-faq prompt",
    );
  });

  it("FED-7: the composer replaces the way tiles with the chosen way and a Change button", async () => {
    setLaunchOverrideForTest({ launch: false });
    renderWithClient(<ConfigureHarness />);

    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Write a prompt here" }),
    );
    expect(
      await screen.findByTestId("first-prompt-composer"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("source-card-prompt")).toBeNull();
    expect(screen.queryByTestId("source-card-agent")).toBeNull();
    const chosen = screen.getByTestId("chosen-way");
    expect(chosen).toHaveTextContent("Prompt");

    fireEvent.click(within(chosen).getByRole("button", { name: "Change" }));
    expect(screen.queryByTestId("first-prompt-composer")).toBeNull();
    expect(screen.getByTestId("source-card-prompt")).toBeInTheDocument();
    expect(screen.queryByTestId("chosen-way")).toBeNull();
  });

  it("FED-8: the composer title is not followed by a repeated Prompt chip", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const header = screen.getByTestId("run-card-title").parentElement;
    expect(screen.getByTestId("run-card-title")).toHaveTextContent(
      "New prompt",
    );
    expect(within(header).queryByText("Prompt")).toBeNull();
  });

  it("FED-9: Save and add run is not a second primary button", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const save = screen.getByRole("button", { name: "Save and add run" });
    expect(save.className).not.toContain("MuiButton-contained");
  });

  it("FED-10: labels sit on the card, not on a filled band", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    ["Prompt name", "Message", "Instructions (optional)"].forEach((label) => {
      const root = screen.getByLabelText(label).closest(".MuiFormControl-root");
      expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(
        getComputedStyle(root).backgroundColor,
      );
    });
  });

  it("FED-11: no model hint sits beside the actions; the error appears once, under the selector, after Save is pressed", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(screen.queryByTestId("first-prompt-model-hint")).toBeNull();
    expect(screen.queryByTestId("first-prompt-model-error")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    const error = screen.getByTestId("first-prompt-model-error");
    expect(error).toHaveTextContent("Choose a model to run this prompt.");
    expect(screen.queryAllByText(/choose a model to run/i)).toHaveLength(1);
    expect(screen.queryByTestId("first-prompt-model-hint")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Choose model" }));
    expect(screen.queryByTestId("first-prompt-model-error")).toBeNull();
  });

  it("FED-12: Save and add run is the product's secondary button, not a faint one", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const save = screen.getByRole("button", { name: "Save and add run" });
    expect(save.className).toContain("MuiButton-outlined");
    expect(save.className).not.toContain("MuiButton-sizeSmall");
    expect(save.className).not.toContain("MuiButton-contained");
  });

  it("FED-13: Change in the chosen way line is a visible control", async () => {
    setLaunchOverrideForTest({ launch: false });
    renderWithClient(<ConfigureHarness />);
    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Write a prompt here" }),
    );
    const change = within(await screen.findByTestId("chosen-way")).getByRole(
      "button",
      { name: "Change" },
    );
    expect(change.className).toContain("MuiButton-outlined");
  });

  it("FED-14: one line says what Save and add run does, directly under that button, so it is not mistaken for Continue", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const line = screen.getByTestId("first-prompt-save-explainer");
    expect(line).toHaveTextContent(
      "Saves this run and lets you add another before you continue.",
    );
    const save = screen.getByRole("button", { name: "Save and add run" });
    expect(
      save.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Both sit in one block, the text aligned to the button's left edge.
    const block = screen.getByTestId("first-prompt-save-block");
    expect(block).toContainElement(save);
    expect(block).toContainElement(line);
    expect(getComputedStyle(line).textAlign).not.toBe("right");
  });

  it("FED-14d: the selector's red error state is off while the model list is open", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    const field = screen.getByTestId("first-prompt-model-field");
    expect(field).toHaveAttribute("data-error", "true");
    fireEvent.click(screen.getByRole("button", { name: "Open models" }));
    expect(field).toHaveAttribute("data-error", "false");
    expect(screen.queryByTestId("first-prompt-model-error")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close models" }));
    expect(field).toHaveAttribute("data-error", "true");
  });

  it("FED-14f: emptying the name and typing again keeps the same field", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const input = screen.getByLabelText("Prompt name");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.change(input, { target: { value: "R" } });
    expect(screen.getByLabelText("Prompt name")).toBe(input);
  });

  it("FED-14e: the full prompt name is in a tooltip on the field", async () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    const input = screen.getByLabelText("Prompt name");
    fireEvent.mouseOver(input);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "support-faq prompt",
    );
  });

  it("FED-14b: the issues line leaves the model to its own line", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    expect(screen.getByText("Write the message to send")).toBeInTheDocument();
    expect(screen.queryByText("Pick a model")).toBeNull();
  });
  it("FED-R7a: the empty Message shows one red message under the field; its label stays neutral", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    const field = screen
      .getByLabelText("Message")
      .closest(".MuiFormControl-root");
    expect(field.querySelector("label").className).not.toContain("Mui-error");
    expect(field.querySelector("fieldset").className).not.toContain(
      "Mui-error",
    );
    expect(screen.getAllByText("Write the message to send")).toHaveLength(1);
    expect(field).toContainElement(
      screen.getByText("Write the message to send"),
    );
    expect(screen.getByLabelText("Message")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });

  it("FED-R7b: each error clears as soon as its field is valid, after Save was pressed", () => {
    renderWithClient(
      <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />,
    );
    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "" },
    });
    fireEvent.change(screen.getByLabelText("Prompt name"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save and add run" }));
    expect(screen.getByText("Write the message to send")).toBeInTheDocument();
    expect(screen.getByText("Give the prompt a name")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Choose model" }));
    expect(screen.queryByText("Choose a model to run this prompt.")).toBeNull();
    expect(screen.getByText("Write the message to send")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "Answer {{question}}" },
    });
    expect(screen.queryByText("Write the message to send")).toBeNull();
    expect(screen.getByLabelText("Message")).toHaveAttribute(
      "aria-invalid",
      "false",
    );
    expect(screen.getByText("Give the prompt a name")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Prompt name"), {
      target: { value: "Support prompt" },
    });
    expect(screen.queryByText("Give the prompt a name")).toBeNull();
    expect(screen.queryByTestId("first-prompt-issues")).toBeNull();
  });
});
