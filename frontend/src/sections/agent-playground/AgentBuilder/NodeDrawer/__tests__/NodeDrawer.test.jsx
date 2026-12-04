/* eslint-disable react/prop-types */
import React, { useState } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useFormContext } from "react-hook-form";
import NodeDrawer from "../NodeDrawer";
import { useAgentPlaygroundStore } from "../../../store";

// Node detail responses keyed by "versionId:nodeId"; other keys are loading.
const details = vi.hoisted(() => new Map());
const mocks = vi.hoisted(() => ({
  ensureDraft: vi.fn(),
  deleteNodeApi: vi.fn(),
}));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeDetail: (_graphId, versionId, nodeId) => ({
    data: details.get(`${versionId}:${nodeId}`),
    isFetching: !!nodeId && !details.has(`${versionId}:${nodeId}`),
  }),
  deleteNodeApi: mocks.deleteNodeApi,
}));

// A form with one react-hook-form field and some component state, like the
// real node forms (e.g. model parameters live in component state).
vi.mock("../NodeConfigurationForm", () => ({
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

vi.mock("../NodeDrawerSkeleton", () => ({
  default: () => <div data-testid="node-drawer-skeleton" />,
}));

vi.mock("../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: mocks.ensureDraft }),
}));

vi.mock("../../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));

vi.mock("../../../components/NodeCard", () => ({ default: () => <div /> }));

vi.mock("../../../components/PanelErrorBoundary", () => ({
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

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
const judge = {
  id: "old",
  type: "eval",
  position: { x: 0, y: 0 },
  data: { label: "Judge" },
};

function Drawer() {
  const node = useAgentPlaygroundStore((s) => s.selectedNode);
  return (
    <NodeDrawer
      open={!!node}
      onClose={() => {}}
      node={node}
      width={500}
      isResizing={false}
      onResizeStart={() => {}}
    />
  );
}

function renderDrawer() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Drawer />
    </QueryClientProvider>,
  );
}

const deleteIconButton = () =>
  document
    .querySelector('[data-icon="/assets/icons/ic_delete.svg"]')
    .closest("button");

// What a position-only draft does to the store: ids are remapped and the
// selection follows, while the version id only changes when the POST returns.
function remapToNewId() {
  const node = useAgentPlaygroundStore.getState().nodes[0];
  const remapped = { ...node, id: "new" };
  act(() => {
    useAgentPlaygroundStore.setState({
      nodes: [remapped],
      selectedNode: remapped,
    });
  });
}

function finishDraft() {
  act(() => {
    useAgentPlaygroundStore.setState((s) => ({
      currentAgent: { ...s.currentAgent, version_id: "v2", is_draft: true },
    }));
  });
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------
describe("NodeDrawer – node moved to a new draft version", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    details.clear();
    details.set("v1:old", { name: "Judge" });
    details.set("v2:new", { name: "Judge" });
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", version_id: "v1", is_draft: false },
      nodes: [judge],
      edges: [],
      selectedNode: judge,
    });
  });

  it("keeps unsaved edits when the open node is remapped to the new draft", () => {
    renderDrawer();
    fireEvent.change(screen.getByLabelText("Node name"), {
      target: { value: "Judge edited" },
    });
    fireEvent.click(screen.getByText("Bumped 0"));
    expect(useAgentPlaygroundStore.getState()._isNodeFormDirty).toBe(true);

    remapToNewId();
    // Still mounted, but out of reach while its id is from the old version.
    expect(screen.getByLabelText("Node name")).not.toBeVisible();
    expect(screen.getByTestId("node-drawer-skeleton")).toBeInTheDocument();

    finishDraft();

    const skeleton = screen.queryByTestId("node-drawer-skeleton");
    expect(skeleton).not.toBeInTheDocument();
    expect(screen.getByLabelText("Node name")).toBeVisible();
    expect(screen.getByLabelText("Node name")).toHaveValue("Judge edited");
    expect(screen.getByText("Bumped 1")).toBeInTheDocument();
    expect(useAgentPlaygroundStore.getState()._isNodeFormDirty).toBe(true);
  });

  it("hides the form and blocks delete while its node id is from the previous version", () => {
    renderDrawer();
    expect(screen.getByLabelText("Node name")).toBeInTheDocument();
    expect(deleteIconButton()).not.toBeDisabled();

    remapToNewId();

    expect(screen.queryByLabelText("Node name")).not.toBeInTheDocument();
    expect(screen.getByTestId("node-drawer-skeleton")).toBeInTheDocument();
    expect(deleteIconButton()).toBeDisabled();

    finishDraft();

    expect(screen.getByLabelText("Node name")).toBeInTheDocument();
    expect(deleteIconButton()).not.toBeDisabled();
  });

  it("does not delete through an open dialog while the node id is from the previous version", async () => {
    renderDrawer();
    fireEvent.click(deleteIconButton());
    expect(
      screen.getByRole("dialog", { name: "Delete Node" }),
    ).toBeInTheDocument();

    remapToNewId();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    });

    expect(mocks.ensureDraft).not.toHaveBeenCalled();
    expect(mocks.deleteNodeApi).not.toHaveBeenCalled();
    const ids = useAgentPlaygroundStore.getState().nodes.map((n) => n.id);
    expect(ids).toEqual(["new"]);
  });
});
