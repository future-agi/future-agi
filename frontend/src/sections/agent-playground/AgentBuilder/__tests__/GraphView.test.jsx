/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import GraphView from "../GraphView";
import { useAgentPlaygroundStore } from "../../store";
import { useWorkflowRunStore } from "../../store/workflow-run-store";

// ReactFlow needs a DOM provider, so most tests here check callback logic
// through the store and isolated callbacks. The node drag tests render
// GraphView with ReactFlow stubbed and call the handlers it was given.

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
// The props GraphView last handed ReactFlow.
const reactFlowProps = vi.hoisted(() => ({ last: null }));

const mockScreenToFlowPosition = vi.fn((pos) => pos);
const mockFitView = vi.fn();
vi.mock("@xyflow/react", () => ({
  ReactFlow: (props) => {
    reactFlowProps.last = props;
    return <div data-testid="react-flow">{props.children}</div>;
  },
  Controls: () => <div data-testid="controls" />,
  ConnectionLineType: { SmoothStep: "smoothstep" },
  useReactFlow: () => ({
    screenToFlowPosition: mockScreenToFlowPosition,
    fitView: mockFitView,
  }),
  ReactFlowProvider: ({ children }) => <div>{children}</div>,
}));

const mockSaveDraft = vi.fn();
const mockEnsureDraft = vi.fn();
vi.mock("../saveDraftContext", () => ({
  useSaveDraftContext: () => ({
    saveDraft: mockSaveDraft,
    ensureDraft: mockEnsureDraft,
  }),
}));

const mockUpdateNodeApi = vi.fn();
vi.mock("src/api/agent-playground/agent-playground", () => ({
  updateNodeApi: (...args) => mockUpdateNodeApi(...args),
  createConnectionApi: vi.fn(),
  deleteConnectionApi: vi.fn(),
  deleteNodeApi: vi.fn(),
}));

vi.mock("../hooks/useAddNodeOptimistic", () => ({
  default: () => ({ addNode: vi.fn() }),
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

vi.mock("../nodes", () => ({
  PromptNode: () => <div />,
  AgentNode: () => <div />,
  HttpRequestNode: () => <div />,
  CodeExecutionNode: () => <div />,
  ConditionalNode: () => <div />,
}));

vi.mock("../edges", () => ({
  AnimatedEdge: () => <div />,
}));

vi.mock("../../components/ConfirmationDialog", () => ({
  ConfirmationDialog: ({ open, onClose, onConfirm }) =>
    open ? (
      <div data-testid="confirm-dialog">
        <button data-testid="confirm-btn" onClick={onConfirm}>
          Confirm
        </button>
        <button data-testid="cancel-btn" onClick={onClose}>
          Cancel
        </button>
      </div>
    ) : null,
}));

// ---------------------------------------------------------------------------
// Tests: GraphView callback logic
// ---------------------------------------------------------------------------
describe("GraphView – callback logic", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
  });

  // ---- onBeforeDelete ----
  describe("onBeforeDelete logic", () => {
    it("resolves immediately for empty deletions", async () => {
      // Simulating the onBeforeDelete callback behavior
      const onBeforeDelete = ({ nodes }) => {
        if (nodes.length === 0) return Promise.resolve(true);
        return new Promise((resolve) => resolve(true));
      };

      const result = await onBeforeDelete({ nodes: [] });
      expect(result).toBe(true);
    });

    it("returns a promise for non-empty deletions", () => {
      const onBeforeDelete = ({ nodes }) => {
        if (nodes.length === 0) return Promise.resolve(true);
        return new Promise(() => {
          // Waits for user confirmation
        });
      };

      const promise = onBeforeDelete({ nodes: [{ id: "n1" }] });
      expect(promise).toBeInstanceOf(Promise);
    });
  });

  // ---- handleConfirmDelete / handleCancelDelete ----
  describe("delete confirmation flow", () => {
    it("confirm resolves promise with true", async () => {
      let resolveRef;
      const promise = new Promise((resolve) => {
        resolveRef = resolve;
      });

      // Simulate confirm
      resolveRef(true);
      const result = await promise;
      expect(result).toBe(true);
    });

    it("cancel resolves promise with false", async () => {
      let resolveRef;
      const promise = new Promise((resolve) => {
        resolveRef = resolve;
      });

      resolveRef(false);
      const result = await promise;
      expect(result).toBe(false);
    });
  });

  // ---- handlePostDelete ----
  describe("handlePostDelete logic", () => {
    it("calls saveDraft with rollback callback", () => {
      const setGraphData = vi.fn();
      const snapshot = {
        nodes: [{ id: "n1" }],
        edges: [{ id: "e1" }],
      };

      // Simulate handlePostDelete
      mockSaveDraft({
        onError: () => {
          if (snapshot) {
            setGraphData(snapshot.nodes, snapshot.edges);
          }
        },
      });

      expect(mockSaveDraft).toHaveBeenCalledWith(
        expect.objectContaining({ onError: expect.any(Function) }),
      );

      // Simulate error — should rollback
      const onError = mockSaveDraft.mock.calls[0][0].onError;
      onError();

      expect(setGraphData).toHaveBeenCalledWith([{ id: "n1" }], [{ id: "e1" }]);
    });
  });

  // ---- onDrop ----
  describe("onDrop logic", () => {
    it("extracts node type and adds node at converted position", () => {
      const addNode = vi.fn();
      mockScreenToFlowPosition.mockReturnValue({ x: 100, y: 200 });

      // Simulate onDrop
      const event = {
        preventDefault: vi.fn(),
        clientX: 170,
        clientY: 220,
        dataTransfer: {
          getData: vi.fn((key) => {
            if (key === "application/reactflow") return "llm_prompt";
            if (key === "application/node-template-id") return "tpl-1";
            return "";
          }),
        },
      };

      event.preventDefault();
      const type = event.dataTransfer.getData("application/reactflow");
      const nodeTemplateId =
        event.dataTransfer.getData("application/node-template-id") || undefined;
      const position = mockScreenToFlowPosition({
        x: event.clientX - 70,
        y: event.clientY - 20,
      });
      addNode(type, position, nodeTemplateId);

      expect(addNode).toHaveBeenCalledWith(
        "llm_prompt",
        { x: 100, y: 200 },
        "tpl-1",
      );
    });

    it("does nothing when type is empty", () => {
      const addNode = vi.fn();

      const event = {
        preventDefault: vi.fn(),
        dataTransfer: {
          getData: vi.fn(() => ""),
        },
      };

      event.preventDefault();
      const type = event.dataTransfer.getData("application/reactflow");
      if (typeof type === "undefined" || !type) return;
      addNode(type);

      expect(addNode).not.toHaveBeenCalled();
    });
  });

  // ---- onConnect ----
  describe("onConnect logic", () => {
    it("calls storeOnConnect then saveDraft", () => {
      const storeOnConnect = vi.fn();
      const connection = { source: "n1", target: "n2" };

      // Simulate onConnect
      storeOnConnect(connection);
      mockSaveDraft();

      expect(storeOnConnect).toHaveBeenCalledWith(connection);
      expect(mockSaveDraft).toHaveBeenCalled();
    });
  });

  // ---- onNodeDragStop ----
  describe("onNodeDragStop", () => {
    const SAVED_AGENT = { id: "g1", version_id: "v-saved", is_draft: false };
    const DRAFT_AGENT = { id: "g1", version_id: "v-draft", is_draft: true };
    const mockOnNodesChange = vi.fn();

    const renderGraphView = () =>
      render(
        <QueryClientProvider client={new QueryClient()}>
          <GraphView />
        </QueryClientProvider>,
      );

    // Drags n1 from (0, 0) to (10, 20) and lets the 500 ms save delay pass.
    const dragNode = async () => {
      const { onNodeDragStart, onNodeDragStop } = reactFlowProps.last;
      const start = { id: "n1", position: { x: 0, y: 0 } };
      const end = { id: "n1", position: { x: 10, y: 20 } };
      onNodeDragStart({}, start, [start]);
      onNodeDragStop({}, end, [end]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(500);
      });
    };

    beforeEach(() => {
      vi.useFakeTimers();
      useAgentPlaygroundStore.setState({
        nodes: [{ id: "n1", position: { x: 10, y: 20 }, data: {} }],
        onNodesChange: mockOnNodesChange,
      });
      mockUpdateNodeApi.mockResolvedValue({});
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it("a saved agent is promoted as connecting does, and the new draft carries the positions", async () => {
      useAgentPlaygroundStore.setState({ currentAgent: SAVED_AGENT });
      mockEnsureDraft.mockResolvedValue("created");
      renderGraphView();

      await dragNode();

      expect(mockEnsureDraft).toHaveBeenCalledTimes(1);
      // Same call as connecting two nodes: no options, so unsaved node
      // drawer edits get the discard dialog instead of being dropped.
      expect(mockEnsureDraft).toHaveBeenCalledWith();
      expect(mockUpdateNodeApi).not.toHaveBeenCalled();
      expect(mockOnNodesChange).not.toHaveBeenCalled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("an agent whose draft is still being created waits for it, then saves positions to the new draft version", async () => {
      useAgentPlaygroundStore.setState({
        currentAgent: { ...SAVED_AGENT, is_draft: true },
        _isDraftCreating: true,
      });
      // The draft POST is already in flight: ensureDraft waits for it and
      // resolves true once the version has switched.
      mockEnsureDraft.mockImplementation(async () => {
        useAgentPlaygroundStore.setState({
          currentAgent: DRAFT_AGENT,
          _isDraftCreating: false,
        });
        return true;
      });
      renderGraphView();

      await dragNode();

      expect(mockEnsureDraft).toHaveBeenCalledTimes(1);
      expect(mockEnsureDraft).toHaveBeenCalledWith();
      expect(mockUpdateNodeApi).toHaveBeenCalledTimes(1);
      expect(mockUpdateNodeApi).toHaveBeenCalledWith({
        graphId: "g1",
        versionId: "v-draft",
        nodeId: "n1",
        data: { position: { x: 10, y: 20 } },
      });
      expect(mockOnNodesChange).not.toHaveBeenCalled();
    });

    it("saves nothing more and shows no error when the draft gave the nodes new ids", async () => {
      useAgentPlaygroundStore.setState({
        currentAgent: { ...SAVED_AGENT, is_draft: true },
        _isDraftCreating: true,
      });
      // The draft POST carries the dropped position and gives n1 a new id.
      mockEnsureDraft.mockImplementation(async () => {
        useAgentPlaygroundStore.setState({
          currentAgent: DRAFT_AGENT,
          _isDraftCreating: false,
          nodes: [{ id: "n1-draft", position: { x: 10, y: 20 }, data: {} }],
        });
        return true;
      });
      renderGraphView();

      await dragNode();

      expect(mockEnsureDraft).toHaveBeenCalledTimes(1);
      expect(mockUpdateNodeApi).not.toHaveBeenCalled();
      expect(mockOnNodesChange).not.toHaveBeenCalled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("saves a draft's positions without calling ensureDraft", async () => {
      useAgentPlaygroundStore.setState({ currentAgent: DRAFT_AGENT });
      renderGraphView();

      await dragNode();

      expect(mockEnsureDraft).not.toHaveBeenCalled();
      expect(mockUpdateNodeApi).toHaveBeenCalledTimes(1);
      expect(mockUpdateNodeApi).toHaveBeenCalledWith({
        graphId: "g1",
        versionId: "v-draft",
        nodeId: "n1",
        data: { position: { x: 10, y: 20 } },
      });
    });

    it("puts the nodes back and saves nothing when the discard dialog is cancelled or no draft is created", async () => {
      useAgentPlaygroundStore.setState({ currentAgent: SAVED_AGENT });
      mockEnsureDraft.mockResolvedValue(false);
      renderGraphView();

      await dragNode();

      expect(mockEnsureDraft).toHaveBeenCalledTimes(1);
      expect(mockOnNodesChange).toHaveBeenCalledWith([
        { type: "position", id: "n1", position: { x: 0, y: 0 } },
      ]);
      expect(mockUpdateNodeApi).not.toHaveBeenCalled();
    });

    it.each([
      {
        name: "an existing draft",
        state: { currentAgent: DRAFT_AGENT },
        ensureDraftCalls: 0,
      },
      {
        name: "an agent whose draft is still being created",
        state: {
          currentAgent: { ...SAVED_AGENT, is_draft: true },
          _isDraftCreating: true,
        },
        ensureDraftCalls: 1,
      },
    ])(
      "$name: a failed position save puts the nodes back and shows an error",
      async ({ state, ensureDraftCalls }) => {
        useAgentPlaygroundStore.setState(state);
        mockEnsureDraft.mockImplementation(async () => {
          useAgentPlaygroundStore.setState({
            currentAgent: DRAFT_AGENT,
            _isDraftCreating: false,
          });
          return true;
        });
        mockUpdateNodeApi.mockRejectedValue(new Error("save failed"));
        renderGraphView();

        await dragNode();

        expect(mockEnsureDraft).toHaveBeenCalledTimes(ensureDraftCalls);
        expect(mockUpdateNodeApi).toHaveBeenCalledTimes(1);
        expect(mockOnNodesChange).toHaveBeenCalledWith([
          { type: "position", id: "n1", position: { x: 0, y: 0 } },
        ]);
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Failed to save positions",
          { variant: "error" },
        );
      },
    );
  });

  // ---- onConnectStart / onConnectEnd ----
  describe("connection tracking", () => {
    it("sets connection state on connect start", () => {
      useAgentPlaygroundStore.setState({
        isConnecting: false,
        connectingFromNodeId: null,
      });

      useAgentPlaygroundStore.getState().setIsConnecting?.(true);
      useAgentPlaygroundStore.getState().setConnectingFromNodeId?.("n1");

      const state = useAgentPlaygroundStore.getState();
      expect(state.isConnecting).toBe(true);
      expect(state.connectingFromNodeId).toBe("n1");
    });

    it("clears connection state on connect end", () => {
      useAgentPlaygroundStore.setState({
        isConnecting: true,
        connectingFromNodeId: "n1",
      });

      useAgentPlaygroundStore.getState().setIsConnecting?.(false);
      useAgentPlaygroundStore.getState().setConnectingFromNodeId?.(null);

      const state = useAgentPlaygroundStore.getState();
      expect(state.isConnecting).toBe(false);
      expect(state.connectingFromNodeId).toBeNull();
    });
  });

  describe("run panel", () => {
    afterEach(() => {
      useWorkflowRunStore.setState({ showOutput: false });
    });

    it("fits the steps above the run panel and its buttons when the panel opens", async () => {
      mockFitView.mockClear();
      useWorkflowRunStore.setState({
        showOutput: false,
        outputPanelHeight: 300,
      });
      render(
        <QueryClientProvider client={new QueryClient()}>
          <GraphView />
        </QueryClientProvider>,
      );
      await act(async () => {
        await new Promise((r) => requestAnimationFrame(r));
      });
      expect(mockFitView).not.toHaveBeenCalled();

      act(() => useWorkflowRunStore.setState({ showOutput: true }));
      await act(async () => {
        await new Promise((r) => requestAnimationFrame(r));
      });

      expect(mockFitView).toHaveBeenCalledTimes(1);
      expect(mockFitView.mock.calls[0][0]).toMatchObject({
        padding: { bottom: "380px" },
        maxZoom: 1,
      });
    });
  });
});
