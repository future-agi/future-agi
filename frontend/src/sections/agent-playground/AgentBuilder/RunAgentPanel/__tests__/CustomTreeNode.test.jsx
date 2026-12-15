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

describe("CustomTreeNode duration", () => {
  it("keeps a real zero duration and shows a dash when none was reported", () => {
    const { unmount } = renderRow({
      id: "measured",
      type: "agent",
      name: "Measured",
      duration: 0,
    });
    expect(screen.getByText("0ms")).toBeInTheDocument();
    unmount();

    renderRow({ id: "unreported", type: "agent", name: "Unreported" });
    expect(screen.queryByText("0ms")).not.toBeInTheDocument();
    expect(screen.getByText("-")).toBeInTheDocument();
  });
});
