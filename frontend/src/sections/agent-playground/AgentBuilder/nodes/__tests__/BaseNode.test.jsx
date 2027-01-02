/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import BaseNode from "../BaseNode";
import ConditionalNode from "../ConditionalNode";
import {
  AGENT_NODE,
  NODE_TYPES,
  PORT_DIRECTION,
} from "../../../utils/constants";
import { useNodeTemplateStore } from "../../../nodeKit/templateStore";
import {
  ALL_TEMPLATES,
  CONDITIONAL_TEMPLATE,
} from "../../../nodeKit/__tests__/fixtures";
import useBaseNodeState from "../hooks/useBaseNodeState";
import useBaseNodeActions from "../hooks/useBaseNodeActions";

// ---- Mocks ----
vi.mock("@xyflow/react", () => ({
  Handle: ({ id, type }) => <div data-testid={`handle-${type}-${id}`} />,
  Position: { Left: "left", Right: "right" },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, sx }) => (
    <span data-testid="iconify" data-icon={icon} data-color={sx?.color} />
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src, sx }) => (
    <span data-testid="svg" data-src={src} data-color={sx?.bgcolor} />
  ),
}));

vi.mock("../hooks/useBaseNodeState", () => ({
  default: vi.fn(),
}));

vi.mock("../hooks/useBaseNodeActions", () => ({
  default: vi.fn(),
}));

vi.mock("../../../components/NodeSelectionPopper", () => ({
  default: () => null,
}));

vi.mock("../StartIndicator", () => ({
  default: () => <div data-testid="start-indicator" />,
}));

const theme = createTheme({
  palette: {
    red: { 50: "#fff1f1", 500: "#ef4444", 700: "#dc2626", 800: "#991b1b" },
    green: { 50: "#ecfdf5", 500: "#22c55e" },
    blue: { 100: "#dbeafe", 500: "#3b82f6", 600: "#2563eb" },
    black: { 200: "#e5e7eb", 400: "#9ca3af", 800: "#1f2937" },
  },
});

const mockHandleDeleteClick = vi.fn();
const mockHandleNodeClick = vi.fn();

const defaultState = {
  nodeHeight: 40,
  selected: false,
  hasValidationError: false,
  hasIncomingEdge: true,
  hasOutgoingEdge: true,
  isRunning: false,
  isCompleted: false,
  isError: false,
  isWorkflowRunning: false,
  isReadOnly: false,
  preview: false,
};

function renderBaseNode(props = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <BaseNode
        id="node-1"
        type={NODE_TYPES.AGENT}
        isConnectable
        selected={false}
        data={{
          label: "Agent node",
          preview: false,
          ports: [{ id: "input", direction: PORT_DIRECTION.INPUT }],
        }}
        {...props}
      />
    </ThemeProvider>,
  );
}

describe("Unit: BaseNode", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
    mockHandleDeleteClick.mockImplementation((event) =>
      event.stopPropagation(),
    );
    useBaseNodeState.mockReturnValue(defaultState);
    useBaseNodeActions.mockReturnValue({
      handleNodeClick: mockHandleNodeClick,
      handleAddClick: vi.fn(),
      handlePopperClose: vi.fn(),
      handleNodeSelect: vi.fn(),
      handleDeleteClick: mockHandleDeleteClick,
      popperOpen: false,
      addButtonRef: { current: null },
    });
  });

  it("shows the real delete tooltip on hover and preserves delete clicks", async () => {
    renderBaseNode();

    const deleteButton = screen.getByRole("button", {
      name: "Delete canvas node: Agent node",
    });
    expect(deleteButton).toHaveClass("node-delete-btn");

    // The button starts with pointer-events disabled until the node hover/focus
    // selector reveals it. Hover the tooltip wrapper so the test exercises the
    // same always-hit-testable target used by the browser.
    fireEvent.mouseOver(deleteButton.parentElement);

    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Delete node");

    fireEvent.click(deleteButton);
    expect(mockHandleDeleteClick).toHaveBeenCalledTimes(1);
    expect(mockHandleNodeClick).not.toHaveBeenCalled();
  });

  it("names the delete button and shows its tooltip on keyboard focus", async () => {
    const user = userEvent.setup();
    renderBaseNode();

    await user.tab();

    expect(
      screen.getByRole("button", {
        name: "Delete canvas node: Agent node",
      }),
    ).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Delete node");
    expect(mockHandleDeleteClick).not.toHaveBeenCalled();
  });

  it("does not expose deletion to a read-only user", async () => {
    useBaseNodeState.mockReturnValue({ ...defaultState, isReadOnly: true });
    renderBaseNode();

    expect(
      screen.queryByRole("button", {
        name: /delete canvas node/i,
      }),
    ).not.toBeInTheDocument();
    await userEvent.setup().tab();
    expect(mockHandleDeleteClick).not.toHaveBeenCalled();
  });

  it("does not render the delete tooltip control in preview mode", () => {
    renderBaseNode({
      data: {
        label: "Agent node",
        preview: true,
        ports: [{ id: "input", direction: PORT_DIRECTION.INPUT }],
      },
    });

    expect(
      screen.queryByRole("button", { name: /delete canvas node/i }),
    ).not.toBeInTheDocument();
  });

  it("names an If/Else step and offers none of its outputs to rename", () => {
    render(
      <ThemeProvider theme={theme}>
        <ConditionalNode
          id="node-1"
          isConnectable
          data={{
            label: "Is it a refund",
            config: {
              branches: [{ id: "vip", label: "Refund", conditions: [] }],
            },
            ports: [
              { id: "p1", display_name: "vip", direction: "output" },
              { id: "p2", display_name: "else", direction: "output" },
            ],
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("Is it a refund")).toBeInTheDocument();
    expect(screen.getByText("Refund")).toBeInTheDocument();
    expect(screen.queryByText("vip")).not.toBeInTheDocument();
    // It can still be connected and deleted like any other step.
    expect(screen.getByTestId("handle-source-output")).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Delete canvas node: Is it a refund",
      }),
    ).toBeInTheDocument();
  });

  it("does not render the delete tooltip control while the workflow is running", () => {
    useBaseNodeState.mockReturnValue({
      ...defaultState,
      isWorkflowRunning: true,
    });

    renderBaseNode();

    expect(
      screen.queryByRole("button", { name: /delete canvas node/i }),
    ).not.toBeInTheDocument();
  });

  it("takes a template type's icon, colour and title from the served template", () => {
    renderBaseNode({
      type: CONDITIONAL_TEMPLATE.name,
      data: { label: "", preview: false, ports: [] },
    });

    const icon = screen
      .getAllByTestId("iconify")
      .find((el) => el.dataset.icon === "solar:routing-2-linear");
    expect(icon).toBeDefined();
    expect(icon.dataset.color).toBe("status.info.fg");
    expect(
      screen.getByRole("button", {
        name: `Delete canvas node: ${CONDITIONAL_TEMPLATE.display_name}`,
      }),
    ).toBeInTheDocument();
  });

  it("takes a palette-only type's svg icon, colour and title from its palette entry", () => {
    renderBaseNode({
      type: NODE_TYPES.AGENT,
      data: { label: "", preview: false, ports: [] },
    });

    const svg = screen
      .getAllByTestId("svg")
      .find((el) => el.dataset.src === AGENT_NODE.iconSrc);
    expect(svg).toBeDefined();
    expect(svg.dataset.color).toBe(AGENT_NODE.color);
    expect(
      screen.getByRole("button", {
        name: `Delete canvas node: ${AGENT_NODE.title}`,
      }),
    ).toBeInTheDocument();
  });
});
