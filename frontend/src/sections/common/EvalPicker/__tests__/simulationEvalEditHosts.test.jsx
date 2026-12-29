/* eslint-disable react/prop-types */
import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import TestDetailConfigureEval from "src/sections/test-detail/TestDetailConfigureEval";
import { useTestDetailStore } from "src/sections/test-detail/states";
import TestEvaluationDrawer from "src/sections/test/TestEvaluationDrawer";
import { useTestEvaluationStore } from "src/sections/test/states";
import SimulationEvaluationDrawer from "src/sections/workbench/createPrompt/Simulate/SimulationDetailView/SimulationEvaluationDrawer";
import { SimulationDetailContext } from "src/sections/workbench/createPrompt/Simulate/SimulationDetailView/context/SimulationDetailContext";

const h = vi.hoisted(() => ({ picker: null, row: null }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ testId: "rt-1", id: "prompt-1" }),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/common/EvalPicker", async () => ({
  serializeEvalConfig: (
    await vi.importActual("src/sections/common/EvalPicker/serializeEvalConfig")
  ).serializeEvalConfig,
  EvalPickerDrawer: (props) => {
    h.picker = props;
    return null;
  },
}));

const { EditButton } = vi.hoisted(() => ({
  EditButton: ({ onEditEvaluation }) => (
    <button type="button" onClick={() => onEditEvaluation(h.row)}>
      Edit eval
    </button>
  ),
}));
vi.mock("src/sections/test/TestEvaluationPage", () => ({
  default: EditButton,
}));
vi.mock(
  "src/sections/workbench/createPrompt/Simulate/SimulationDetailView/SimulationEvaluationPage",
  () => ({ default: EditButton }),
);

const clickEdit = () =>
  fireEvent.click(screen.getByRole("button", { name: "Edit eval" }));

const HOSTS = [
  [
    "the run page",
    () => {
      useTestDetailStore.setState({ configureEval: { id: "cfg-1" } });
      render(<TestDetailConfigureEval />);
    },
  ],
  [
    "the test's evaluation drawer",
    () => {
      useTestEvaluationStore.setState({ openTestEvaluation: true });
      render(<TestEvaluationDrawer />);
      clickEdit();
    },
  ],
  [
    "a prompt simulation's evaluation drawer",
    () => {
      render(
        <SimulationDetailContext.Provider
          value={{ simulation: { id: "rt-1" } }}
        >
          <SimulationEvaluationDrawer
            open
            onClose={vi.fn()}
            onSuccess={vi.fn()}
          />
        </SimulationDetailContext.Provider>,
      );
      clickEdit();
    },
  ],
];

const openEditor = async (openHost, config) => {
  h.row = {
    id: "cfg-1",
    name: "tone",
    template_id: "tpl-1",
    model: "gpt-4o",
    error_localizer: false,
    mapping: { output: "transcript" },
    config,
  };
  axios.get.mockResolvedValue({
    data: { simulate_eval_configs_detail: [h.row] },
  });
  openHost();
  await waitFor(() => expect(h.picker?.initialEval).toBeTruthy());
};

describe.each(HOSTS)("editing a saved eval from %s", (_name, openHost) => {
  beforeEach(() => {
    h.picker = null;
    axios.get.mockReset();
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: {} });
  });

  it("opens on the eval's own threshold and model", async () => {
    await openEditor(openHost, { required: true, pass_threshold: 0.8 });

    expect(h.picker.initialEval).toMatchObject({
      id: "tpl-1",
      userEvalId: "cfg-1",
      run_config: { model: "gpt-4o", pass_threshold: 0.8 },
    });
  });

  it.each([
    ["keeps a saved version the picker left alone", {}, { run_config: {} }],
    [
      "clears a saved version when Default version is chosen",
      { pinned_version_id: null },
      {
        version_pin: null,
        run_config: { version_pin: null, pinned_version_id: null },
      },
    ],
  ])("%s and saves no default threshold", async (_case, choice, expected) => {
    await openEditor(openHost, {
      version_pin: "v1",
      run_config: { version_pin: "v1", pinned_version_id: "ver-1" },
    });

    await act(() =>
      h.picker.onEvalAdded({
        templateId: "tpl-1",
        name: "tone",
        mapping: { output: "transcript" },
        versionId: null,
        evalTemplate: { id: "tpl-1", pass_threshold: 0.6 },
        pass_threshold: 0.6,
        config: { pass_threshold: 0.6 },
        ...choice,
      }),
    );

    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toContain("/eval-configs/cfg-1/update/");
    expect(payload.config).toEqual(expected);
  });
});
