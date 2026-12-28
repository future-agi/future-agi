import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import ConfirmAnnotationDelete from "../ConfirmAnnotationDelete";

vi.mock("../../iconify", () => ({ default: () => null }));

describe("ConfirmAnnotationDelete", () => {
  it("explains that archiving keeps existing annotations and allows restore", () => {
    const onConfirm = vi.fn();
    render(
      <ConfirmAnnotationDelete
        open
        onClose={vi.fn()}
        onConfirm={onConfirm}
        loading={false}
      />,
    );

    expect(screen.getByText("Archive Label")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Archiving this label keeps its existing annotations.*Annotations > Labels > Archived/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/will also delete the annotations applied/i),
    ).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Confirm-delete-annotation" }),
    );
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});
