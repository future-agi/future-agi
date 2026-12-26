import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DagTestPanel from "../DagTestPanel";
import { blankDag, newNode, pointEdge, updateNode } from "../dagEditorModel";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: mocks.post },
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws" }),
}));

/** One question that names no judge, and its two scores. */
const treeWithoutJudge = () => {
  let dag = updateNode(blankDag(), "n1", { question: "Is it polite?" });
  dag = pointEdge(dag, "n1", 0, "new:leaf");
  dag = pointEdge(dag, "n1", 1, "new:leaf");
  dag = updateNode(dag, "leaf1", { label: "Good", score: 1 });
  return updateNode(dag, "leaf2", { label: "Bad", score: 0 });
};

const fillOutput = () => {
  fireEvent.click(screen.getByRole("button", { name: "Type values" }));
  fireEvent.change(screen.getByLabelText("Sample output"), {
    target: { value: "Hello" },
  });
};

describe("Test on a row of a decision tree", () => {
  beforeEach(() => {
    mocks.post.mockReset();
  });

  it("says the server's own reason when it refuses the tree", async () => {
    // utils/axios rejects with the response body itself.
    mocks.post.mockRejectedValue({
      statusCode: 400,
      errors: ["Question 1 needs a judge"],
    });
    render(<DagTestPanel dag={treeWithoutJudge()} threshold={0.5} />);
    fillOutput();
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(
      await screen.findByText("Question 1 needs a judge"),
    ).toBeInTheDocument();
  });

  it("asks for the eval of a new Eval node before asking the server", () => {
    const dag = treeWithoutJudge();
    render(
      <DagTestPanel
        dag={{ ...dag, nodes: [...dag.nodes, newNode(dag, "eval")] }}
        threshold={0.5}
      />,
    );
    fillOutput();
    expect(screen.getByTestId("dag-test-reasons")).toHaveTextContent(
      "Pick an eval for each Eval node",
    );
    expect(screen.getByRole("button", { name: "Test" })).toBeDisabled();
    expect(mocks.post).not.toHaveBeenCalled();
  });
});
