import { describe, it, expect, vi } from "vitest";
import React from "react";
import { render, screen } from "src/utils/test-utils";
import { CustomTreeNode } from "../CustomTreeNode";

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg-color" data-src={src} />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

const TOKENS_ICON = "/assets/icons/ic_tokens.svg";
const COST_ICON = "/assets/icons/components/ic_cost.svg";

const renderRow = (node) =>
  render(
    <CustomTreeNode
      node={node}
      depth={0}
      isSelected={false}
      isExpanded={false}
      hasChildren={false}
      onSelect={() => {}}
      onToggle={() => {}}
    />,
  );

const icons = () =>
  screen.getAllByTestId("svg-color").map((el) => el.dataset.src);

describe("CustomTreeNode metrics", () => {
  it("keeps real zeros and hides tokens, cost and duration that were not reported", () => {
    const { unmount } = renderRow({
      id: "measured",
      type: "agent",
      name: "Measured",
      duration: 0,
      tokens: 0,
      cost: 0,
    });
    expect(icons()).toEqual(expect.arrayContaining([TOKENS_ICON, COST_ICON]));
    expect(screen.getByText("0ms")).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
    expect(screen.getByText("0.0000")).toBeInTheDocument();
    unmount();

    renderRow({ id: "unreported", type: "agent", name: "Unreported" });
    expect(icons()).not.toContain(TOKENS_ICON);
    expect(icons()).not.toContain(COST_ICON);
    expect(screen.queryByText("0.0000")).not.toBeInTheDocument();
    expect(screen.queryByText("0ms")).not.toBeInTheDocument();
    expect(screen.getByText("-")).toBeInTheDocument();
  });
});
