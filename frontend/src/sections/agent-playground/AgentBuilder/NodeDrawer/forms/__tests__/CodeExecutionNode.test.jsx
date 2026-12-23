import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";

import { DEFAULT_CODE_SNIPPETS, NODE_TYPES } from "../../../../utils/constants";
import {
  codeExecutionNodeFormSchema,
  getNodeFormSchema,
} from "../nodeFormSchemas";
import { getDefaultValues, mapNodeDetailToNodeData } from "../../nodeFormUtils";
import CodeExecutionNode from "../../../nodes/CodeExecutionNode";
import CodeExecutionNodeForm from "../CodeExecutionNodeForm";

const mockPartialUpdate = vi.fn();
const mockEnsureDraft = vi.fn();
const mockTestRunCodeNode = vi.fn();
const mockUpdateNodeData = vi.fn();
const mockClearSelectedNode = vi.fn();
const mockClearValidationErrorNode = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("../../../nodes/BaseNode", () => ({
  default: ({ type, content }) => (
    <div data-testid={`base-node-${type}`}>{content}</div>
  ),
}));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useTestRunCodeNode: () => ({
    mutateAsync: mockTestRunCodeNode,
    isPending: false,
  }),
}));

vi.mock("src/api/agent-playground/nodes", () => ({
  useGenerateNodeCode: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../../../hooks/usePartialNodeUpdate", () => ({
  default: () => ({
    partialUpdate: mockPartialUpdate,
    isPending: false,
  }),
}));

vi.mock("../../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({
    ensureDraft: mockEnsureDraft,
  }),
}));

const storeState = {
  nodes: [
    {
      id: "node-1",
      type: NODE_TYPES.CODE_EXECUTION,
      data: { label: "code_step" },
    },
  ],
  currentAgent: { id: "graph-1", version_id: "ver-1" },
  updateNodeData: (...args) => mockUpdateNodeData(...args),
  clearSelectedNode: (...args) => mockClearSelectedNode(...args),
  clearValidationErrorNode: (...args) => mockClearValidationErrorNode(...args),
};

vi.mock("../../../../store", () => ({
  useAgentPlaygroundStore: {
    getState: () => storeState,
  },
  useAgentPlaygroundStoreShallow: (selector) => selector(storeState),
}));

function renderForm(defaultValues) {
  function Wrapper() {
    const methods = useForm({
      defaultValues,
      resolver: zodResolver(codeExecutionNodeFormSchema),
    });
    return (
      <FormProvider {...methods}>
        <CodeExecutionNodeForm nodeId="node-1" />
      </FormProvider>
    );
  }
  return render(<Wrapper />);
}

describe("CodeExecutionNode schema and form utils", () => {
  it("validates python and javascript code execution configs", () => {
    const schema = getNodeFormSchema(NODE_TYPES.CODE_EXECUTION);
    expect(
      schema.safeParse({
        name: "transform_output",
        language: "python",
        code: "def main(inputs): return inputs",
        timeoutSeconds: 30,
      }).success,
    ).toBe(true);

    expect(
      schema.safeParse({
        name: "transform_js",
        language: "javascript",
        code: "function main(inputs) { return inputs; }",
        timeoutSeconds: 45,
      }).success,
    ).toBe(true);

    expect(
      schema.safeParse({
        name: "transform_js",
        language: "javascript",
        code: "function main(inputs) { return inputs; }",
        timeoutSeconds: 46,
      }).success,
    ).toBe(false);

    expect(
      schema.safeParse({
        name: "transform_output",
        language: "python",
        code: "",
      }).success,
    ).toBe(false);
  });

  it("produces defaults and hydrates saved config from node detail", () => {
    const defaults = getDefaultValues({
      id: "node-1",
      type: NODE_TYPES.CODE_EXECUTION,
      data: { label: "code_step" },
    });
    expect(defaults.language).toBe("python");
    expect(defaults.code).toBe(DEFAULT_CODE_SNIPPETS.python);
    expect(defaults.timeoutSeconds).toBe(30);

    const hydrated = mapNodeDetailToNodeData(
      {
        name: "code_step",
        ports: [{ id: "p-1", key: "result", direction: "output" }],
        config: {
          language: "javascript",
          code: "function main(inputs) { return { ok: true }; }",
          timeout_seconds: 45,
        },
      },
      { id: "node-1", type: NODE_TYPES.CODE_EXECUTION, data: { label: "old" } },
    );
    const hydratedDefaults = getDefaultValues(hydrated);
    expect(hydratedDefaults.language).toBe("javascript");
    expect(hydratedDefaults.timeoutSeconds).toBe(45);
    expect(hydratedDefaults.code).toContain("return { ok: true }");
  });
});

describe("CodeExecutionNode canvas component", () => {
  it("renders language badge and first non-empty code line preview", () => {
    render(
      <CodeExecutionNode
        id="node-1"
        data={{
          config: {
            language: "javascript",
            code: "\nfunction main(inputs) {\n  return inputs;\n}",
          },
        }}
      />,
    );
    expect(
      screen.getByTestId(`base-node-${NODE_TYPES.CODE_EXECUTION}`),
    ).toBeInTheDocument();
    expect(screen.getByText("JavaScript")).toBeInTheDocument();
    expect(screen.getByText("function main(inputs) {")).toBeInTheDocument();
  });
});

describe("CodeExecutionNodeForm", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockEnsureDraft.mockResolvedValue(true);
    mockPartialUpdate.mockResolvedValue({});
  });

  it("saves language, code, and timeout_seconds config", async () => {
    renderForm({
      name: "code_step",
      language: "python",
      code: 'def main(inputs):\n    return {"sum": 2}\n',
      timeoutSeconds: 45,
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(mockPartialUpdate).toHaveBeenCalledWith("node-1", {
        label: "code_step",
        config: {
          language: "python",
          code: 'def main(inputs):\n    return {"sum": 2}\n',
          timeout_seconds: 45,
        },
      });
    });
    expect(mockClearSelectedNode).toHaveBeenCalled();
  });

  it("runs saved code via testRunCodeNode and displays output", async () => {
    mockTestRunCodeNode.mockResolvedValue({
      ok: true,
      output: { answer: 42 },
      stdout: "computed",
      stderr: "",
      error: null,
      execution_time: 0.12,
    });

    renderForm({
      name: "code_step",
      language: "python",
      code: "def main(inputs): return inputs",
      timeoutSeconds: 30,
    });

    fireEvent.click(screen.getByRole("button", { name: /Test saved code/i }));
    fireEvent.change(screen.getByLabelText("Sample inputs (JSON)"), {
      target: { value: '{"x": 1}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run test" }));

    await waitFor(() => {
      expect(mockTestRunCodeNode).toHaveBeenCalledWith({
        graphId: "graph-1",
        versionId: "ver-1",
        nodeId: "node-1",
        inputs: { x: 1 },
      });
    });
    expect(await screen.findByText(/"answer": 42/)).toBeInTheDocument();
    expect(screen.getByText(/stdout: computed/)).toBeInTheDocument();
  });
});
