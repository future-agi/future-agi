/* eslint-disable react/prop-types */
// The eval step's drawer, rendered from the served template: the
// "eval-picker" widget adds evaluators through the shared eval picker.
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import GenericNodeForm from "../GenericNodeForm";
import { useNodeTemplateStore } from "../templateStore";
import { useAgentPlaygroundStore } from "../../store";
import { EVAL_TEMPLATE } from "./evalFixtures";
import { outputPort } from "./fixtures";

const mockPartialUpdate = vi.fn();
const mockEnsureDraft = vi.fn();
const pickerProps = vi.fn();
let nextPick;

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeTemplates: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn(), debug: vi.fn() },
}));
vi.mock("../../AgentBuilder/hooks/usePartialNodeUpdate", () => ({
  default: () => ({ partialUpdate: mockPartialUpdate, isPending: false }),
}));
vi.mock("../../AgentBuilder/saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: mockEnsureDraft }),
}));
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ isReadOnly: false }),
}));
vi.mock("../../hooks/useConnectedNodeVariables", () => ({
  default: () => ({
    dropdownOptions: [
      { id: "Answer.response", value: "Answer.response" },
      { id: "question", value: "question" },
    ],
  }),
}));
// Eval template details as GET eval-templates/<id>/detail/ serves them.
const DETAILS = {
  "tpl-json": {
    name: "Is JSON",
    updated_at: "2026-06-01T09:45:00",
    required_keys: ["text"],
  },
  "tpl-tone": {
    name: "Tone",
    updated_at: "2026-05-02T14:05:00",
    required_keys: ["input", "output"],
  },
};
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  evalDetailQuery: (id) => ({
    queryKey: ["evals", "detail", id],
    queryFn: async () => {
      if (!DETAILS[id]) throw new Error("not found");
      return DETAILS[id];
    },
  }),
}));
// The picker itself has its own tests; here it hands back `nextPick`.
vi.mock("src/sections/common/EvalPicker/EvalPickerDrawer", () => ({
  default: (props) => {
    pickerProps(props);
    return (
      <button
        type="button"
        onClick={() =>
          Promise.resolve()
            .then(() => props.onEvalAdded(nextPick))
            .then(props.onClose, () => {})
        }
      >
        Pick eval
      </button>
    );
  },
}));

const pick = (extra = {}) => ({
  templateId: "tpl-json",
  name: "is_json_21_dec_2026_10_20",
  evalTemplate: { id: "tpl-json", name: "Is JSON" },
  templateType: "single",
  versionPin: "latest",
  mapping: { text: "Answer.response" },
  model: "turing_large",
  params: {},
  pass_threshold: 0.5,
  knowledge_bases: [],
  tools: {},
  check_internet: false,
  ...extra,
});

const evaluator = (key, extra = {}) => ({
  key,
  eval_template_id: "tpl-json",
  version_number: 2,
  mapping: { text: "question" },
  ...extra,
});

function Harness({ config }) {
  const methods = useForm({ defaultValues: { name: "Check", config } });
  return (
    <FormProvider {...methods}>
      <GenericNodeForm nodeId="n1" nodeType="eval" />
    </FormProvider>
  );
}

const renderForm = (config = { evaluators: [] }) => {
  useAgentPlaygroundStore.setState({
    nodes: [
      {
        id: "n1",
        type: "eval",
        position: { x: 0, y: 0 },
        data: {
          label: "Check",
          node_template_id: "tpl-eval",
          config,
          ports: [outputPort("passthrough")],
        },
      },
    ],
    edges: [],
    selectedNode: { id: "n1" },
  });
  return render(<Harness config={config} />);
};

const addPick = async (value) => {
  nextPick = value;
  fireEvent.click(screen.getByRole("button", { name: "Add Eval" }));
  fireEvent.click(await screen.findByRole("button", { name: "Pick eval" }));
};

const node = () => useAgentPlaygroundStore.getState().getNodeById("n1");

beforeEach(() => {
  vi.clearAllMocks();
  mockEnsureDraft.mockResolvedValue(true);
  useNodeTemplateStore.setState({ templates: [EVAL_TEMPLATE], loaded: true });
});

describe("eval step drawer", () => {
  it("opens the shared picker for single evals with upstream variables", async () => {
    renderForm();
    expect(await screen.findByText(/No evaluators yet/)).toBeInTheDocument();
    expect(screen.getByText("Evals (0)")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add Eval" }));
    await screen.findByRole("button", { name: "Pick eval" });
    expect(pickerProps).toHaveBeenCalledWith(
      expect.objectContaining({
        source: "agent-playground",
        hideCompositeCreate: true,
        lockedFilters: { template_type: ["single"] },
        sourceColumns: [
          { field: "Answer.response", headerName: "Answer.response" },
          { field: "question", headerName: "question" },
        ],
        initialEval: null,
      }),
    );
  });

  it("adds picked evals with unique keys and saves them; the server's pin is kept", async () => {
    mockPartialUpdate.mockResolvedValue({
      id: "n1",
      config: {
        evaluators: [
          { ...evaluator("is_json"), mapping: { text: "Answer.response" } },
          {
            ...evaluator("is_json_2"),
            version_number: 4,
            mapping: { text: "Answer.response" },
          },
        ],
      },
      ports: [
        { id: "p1", display_name: "is_json", direction: "output" },
        { id: "p2", display_name: "is_json_2", direction: "output" },
        { id: "p3", display_name: "passthrough", direction: "output" },
      ],
    });
    renderForm();
    await addPick(pick());
    await screen.findByTestId("evaluator-row-0");
    await addPick(pick({ versionPin: "v4" }));
    const second = await screen.findByTestId("evaluator-row-1");
    expect(within(second).getByLabelText("Output name")).toHaveValue(
      "is_json_2",
    );
    expect(await within(second).findByText("Is JSON")).toBeInTheDocument();
    expect(second).toHaveTextContent("Updated at - 01/06/2026, 09:45");
    expect(
      within(second).getByTestId("evaluator-required-1"),
    ).toHaveTextContent("Required Columns - text");
    expect(screen.getByText("Evals (2)")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    expect(mockPartialUpdate.mock.calls[0][1].config).toEqual({
      evaluators: [
        {
          key: "is_json",
          eval_template_id: "tpl-json",
          version_number: null,
          mapping: { text: "Answer.response" },
          model: "turing_large",
          pass_threshold: 0.5,
        },
        {
          key: "is_json_2",
          eval_template_id: "tpl-json",
          version_number: 4,
          mapping: { text: "Answer.response" },
          model: "turing_large",
          pass_threshold: 0.5,
        },
      ],
    });
    // The version the server pinned is read back, so the next save keeps it.
    await waitFor(() =>
      expect(node().data.config.evaluators[0].version_number).toBe(2),
    );
    expect(node().data.ports.map((p) => p.display_name)).toEqual([
      "is_json",
      "is_json_2",
      "passthrough",
    ]);
  });

  it("refuses a pick the step cannot run and keeps the picker open", async () => {
    renderForm();
    await addPick(pick({ knowledge_bases: ["kb-1"] }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        expect.stringMatching(/knowledge bases/),
        { variant: "error" },
      ),
    );
    expect(screen.queryByTestId("evaluator-row-0")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Pick eval" }),
    ).toBeInTheDocument();
  });

  it("edits the output name, flags a reserved key, and removes a row", async () => {
    renderForm({ evaluators: [evaluator("tone"), evaluator("is_json")] });
    const row = await screen.findByTestId("evaluator-row-0");
    const keyInput = within(row).getByLabelText("Output name");
    fireEvent.change(keyInput, { target: { value: "passthrough" } });
    expect(within(row).getByText(/is reserved/)).toBeInTheDocument();
    fireEvent.change(keyInput, { target: { value: "is_json" } });
    expect(within(row).getByText(/Another evaluator/)).toBeInTheDocument();
    fireEvent.change(keyInput, { target: { value: "polite" } });

    fireEvent.click(screen.getByRole("button", { name: "Remove is_json" }));
    expect(screen.queryByTestId("evaluator-row-1")).toBeNull();

    mockPartialUpdate.mockResolvedValue({ id: "n1" });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    expect(mockPartialUpdate.mock.calls[0][1].config.evaluators).toEqual([
      evaluator("polite"),
    ]);
  });

  it("reopens an evaluator in the picker as saved, and an unchanged save keeps it", async () => {
    const saved = evaluator("tone", {
      eval_template_id: "tpl-tone",
      model: "turing_large",
      pass_threshold: 0.7,
    });
    renderForm({ evaluators: [evaluator("is_json"), saved] });
    const row = await screen.findByTestId("evaluator-row-1");
    await within(row).findByText("Tone");
    fireEvent.click(within(row).getByRole("button", { name: "Edit tone" }));
    await screen.findByRole("button", { name: "Pick eval" });
    const { initialEval } = pickerProps.mock.calls.at(-1)[0];
    expect(initialEval).toMatchObject({
      id: "tpl-tone",
      templateId: "tpl-tone",
      name: "Tone",
      mapping: { text: "question" },
      model: "turing_large",
      pass_threshold: 0.7,
      run_config: { version_pin: "v2", pass_threshold: 0.7 },
    });

    // The picker hands back what it was opened with.
    nextPick = pick({
      templateId: "tpl-tone",
      name: "Tone",
      versionPin: initialEval.run_config.version_pin,
      mapping: initialEval.mapping,
      pass_threshold: 0.7,
    });
    fireEvent.click(screen.getByRole("button", { name: "Pick eval" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Pick eval" })).toBeNull(),
    );

    mockPartialUpdate.mockResolvedValue({ id: "n1" });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    expect(mockPartialUpdate.mock.calls[0][1].config.evaluators).toEqual([
      evaluator("is_json"),
      saved,
    ]);
  });

  it("an edit that changes the version keeps the row's output name", async () => {
    renderForm({
      evaluators: [evaluator("is_json"), evaluator("strict_json")],
    });
    const row = await screen.findByTestId("evaluator-row-1");
    await within(row).findByText("Is JSON");
    fireEvent.click(
      within(row).getByRole("button", { name: "Edit strict_json" }),
    );
    nextPick = pick({ versionPin: "v5" });
    fireEvent.click(await screen.findByRole("button", { name: "Pick eval" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Pick eval" })).toBeNull(),
    );
    const edited = screen.getByTestId("evaluator-row-1");
    expect(within(edited).getByLabelText("Output name")).toHaveValue(
      "strict_json",
    );
    expect(
      within(screen.getByTestId("evaluator-row-0")).getByLabelText(
        "Output name",
      ),
    ).toHaveValue("is_json");

    mockPartialUpdate.mockResolvedValue({ id: "n1" });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(mockPartialUpdate).toHaveBeenCalledTimes(1));
    expect(mockPartialUpdate.mock.calls[0][1].config.evaluators[1]).toEqual({
      key: "strict_json",
      eval_template_id: "tpl-json",
      version_number: 5,
      mapping: { text: "Answer.response" },
      model: "turing_large",
      pass_threshold: 0.5,
    });
  });

  it("keeps a row whose eval no longer loads removable, without edit", async () => {
    renderForm({
      evaluators: [evaluator("gone", { eval_template_id: "tpl-missing" })],
    });
    const row = await screen.findByTestId("evaluator-row-0");
    expect(
      await within(row).findByText("Evaluation unavailable"),
    ).toBeInTheDocument();
    expect(
      within(row).getByRole("button", { name: "Edit gone" }),
    ).toBeDisabled();
    fireEvent.click(within(row).getByRole("button", { name: "Remove gone" }));
    expect(screen.queryByTestId("evaluator-row-0")).toBeNull();
  });

  it("blocks an eleventh evaluator", async () => {
    renderForm({
      evaluators: Array.from({ length: 10 }, (_, i) => evaluator(`e${i}`)),
    });
    await screen.findByTestId("evaluator-row-9");
    expect(screen.getByRole("button", { name: "Add Eval" })).toBeDisabled();
  });

  it("shows a server error on the evaluator's row", async () => {
    mockPartialUpdate.mockRejectedValue({
      statusCode: 400,
      result: "evaluators[1]: eval template not found",
    });
    renderForm({ evaluators: [evaluator("tone"), evaluator("gone")] });
    await screen.findByTestId("evaluator-row-1");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const row = screen.getByTestId("evaluator-row-1");
    expect(
      await within(row).findByText("eval template not found"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("evaluator-row-0")).queryByRole("alert"),
    ).toBeNull();
  });
});
