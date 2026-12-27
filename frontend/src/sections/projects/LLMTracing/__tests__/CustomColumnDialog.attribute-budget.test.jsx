import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CustomColumnDialog from "../CustomColumnDialog";

describe("CustomColumnDialog attributeKeyBudget", () => {
  it("refuses toggling past maxKeys and allows unchecking", () => {
    const onAddColumns = vi.fn();
    render(
      <CustomColumnDialog
        open
        onClose={vi.fn()}
        attributes={["attr.a", "attr.b", "attr.c"]}
        existingColumns={[]}
        onAddColumns={onAddColumns}
        onRemoveColumns={vi.fn()}
        attributeKeyBudget={{
          maxKeys: 2,
          maxKeyChars: 64,
          totalMaxUtf8Bytes: 256,
        }}
      />,
    );

    const a = screen.getByRole("checkbox", { name: "attr.a" });
    const b = screen.getByRole("checkbox", { name: "attr.b" });
    const c = screen.getByRole("checkbox", { name: "attr.c" });

    fireEvent.click(a);
    fireEvent.click(b);
    fireEvent.click(c);

    expect(a).toBeChecked();
    expect(b).toBeChecked();
    expect(c).not.toBeChecked();
    expect(screen.getByRole("alert")).toHaveTextContent(/at most 2/i);

    fireEvent.click(b);
    expect(b).not.toBeChecked();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("enforces totalMaxUtf8Bytes and ignores hidden and skill columns", () => {
    render(
      <CustomColumnDialog
        open
        onClose={vi.fn()}
        attributes={["long_attribute_key_1", "long_attribute_key_2"]}
        existingColumns={[
          {
            id: "hidden.attr",
            name: "hidden.attr",
            isVisible: false,
            groupBy: "Custom Columns",
          },
          {
            id: "skills",
            name: "Skills",
            isVisible: true,
            groupBy: "Custom Columns",
          },
        ]}
        onAddColumns={vi.fn()}
        onRemoveColumns={vi.fn()}
        attributeKeyBudget={{
          maxKeys: 10,
          maxKeyChars: 64,
          totalMaxUtf8Bytes: 25,
        }}
      />,
    );

    const first = screen.getByRole("checkbox", {
      name: "long_attribute_key_1",
    });
    const second = screen.getByRole("checkbox", {
      name: "long_attribute_key_2",
    });

    fireEvent.click(first);
    expect(first).toBeChecked();
    fireEvent.click(second);
    expect(second).not.toBeChecked();
    expect(screen.getByRole("alert")).toHaveTextContent(/25 bytes/i);
  });

  it("disables Apply when restored selection is already over budget until unchecked", () => {
    render(
      <CustomColumnDialog
        open
        onClose={vi.fn()}
        attributes={["attr.a", "attr.b"]}
        existingColumns={[
          {
            id: "attr.a",
            name: "attr.a",
            isVisible: true,
            groupBy: "Custom Columns",
          },
          {
            id: "attr.b",
            name: "attr.b",
            isVisible: true,
            groupBy: "Custom Columns",
          },
        ]}
        onAddColumns={vi.fn()}
        onRemoveColumns={vi.fn()}
        attributeKeyBudget={{
          maxKeys: 1,
          maxKeyChars: 64,
          totalMaxUtf8Bytes: 256,
        }}
      />,
    );

    const applyBtn = screen.getByRole("button", { name: "Apply" });
    expect(screen.getByRole("alert")).toHaveTextContent(/at most 1/i);
    expect(applyBtn).toBeDisabled();

    fireEvent.click(screen.getByRole("checkbox", { name: "attr.b" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(applyBtn).not.toBeDisabled();
  });

  it("keeps unrestricted behavior when no attributeKeyBudget prop is passed", () => {
    render(
      <CustomColumnDialog
        open
        onClose={vi.fn()}
        attributes={["attr.a", "attr.b", "attr.c"]}
        existingColumns={[]}
        onAddColumns={vi.fn()}
        onRemoveColumns={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("checkbox", { name: "attr.a" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "attr.b" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "attr.c" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply" })).not.toBeDisabled();
  });
});
