/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, act } from "src/utils/test-utils";
import { renderHook } from "@testing-library/react";
import { resolveNodeType, useNodeTypes } from "../registry";
import GenericNode from "../GenericNode";
import UnavailableNode from "../UnavailableNode";
import { useNodeTemplateStore } from "../templateStore";
import useBaseNodeState from "../../AgentBuilder/nodes/hooks/useBaseNodeState";
import useBaseNodeActions from "../../AgentBuilder/nodes/hooks/useBaseNodeActions";
import {
  ALL_TEMPLATES,
  CODE_TEMPLATE_OFF,
  HTTP_TEMPLATE,
  outputPort,
} from "./fixtures";

const mockUpdateNodeInternals = vi.fn();
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeTemplates: () => ({ data: [], isLoading: false }),
}));
vi.mock("@xyflow/react", () => ({
  Handle: ({ id, type, isConnectable }) => (
    <div
      data-testid={`handle-${type}-${id}`}
      data-connectable={String(!!isConnectable)}
    />
  ),
  Position: { Left: "left", Right: "right" },
  useUpdateNodeInternals: () => mockUpdateNodeInternals,
}));
vi.mock("../../AgentBuilder/nodes/hooks/useBaseNodeState", () => ({
  default: vi.fn(),
}));
vi.mock("../../AgentBuilder/nodes/hooks/useBaseNodeActions", () => ({
  default: vi.fn(),
}));
vi.mock("../../AgentBuilder/nodes/hooks/useBaseNodeStyles", () => ({
  default: () => ({
    boxSx: {},
    borderColor: "#999",
    theme: { palette: { green: { 500: "#0a0" } } },
  }),
}));
vi.mock("../../components/NodeSelectionPopper", () => ({
  default: () => null,
}));
vi.mock("../../AgentBuilder/nodes/StartIndicator", () => ({
  default: () => <div data-testid="start-indicator" />,
}));
vi.mock("../../AgentBuilder/nodes/EditableLabel", () => ({
  default: ({ label }) => <div data-testid="editable-label">{label}</div>,
}));

const handleDeleteClick = vi.fn();
const baseState = {
  hasIncomingEdge: true,
  hasOutgoingEdge: false,
  isRunning: false,
  isCompleted: false,
  isError: false,
  isWorkflowRunning: false,
  isReadOnly: false,
};

const branchPorts = [
  { id: "in", display_name: "in", direction: "input" },
  outputPort("if", { metadata: { branch_label: "Is VIP" } }),
  outputPort("else"),
];

const renderNode = (props) =>
  render(
    <GenericNode
      id="n1"
      type="conditional"
      isConnectable
      data={{}}
      {...props}
    />,
  );

beforeEach(() => {
  vi.clearAllMocks();
  useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
  useBaseNodeState.mockReturnValue(baseState);
  useBaseNodeActions.mockReturnValue({
    handleNodeClick: vi.fn(),
    handleAddClick: vi.fn(),
    handlePopperClose: vi.fn(),
    handleNodeSelect: vi.fn(),
    handleDeleteClick,
    popperOpen: false,
    addButtonRef: { current: null },
  });
});

describe("GenericNode", () => {
  it("renders one source handle per output port with port labels", () => {
    renderNode({ data: { label: "route", ports: branchPorts } });
    expect(screen.getByText("route")).toBeInTheDocument();
    expect(screen.getByTestId("handle-target-input")).toBeInTheDocument();
    expect(screen.getByTestId("handle-source-port:if")).toBeInTheDocument();
    expect(screen.getByTestId("handle-source-port:else")).toBeInTheDocument();
    expect(screen.queryByTestId("handle-source-output")).toBeNull();
    expect(screen.getByText("Is VIP")).toBeInTheDocument();
    expect(screen.getByText("else")).toBeInTheDocument();
    expect(screen.queryByTestId("editable-label")).toBeNull();
    expect(mockUpdateNodeInternals).toHaveBeenCalledWith("n1");
  });

  it("re-measures only when the port list changes", () => {
    const { rerender } = renderNode({
      data: { label: "route", ports: branchPorts },
    });
    const calls = mockUpdateNodeInternals.mock.calls.length;
    rerender(
      <GenericNode
        id="n1"
        type="conditional"
        isConnectable
        data={{ label: "renamed", ports: [...branchPorts] }}
      />,
    );
    expect(mockUpdateNodeInternals.mock.calls.length).toBe(calls);
    rerender(
      <GenericNode
        id="n1"
        type="conditional"
        isConnectable
        data={{
          label: "renamed",
          ports: [...branchPorts, outputPort("vip")],
        }}
      />,
    );
    expect(mockUpdateNodeInternals.mock.calls.length).toBe(calls + 1);
    expect(screen.getByTestId("handle-source-port:vip")).toBeInTheDocument();
  });

  it("renders a single output handle without port rename for derived ports", () => {
    renderNode({
      type: "web_fetch",
      data: { label: "fetch", ports: [outputPort("body"), outputPort("raw")] },
    });
    expect(screen.getByTestId("handle-source-output")).toBeInTheDocument();
    // Derived outputs are listed read-only, without their own handles.
    const rows = screen.getByTestId("generic-node-outputs");
    expect(rows).toHaveTextContent("body");
    expect(rows).toHaveTextContent("raw");
    expect(screen.queryByTestId("handle-source-port:body")).toBeNull();
    expect(screen.queryByTestId("editable-label")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Delete canvas node: fetch" }),
    ).toBeInTheDocument();
  });

  it("allows a port rename on single-port nodes that do not derive ports", () => {
    useNodeTemplateStore.setState({
      templates: [
        {
          ...HTTP_TEMPLATE,
          name: "static_node",
          ports: { derives_ports: false },
        },
      ],
      loaded: true,
    });
    renderNode({
      type: "static_node",
      data: { label: "s", ports: [outputPort("result")] },
    });
    expect(screen.getByTestId("editable-label")).toHaveTextContent("result");
  });

  it("hides edit affordances when read-only and blocks connections", () => {
    useBaseNodeState.mockReturnValue({
      ...baseState,
      isReadOnly: true,
      hasIncomingEdge: false,
      isRunning: true,
    });
    renderNode({ type: "web_fetch", data: { label: "fetch" } });
    expect(
      screen.queryByRole("button", { name: /Delete canvas node/ }),
    ).toBeNull();
    expect(screen.getByTestId("start-indicator")).toBeInTheDocument();
    expect(screen.getByTestId("handle-source-output")).toHaveAttribute(
      "data-connectable",
      "false",
    );
  });

  it("renders the unavailable card for unknown and disabled templates", () => {
    renderNode({ type: "gone_template", data: { label: "old step" } });
    expect(screen.getByTestId("unavailable-node-n1")).toBeInTheDocument();
    expect(screen.getByText("old step")).toBeInTheDocument();
    expect(
      screen.getByText("This step type is not available."),
    ).toBeInTheDocument();
  });

  it("renders a neutral card while templates are loading", () => {
    act(() => useNodeTemplateStore.setState({ templates: [], loaded: false }));
    renderNode({ type: "conditional", data: { label: "waiting" } });
    expect(screen.queryByTestId("unavailable-node-n1")).toBeNull();
    expect(screen.getByTestId("generic-node-n1")).toBeInTheDocument();
  });
});

const unavailableEntry = (type) =>
  resolveNodeType(renderHook(() => useNodeTypes()).result.current, type);

describe("UnavailableNode", () => {
  it("shows icon, name, reason and Delete only", () => {
    render(
      <UnavailableNode
        id="n2"
        entry={unavailableEntry(CODE_TEMPLATE_OFF.name)}
        data={{ label: "my code", ports: [outputPort("result")] }}
      />,
    );
    expect(screen.getByText("my code")).toBeInTheDocument();
    expect(
      screen.getByText("Code execution is turned off on this deployment."),
    ).toBeInTheDocument();
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(handleDeleteClick).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("handle-source-port:result")).toHaveAttribute(
      "data-connectable",
      "false",
    );
    expect(screen.getByTestId("handle-target-input")).toHaveAttribute(
      "data-connectable",
      "false",
    );
  });

  it("has no Delete for read-only users", () => {
    useBaseNodeState.mockReturnValue({ ...baseState, isReadOnly: true });
    render(
      <UnavailableNode id="n2" entry={unavailableEntry("unknown")} data={{}} />,
    );
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("unknown")).toBeInTheDocument();
  });
});
