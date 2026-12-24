// Steps the API offers and the builder has no form for (If/Else, Evaluation,
// ...): editing the agent here must store them exactly as they were read.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import SaveDraftProvider from "../SaveDraftProvider";
import { useSaveDraftContext } from "../saveDraftContext";
import ApiStepDetails from "../NodeDrawer/forms/ApiStepDetails";
import {
  getDefaultValues,
  mapNodeDetailToNodeData,
} from "../NodeDrawer/nodeFormUtils";
import usePartialNodeUpdate from "../hooks/usePartialNodeUpdate";
import { useAgentPlaygroundStore } from "../../store";
import { NODE_TYPES, getNodeTypeConfig } from "../../utils/constants";
import {
  buildVersionPayload,
  parseVersionResponse,
} from "../../utils/versionPayloadUtils";
import {
  validateGraphForSave,
  validateWorkflow,
} from "../../utils/workflowValidation";

const mocks = vi.hoisted(() => ({ createVersion: vi.fn(), update: vi.fn() }));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateVersion: () => ({ mutate: mocks.createVersion }),
  useSaveDraftVersion: () => ({ mutate: vi.fn() }),
  useUpdateNode: () => ({ mutateAsync: mocks.update, isPending: false }),
}));
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

const port = (id, name, direction, overrides = {}) => ({
  id,
  key: "custom",
  display_name: name,
  direction,
  data_schema: {},
  required: true,
  default_value: null,
  metadata: {},
  ref_port_id: null,
  ...overrides,
});

// NodeReadSerializer (futureagi/agent_playground/serializers/node.py).
const step = (id, name, template, config, ports) => ({
  id,
  type: "atomic",
  name,
  config,
  position: { x: 10, y: 20 },
  node_template_id: `tpl-${template}`,
  node_template_name: template,
  ref_graph_version_id: null,
  ref_graph_name: null,
  ref_graph_id: null,
  prompt_template: null,
  node_connection: null,
  input_mappings: null,
  ports,
});

const IF_ELSE = {
  branches: [
    {
      id: "refund",
      label: "Refund",
      logical_operator: "and",
      conditions: [
        { left: "{{Ask.response}}", operator: "contains", right: "refund" },
      ],
    },
  ],
};
const EVALUATION = {
  evaluators: [
    {
      key: "tone",
      eval_template_id: "0d4b8a5e-7a2f-4f59-8f3c-2f8f0b7c1d22",
      version_number: 2,
      mapping: { output: "Check.refund" },
      model: null,
      params: null,
      pass_threshold: 0.7,
    },
  ],
};
const CODE = { language: "python", code: "def main(x):\n    return x" };

const VERSION = {
  id: "version-1",
  status: "active",
  nodes: [
    step("check", "Check", "conditional", IF_ELSE, [
      port("p1", "Ask.response", "input"),
      port("p2", "refund", "output", { data_schema: { type: "object" } }),
      port("p3", "else", "output", { data_schema: { type: "object" } }),
    ]),
    step("score", "Score", "eval", EVALUATION, [
      port("p4", "Check.refund", "input"),
      port("p5", "tone", "output"),
      port("p6", "passthrough", "output"),
    ]),
    step("code", "Clean", "code_execution", CODE, [
      port("p7", "x", "input", { required: false, default_value: "none" }),
      port("p8", "result", "output", { key: "result" }),
    ]),
  ],
  node_connections: [
    { id: "c1", source_node_id: "check", target_node_id: "score" },
  ],
};

const store = () => useAgentPlaygroundStore.getState();

const open = (version, isDraft = false) => {
  store().reset();
  store().loadVersion(version);
  useAgentPlaygroundStore.setState({
    currentAgent: { id: "graph-1", version_id: "version-1", is_draft: isDraft },
  });
};

const sentPorts = (node) =>
  node.ports.map(({ display_name, direction, required, default_value }) => [
    direction,
    display_name,
    required,
    default_value,
  ]);

beforeEach(() => vi.clearAllMocks());

describe("Steps set up through the API", () => {
  it("are stored unchanged in the draft that an edit in the builder creates", async () => {
    open(VERSION);
    let ensureDraft;
    const Canvas = () => {
      ensureDraft = useSaveDraftContext().ensureDraft;
      return null;
    };
    render(
      <SaveDraftProvider>
        <Canvas />
      </SaveDraftProvider>,
    );
    // Any edit does this first, such as moving a step.
    act(() => {
      ensureDraft();
    });
    await waitFor(() => expect(mocks.createVersion).toHaveBeenCalledTimes(1));

    const [{ payload }] = mocks.createVersion.mock.calls[0];
    const [check, score, code] = payload.nodes;
    expect(check).toMatchObject({
      type: "atomic",
      name: "Check",
      node_template_id: "tpl-conditional",
      config: IF_ELSE,
    });
    expect(score).toMatchObject({
      node_template_id: "tpl-eval",
      config: EVALUATION,
    });
    expect(code).toMatchObject({
      node_template_id: "tpl-code_execution",
      config: CODE,
    });
    payload.nodes.forEach((node) =>
      expect(node).not.toHaveProperty("prompt_template"),
    );
    // The inputs of a code step are stored nowhere else.
    expect(sentPorts(code)).toEqual([
      ["input", "x", false, "none"],
      ["output", "result", true, null],
    ]);
    expect(payload.node_connections).toEqual([
      { source_node_id: check.id, target_node_id: score.id },
    ]);
  });

  describe("after the step before them got a new name", () => {
    const text = (value) => ({ left: value, operator: "==", right: value });
    const branches = (...conditions) => ({
      branches: [{ id: "refund", logical_operator: "and", conditions }],
    });
    const before = {
      // Texts to compare with stay as typed, whatever they look like.
      check: branches(
        text("{{Ask.response}}"),
        text("{{ Ask.response.items[0] }}"),
        text("{{Ask.response[0]}}"),
        text("{{Ask.response_2}}"),
        { left: "{{Ask.other}}", operator: "==", right: "Ask.response" },
        { left: "{{x}}", operator: "contains", right: "see {{Ask.response}}" },
      ),
      score: {
        evaluators: [
          {
            ...EVALUATION.evaluators[0],
            mapping: {
              output: "Ask.response",
              input: "Ask.response.question",
              context: null,
              expected: "topic",
            },
            params: { keyword: "Ask.response" },
          },
        ],
      },
      fetch: {
        method: "POST",
        url: "https://api.example.com/{{Ask.response}}",
        headers: { "X-Topic": "{{ Ask.response.topic }}", Accept: "a/b" },
        body: { items: ["about {{Ask.response}}", 1], note: "Ask.response" },
        auth: { type: "none" },
      },
      code: { language: "python", code: "Ask.response = 1" },
    };
    const asStored = {
      id: "version-1",
      status: "active",
      nodes: [
        step("ask", "Ask", "llm_prompt", {}, [
          port("p0", "response", "output", { key: "response" }),
        ]),
        step("check", "Check", "conditional", before.check, [
          port("p1", "Ask.response", "input"),
          port("p2", "refund", "output", { data_schema: { type: "object" } }),
        ]),
        step("score", "Score", "eval", before.score, []),
        step("fetch", "Fetch", "http_request", before.fetch, [
          port("p3", "response", "output", { key: "response" }),
        ]),
        step("code", "Clean", "code_execution", before.code, []),
        step("far", "Far", "conditional", before.check, []),
      ],
      node_connections: ["check", "score", "fetch", "code"].map(
        (target, index) => ({
          id: `c${index}`,
          source_node_id: "ask",
          target_node_id: target,
        }),
      ),
    };
    const configs = () =>
      Object.fromEntries(
        buildVersionPayload(store().nodes, store().edges).nodes.map((node) => [
          node.name,
          node.config,
        ]),
      );
    const renamedTo = (name) => ({
      Check: branches(
        text(`{{${name}}}`),
        text(`{{${name}.items[0]}}`),
        text(`{{${name}[0]}}`),
        text("{{Ask.response_2}}"),
        { left: "{{Ask.other}}", operator: "==", right: "Ask.response" },
        { left: "{{x}}", operator: "contains", right: "see {{Ask.response}}" },
      ),
      Score: {
        evaluators: [
          {
            ...before.score.evaluators[0],
            mapping: {
              output: name,
              input: `${name}.question`,
              context: null,
              expected: "topic",
            },
          },
        ],
      },
      Fetch: {
        ...before.fetch,
        url: `https://api.example.com/{{${name}}}`,
        headers: { "X-Topic": `{{${name}.topic}}`, Accept: "a/b" },
        body: { items: [`about {{${name}}}`, 1], note: "Ask.response" },
      },
      Clean: before.code,
      // Not connected to it, so it means something else by that name.
      Far: before.check,
    });

    it("still name it in the draft that is sent", () => {
      open(asStored);
      act(() => {
        store().updateNodeData("ask", { label: "Question" });
        store().propagateVariableRename(
          "ask",
          "Ask",
          "Question",
          "response",
          "response",
        );
      });
      expect(configs()).toMatchObject(renamedTo("Question.response"));
    });

    it("still name its output when that is renamed on the canvas", () => {
      open(asStored);
      act(() => store().renameOutputPort("ask", "topic"));
      expect(configs()).toMatchObject(renamedTo("Ask.topic"));
      // A refused rename goes the same way back.
      act(() => store().renameOutputPort("ask", "response"));
      expect(configs()).toMatchObject({
        Check: { branches: [{ id: "refund" }] },
        Score: before.score,
      });
      expect(configs().Check.branches[0].conditions[0]).toEqual(
        text("{{Ask.response}}"),
      );
    });
  });

  it("read the same after another round through the builder", () => {
    const first = parseVersionResponse(VERSION);
    const sent = buildVersionPayload(first.nodes, first.edges);
    const names = VERSION.nodes.map((node) => node.node_template_name);
    const again = parseVersionResponse({
      ...sent,
      nodes: sent.nodes.map((node, index) => ({
        ...node,
        node_template_name: names[index],
      })),
    });
    expect(again.nodes).toEqual(first.nodes);
  });

  it("are shown under the name of their kind and may be run", () => {
    const { nodes, edges } = parseVersionResponse(VERSION);
    expect(nodes.map((node) => getNodeTypeConfig(node).title)).toEqual([
      "If/Else",
      "Evaluation",
      "Custom code execution",
    ]);
    expect(validateGraphForSave(nodes, edges).valid).toBe(true);
    expect(validateWorkflow(nodes, edges).valid).toBe(true);
    // One the builder has never heard of still says what it is.
    const unknown = step("new", "New", "loop", {}, []);
    const [node] = parseVersionResponse({ nodes: [unknown] }).nodes;
    expect(getNodeTypeConfig(node).title).toBe("loop");
  });

  it("show their settings and outputs, with nothing to save", () => {
    open(VERSION);
    render(<ApiStepDetails nodeId="check" />);
    expect(screen.getByText("Check")).toBeInTheDocument();
    expect(screen.getByText("{{Check.refund}}")).toBeInTheDocument();
    expect(screen.getByText("{{Check.else}}")).toBeInTheDocument();
    expect(screen.getByText(/"operator": "contains"/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("take the newest settings when the step is opened", () => {
    const [existing] = parseVersionResponse(VERSION).nodes;
    const config = { branches: [{ id: "vip", conditions: [] }] };
    const opened = mapNodeDetailToNodeData(
      { ...VERSION.nodes[0], config },
      existing,
    );
    expect(opened.data.config).toEqual(config);
    expect(getDefaultValues(opened)).toEqual({
      nodeType: NODE_TYPES.API_STEP,
      nodeId: "check",
      name: "Check",
    });
  });

  it("send no settings when only the name changes", async () => {
    open(VERSION, true);
    let partialUpdate;
    const Form = () => {
      partialUpdate = usePartialNodeUpdate().partialUpdate;
      return null;
    };
    render(<Form />);
    await act(() => partialUpdate("check", { label: "Is it a refund" }));
    expect(mocks.update).toHaveBeenCalledWith({
      graphId: "graph-1",
      versionId: "version-1",
      nodeId: "check",
      data: { name: "Is it a refund" },
    });
  });

  it("leave a prompt step a prompt step", () => {
    const types = ["llm_prompt", null, undefined].map(
      (template) =>
        parseVersionResponse({
          nodes: [
            {
              ...step("ask", "Ask", "llm_prompt", {}, []),
              node_template_name: template,
            },
          ],
        }).nodes[0].type,
    );
    expect(types).toEqual(Array(3).fill(NODE_TYPES.LLM_PROMPT));
  });
});
