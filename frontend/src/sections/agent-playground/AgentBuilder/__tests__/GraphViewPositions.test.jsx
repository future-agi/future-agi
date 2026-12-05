/* eslint-disable react/prop-types */
import React, { useState } from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ReactFlowProvider, useReactFlow } from "@xyflow/react";
import { useFormContext } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import GraphView from "../GraphView";
import NodeDrawer from "../NodeDrawer/NodeDrawer";
import SaveDraftProvider from "../SaveDraftProvider";
import { useSaveDraftContext } from "../saveDraftContext";
import { useAgentPlaygroundStore, useWorkflowRunStore } from "../../store";

// The real GraphView, SaveDraftProvider, store and ReactFlow canvas are
// used. jsdom cannot run a pointer drag, so the test ends drags through the
// canvas's own onNodeDragStart/onNodeDragStop props.
const flow = vi.hoisted(() => ({ props: null }));
const api = vi.hoisted(() => ({
  createVersion: vi.fn(),
  updateNode: vi.fn(),
  createConnection: vi.fn(),
  deleteNode: vi.fn(),
}));
// Node detail responses keyed by "versionId:nodeId"; other keys are loading.
const details = vi.hoisted(() => new Map());

vi.mock("@xyflow/react", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ReactFlow: (props) => {
      flow.props = props;
      return <actual.ReactFlow {...props} />;
    },
  };
});

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useCreateVersion: () => ({ mutate: api.createVersion }),
  useSaveDraftVersion: () => ({ mutate: vi.fn() }),
  updateNodeApi: api.updateNode,
  createConnectionApi: api.createConnection,
  deleteConnectionApi: vi.fn(),
  deleteNodeApi: api.deleteNode,
  addNodeApi: vi.fn(),
  useGetNodeDetail: (_graphId, versionId, nodeId) => ({
    data: details.get(`${versionId}:${nodeId}`),
    isFetching: !!nodeId && !details.has(`${versionId}:${nodeId}`),
  }),
}));

// NodeDrawer's form: one react-hook-form field, like NodeDrawer.test.jsx.
vi.mock("../NodeDrawer/NodeConfigurationForm", () => ({
  default: function NodeFormStub() {
    const { register } = useFormContext();
    const [bumps, setBumps] = useState(0);
    return (
      <>
        <input aria-label="Node name" {...register("name")} />
        <button type="button" onClick={() => setBumps((b) => b + 1)}>
          Bumped {bumps}
        </button>
      </>
    );
  },
}));

vi.mock("../NodeDrawer/NodeDrawerSkeleton", () => ({
  default: () => <div data-testid="node-drawer-skeleton" />,
}));

vi.mock("../../components/NodeCard", () => ({ default: () => <div /> }));

vi.mock("../../components/PanelErrorBoundary", () => ({
  default: ({ children }) => <>{children}</>,
}));

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-icon={src} />,
}));

vi.mock("src/components/custom-dialog", () => ({
  ConfirmDialog: ({ open, title, action }) =>
    open ? (
      <div role="dialog" aria-label={title}>
        {action}
      </div>
    ) : null,
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("../nodes", () => ({
  PromptNode: () => <div />,
  AgentNode: () => <div />,
  EvalNode: () => <div />,
}));

vi.mock("../edges", () => ({
  AnimatedEdge: () => <div />,
}));

vi.mock("../../components/ConfirmationDialog", () => ({
  ConfirmationDialog: ({ open, onConfirm }) =>
    open ? <button onClick={onConfirm}>Confirm delete</button> : null,
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn() },
}));

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
let draftContext;
function CaptureDraftContext() {
  draftContext = useSaveDraftContext();
  return null;
}

let reactFlow;
function CaptureFlow() {
  reactFlow = useReactFlow();
  return null;
}

const START = { a: { x: 0, y: 0 }, b: { x: 200, y: 0 } };

function setAgent({ isDraft, ...rest } = {}) {
  useAgentPlaygroundStore.setState({
    currentAgent: {
      id: "g1",
      version_id: "v1",
      is_draft: isDraft,
      version_status: isDraft ? "draft" : "active",
    },
    nodes: [
      { id: "a", type: "eval", position: START.a, data: { label: "A" } },
      { id: "b", type: "eval", position: START.b, data: { label: "B" } },
    ],
    edges: [],
    ...rest,
  });
}

// The drawer as AgentBuilder mounts it: open on the selected node.
function Drawer() {
  const node = useAgentPlaygroundStore((s) => s.selectedNode);
  return (
    <NodeDrawer
      open={!!node}
      onClose={() => useAgentPlaygroundStore.getState().clearSelectedNode()}
      node={node}
      width={500}
      isResizing={false}
      onResizeStart={() => {}}
    />
  );
}

function renderCanvas({ withDrawer = false } = {}) {
  const onCreateDraft = (version) =>
    useAgentPlaygroundStore.setState((s) => ({
      currentAgent: { ...s.currentAgent, version_id: version.id },
    }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ReactFlowProvider>
        <SaveDraftProvider onCreateDraft={onCreateDraft}>
          <GraphView />
          {withDrawer && <Drawer />}
          <CaptureDraftContext />
          <CaptureFlow />
        </SaveDraftProvider>
      </ReactFlowProvider>
    </QueryClientProvider>,
  );
}

const storeNode = (label) =>
  useAgentPlaygroundStore.getState().nodes.find((n) => n.data.label === label);

// Moves the nodes in the store (as ReactFlow does while dragging) and ends
// the drag through the canvas callbacks.
function drag(positions) {
  const ids = Object.keys(positions);
  const pick = () =>
    useAgentPlaygroundStore.getState().nodes.filter((n) => ids.includes(n.id));
  const before = pick();
  act(() => flow.props.onNodeDragStart({}, before[0], before));
  const changes = ids.map((id) => ({
    type: "position",
    id,
    position: positions[id],
  }));
  act(() => useAgentPlaygroundStore.getState().onNodesChange(changes));
  const after = pick();
  act(() => flow.props.onNodeDragStop({}, after[0], after));
}

const advance = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

const flush = () =>
  act(async () => {
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });

async function finishDraftPost() {
  const [, callbacks] = api.createVersion.mock.calls[0];
  await act(async () => {
    callbacks.onSuccess({ data: { result: { id: "v2" } } });
  });
  await flush();
}

// Position changes as xyflow sends them during and at the end of a drag.
function moveNode(id, position, dragging) {
  const change = { type: "position", id, position, dragging };
  act(() => useAgentPlaygroundStore.getState().onNodesChange([change]));
}

// A dirty drawer form, then a drag on a saved agent, then a connection made
// within 500 ms: the connection's ensureDraft opens the discard prompt and
// the drag's save comes due while it is open.
async function dragThenConnectWithPrompt() {
  setAgent({ isDraft: false });
  useAgentPlaygroundStore.setState({
    selectedNode: storeNode("A"),
    _isNodeFormDirty: true,
  });
  renderCanvas();

  drag({ b: { x: 300, y: 80 } });
  act(() => {
    flow.props.onConnect({ source: "a", target: "b" });
  });
  await flush();
  expect(useAgentPlaygroundStore.getState().draftConfirmDialog.open).toBe(true);

  await advance(1000);
  expect(api.createVersion).not.toHaveBeenCalled();
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------
describe("GraphView – node positions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    useAgentPlaygroundStore.getState().reset();
    useWorkflowRunStore.getState().reset();
    api.updateNode.mockResolvedValue({});
    api.createConnection.mockResolvedValue({});
    details.clear();
    draftContext = null;
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("saves a drag on a saved agent by creating a draft with the new position", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    drag({ a: { x: 50, y: 60 } });
    await advance(700);

    expect(api.createVersion).toHaveBeenCalledTimes(1);
    const [{ graphId, payload }] = api.createVersion.mock.calls[0];
    expect(graphId).toBe("g1");
    const postedA = payload.nodes.find((n) => n.name === "A");
    expect(postedA.position).toEqual({ x: 50, y: 60 });

    await finishDraftPost();
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(useAgentPlaygroundStore.getState().currentAgent).toMatchObject({
      version_id: "v2",
      is_draft: true,
    });
    expect(storeNode("A").position).toEqual({ x: 50, y: 60 });
  });

  it("leaves an open form with unsaved edits alone when a drag creates the draft", async () => {
    setAgent({ isDraft: false });
    useAgentPlaygroundStore.setState({
      selectedNode: storeNode("A"),
      _isNodeFormDirty: true,
    });
    renderCanvas();

    drag({ b: { x: 300, y: 80 } });
    await advance(700);

    const state = useAgentPlaygroundStore.getState();
    expect(state.draftConfirmDialog.open).toBe(false);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    expect(state._isNodeFormDirty).toBe(true);
    // The drawer stays open and follows the node to its new draft id.
    expect(state.selectedNode?.data.label).toBe("A");
    expect(state.selectedNode.id).toBe(storeNode("A").id);
    expect(state.selectedNode.id).not.toBe("a");

    await finishDraftPost();
    expect(useAgentPlaygroundStore.getState()._isNodeFormDirty).toBe(true);
    expect(useAgentPlaygroundStore.getState().selectedNode?.data.label).toBe(
      "A",
    );
  });

  it("does not PATCH previous-version ids or show an error when another edit created the draft", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    // The drag ends first, then another edit starts the draft.
    drag({ a: { x: 40, y: 40 } });
    act(() => {
      draftContext.ensureDraft();
    });
    await advance(200);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    const [{ payload }] = api.createVersion.mock.calls[0];
    expect(payload.nodes.find((n) => n.name === "A").position).toEqual({
      x: 40,
      y: 40,
    });

    // The drag's save runs while that draft POST is in flight.
    await advance(300);
    await finishDraftPost();

    expect(api.createVersion).toHaveBeenCalledTimes(1);
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(storeNode("A").position).toEqual({ x: 40, y: 40 });
  });

  it("PATCHes the new draft's ids when a drag ends while another edit's draft is in flight", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    act(() => {
      draftContext.ensureDraft();
    });
    await advance(200);
    expect(api.createVersion).toHaveBeenCalledTimes(1);

    const remappedA = storeNode("A").id;
    expect(remappedA).not.toBe("a");
    drag({ [remappedA]: { x: 70, y: 90 } });
    await advance(500);
    await finishDraftPost();

    expect(api.updateNode).toHaveBeenCalledTimes(1);
    expect(api.updateNode).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v2",
      nodeId: remappedA,
      data: { position: { x: 70, y: 90 } },
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("moves the nodes back when the draft cannot be created", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    drag({ a: { x: 99, y: 99 } });
    await advance(700);
    expect(api.createVersion).toHaveBeenCalledTimes(1);

    const [, callbacks] = api.createVersion.mock.calls[0];
    await act(async () => {
      callbacks.onError();
    });
    await flush();

    const state = useAgentPlaygroundStore.getState();
    expect(state.currentAgent.is_draft).toBe(false);
    expect(storeNode("A").id).toBe("a");
    expect(storeNode("A").position).toEqual(START.a);
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Failed to save positions",
      expect.anything(),
    );
  });

  it("PATCHes every node of a multi-select drag on a draft", async () => {
    setAgent({ isDraft: true });
    renderCanvas();

    drag({ a: { x: 10, y: 10 }, b: { x: 210, y: 10 } });
    await advance(500);
    await flush();

    expect(api.createVersion).not.toHaveBeenCalled();
    expect(api.updateNode).toHaveBeenCalledTimes(2);
    expect(api.updateNode).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v1",
      nodeId: "a",
      data: { position: { x: 10, y: 10 } },
    });
    expect(api.updateNode).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v1",
      nodeId: "b",
      data: { position: { x: 210, y: 10 } },
    });
  });

  it("PATCHes the latest position when a node moves again before the save runs", async () => {
    setAgent({ isDraft: true });
    renderCanvas();

    drag({ a: { x: 10, y: 10 } });
    const again = { type: "position", id: "a", position: { x: 15, y: 25 } };
    act(() => useAgentPlaygroundStore.getState().onNodesChange([again]));
    await advance(500);
    await flush();

    expect(api.updateNode).toHaveBeenCalledTimes(1);
    expect(api.updateNode).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v1",
      nodeId: "a",
      data: { position: { x: 15, y: 25 } },
    });
  });

  it("rolls back and reports when the position PATCH fails", async () => {
    api.updateNode.mockRejectedValue(new Error("boom"));
    setAgent({ isDraft: true });
    renderCanvas();

    drag({ a: { x: 10, y: 10 }, b: { x: 210, y: 10 } });
    await advance(500);
    await flush();

    expect(storeNode("A").position).toEqual(START.a);
    expect(storeNode("B").position).toEqual(START.b);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to save positions", {
      variant: "error",
    });
  });

  it("waits for another edit's discard prompt, then joins its draft when confirmed", async () => {
    await dragThenConnectWithPrompt();

    await act(async () => {
      useAgentPlaygroundStore.getState().confirmDraftDialog();
    });
    await flush();
    await advance(200);

    expect(api.createVersion).toHaveBeenCalledTimes(1);
    const [{ payload }] = api.createVersion.mock.calls[0];
    expect(payload.nodes.find((n) => n.name === "B").position).toEqual({
      x: 300,
      y: 80,
    });
    expect(payload.node_connections).toHaveLength(1);

    await finishDraftPost();
    await advance(1000);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    expect(api.createConnection).not.toHaveBeenCalled();
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("waits for another edit's discard prompt, then drafts without the cancelled edit", async () => {
    await dragThenConnectWithPrompt();

    await act(async () => {
      useAgentPlaygroundStore.getState().closeDraftConfirmDialog();
    });
    await flush();
    await advance(200);

    expect(api.createVersion).toHaveBeenCalledTimes(1);
    const [{ payload }] = api.createVersion.mock.calls[0];
    expect(payload.node_connections).toEqual([]);
    expect(payload.nodes.find((n) => n.name === "B").position).toEqual({
      x: 300,
      y: 80,
    });

    await finishDraftPost();
    await advance(1000);
    expect(useAgentPlaygroundStore.getState().edges).toEqual([]);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    expect(api.createConnection).not.toHaveBeenCalled();
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("holds the draft's id remap until a drag in progress ends", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    drag({ a: { x: 50, y: 60 } });
    await advance(600);
    // The first drag's save has started the draft; a second drag is under
    // way when its POST would remap the ids.
    const b = storeNode("B");
    act(() => flow.props.onNodeDragStart({}, b, [b]));
    moveNode("b", { x: 250, y: 20 }, true);
    await advance(1000);
    expect(api.createVersion).not.toHaveBeenCalled();
    expect(storeNode("B").id).toBe("b");

    moveNode("b", { x: 320, y: 40 }, false);
    const released = storeNode("B");
    act(() => flow.props.onNodeDragStop({}, released, [released]));
    await advance(200);

    expect(api.createVersion).toHaveBeenCalledTimes(1);
    const [{ payload }] = api.createVersion.mock.calls[0];
    const posted = (name) => payload.nodes.find((n) => n.name === name);
    expect(posted("A").position).toEqual({ x: 50, y: 60 });
    expect(posted("B").position).toEqual({ x: 320, y: 40 });

    await finishDraftPost();
    await advance(1000);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    expect(api.updateNode).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(storeNode("B").position).toEqual({ x: 320, y: 40 });
  });

  it("keeps a dirty drawer's edits open through a drag-created draft", async () => {
    details.set("v1:a", { name: "A" });
    setAgent({ isDraft: false });
    useAgentPlaygroundStore.setState({ selectedNode: storeNode("A") });
    renderCanvas({ withDrawer: true });

    fireEvent.change(screen.getByLabelText("Node name"), {
      target: { value: "A edited" },
    });
    fireEvent.click(screen.getByText("Bumped 0"));
    expect(useAgentPlaygroundStore.getState()._isNodeFormDirty).toBe(true);

    drag({ b: { x: 300, y: 80 } });
    await advance(700);

    expect(useAgentPlaygroundStore.getState().draftConfirmDialog.open).toBe(
      false,
    );
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    // Ids are remapped; the form waits, hidden, for the new version.
    const newA = storeNode("A").id;
    expect(newA).not.toBe("a");
    expect(screen.getByTestId("node-drawer-skeleton")).toBeInTheDocument();
    expect(screen.getByLabelText("Node name")).not.toBeVisible();

    details.set(`v2:${newA}`, { name: "A" });
    await finishDraftPost();

    const state = useAgentPlaygroundStore.getState();
    expect(state.currentAgent).toMatchObject({ version_id: "v2" });
    expect(state.selectedNode?.id).toBe(newA);
    expect(state._isNodeFormDirty).toBe(true);
    const skeleton = screen.queryByTestId("node-drawer-skeleton");
    expect(skeleton).not.toBeInTheDocument();
    expect(screen.getByLabelText("Node name")).toBeVisible();
    expect(screen.getByLabelText("Node name")).toHaveValue("A edited");
    expect(screen.getByText("Bumped 1")).toBeInTheDocument();
    expect(storeNode("B").position).toEqual({ x: 300, y: 80 });
    expect(api.updateNode).not.toHaveBeenCalled();
  });

  it("deletes a node confirmed on the canvas under the id a drag's draft gave it", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    // The delete dialog is open when the drag's save creates the draft.
    drag({ b: { x: 300, y: 80 } });
    act(() => {
      reactFlow.deleteElements({ nodes: [{ id: "a" }] });
    });
    await flush();
    expect(screen.getByText("Confirm delete")).toBeInTheDocument();
    await advance(700);
    expect(api.createVersion).toHaveBeenCalledTimes(1);
    await finishDraftPost();
    const newA = storeNode("A").id;
    expect(newA).not.toBe("a");

    fireEvent.click(screen.getByText("Confirm delete"));
    await flush();
    await flush();

    expect(api.deleteNode).toHaveBeenCalledTimes(1);
    expect(api.deleteNode).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v2",
      nodeId: newA,
    });
    expect(storeNode("A")).toBeUndefined();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("puts the nodes back instead of creating a draft when a run starts before the save", async () => {
    setAgent({ isDraft: false });
    renderCanvas();

    drag({ a: { x: 50, y: 60 } });
    act(() => useWorkflowRunStore.getState().startRun());
    await advance(1000);
    await flush();

    expect(api.createVersion).not.toHaveBeenCalled();
    expect(api.updateNode).not.toHaveBeenCalled();
    const state = useAgentPlaygroundStore.getState();
    expect(state.currentAgent.is_draft).toBe(false);
    expect(storeNode("A").position).toEqual(START.a);
    expect(useWorkflowRunStore.getState().isRunning).toBe(true);
  });
});
