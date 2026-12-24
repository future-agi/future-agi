import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import "../extensions";
import { resolveWidget } from "../widgets";
import { VariableRefWidget, bareRef } from "../widgets/variableRef";

const mockVariables = vi.fn();
vi.mock("../../hooks/useConnectedNodeVariables", () => ({
  default: (nodeId) => mockVariables(nodeId),
}));

const renderRef = (props) => {
  const onChange = vi.fn();
  render(
    <VariableRefWidget
      onChange={onChange}
      nodeId="n1"
      label="Value"
      path="config.left"
      {...props}
    />,
  );
  return { onChange, box: screen.getByRole("combobox") };
};

describe("variable-ref widget", () => {
  beforeEach(() => {
    mockVariables.mockReturnValue({
      dropdownOptions: [
        { value: "Input.ticket", label: "Input.ticket" },
        { value: "Answer.my output", label: "Answer.my output" },
      ],
    });
  });

  it("is registered for templates through the extension point", () => {
    expect(resolveWidget("variable-ref", { type: "string" }).Component).toBe(
      VariableRefWidget,
    );
  });

  it("offers the node's connected outputs and stores a picked path", () => {
    const { onChange, box } = renderRef({ value: "" });
    expect(mockVariables).toHaveBeenCalledWith("n1");
    fireEvent.mouseDown(box);
    fireEvent.click(screen.getByRole("option", { name: "Input.ticket" }));
    expect(onChange).toHaveBeenLastCalledWith("Input.ticket");
  });

  it("keeps free typing, spaces included, in path format", () => {
    const { onChange, box } = renderRef({ value: "" });
    fireEvent.change(box, { target: { value: "Answer.my " } });
    expect(onChange).toHaveBeenLastCalledWith("Answer.my ");
  });

  it("stores {{ref}} in template format and shows the bare name", () => {
    const { onChange, box } = renderRef({
      value: "{{Input.ticket}}",
      options: { format: "template" },
    });
    expect(box).toHaveValue("Input.ticket");
    fireEvent.change(box, { target: { value: "Other.out" } });
    expect(onChange).toHaveBeenLastCalledWith("{{Other.out}}");
  });

  it("wraps a picked output in braces in template format", () => {
    const { onChange, box } = renderRef({
      value: "",
      options: { format: "template" },
    });
    fireEvent.mouseDown(box);
    fireEvent.click(screen.getByRole("option", { name: "Answer.my output" }));
    expect(onChange).toHaveBeenLastCalledWith("{{Answer.my output}}");
  });

  it("stores an empty value, not empty braces, when cleared", () => {
    const { onChange, box } = renderRef({
      value: "{{Input.ticket}}",
      options: { format: "template" },
    });
    fireEvent.change(box, { target: { value: "" } });
    expect(onChange).toHaveBeenLastCalledWith("");
  });

  it("reads the bare reference of stored values", () => {
    expect(bareRef("{{ Node.out }}")).toBe("Node.out");
    expect(bareRef("Node.out")).toBe("Node.out");
    expect(bareRef(undefined)).toBe("");
  });
});
