import { describe, it, expect, vi } from "vitest";
import React from "react";
import { render, screen } from "src/utils/test-utils";
import { CustomTreeNode } from "../CustomTreeNode";
import { useNodeTemplateStore } from "../../../nodeKit/templateStore";
import {
  ALL_TEMPLATES,
  CONDITIONAL_TEMPLATE,
} from "../../../nodeKit/__tests__/fixtures";

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg-color" data-src={src} />,
}));

vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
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

describe("CustomTreeNode icon", () => {
  it("shows the served template's icon for a template step", () => {
    useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
    renderRow({ id: "c", type: CONDITIONAL_TEMPLATE.name, name: "Route" });
    expect(screen.getAllByTestId("iconify")[0]).toHaveAttribute(
      "data-icon",
      "solar:routing-2-linear",
    );
  });
});
