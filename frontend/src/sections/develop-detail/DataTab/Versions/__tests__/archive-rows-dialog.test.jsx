import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import ArchiveRowsDialog from "../ArchiveRowsDialog";

describe("Archive rows dialog", () => {
  it("says what archived rows leave, and that column runs still charge for them", () => {
    const onArchive = vi.fn();
    render(
      <ArchiveRowsDialog
        open
        count={3}
        onClose={() => {}}
        onArchive={onArchive}
      />,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Archived rows leave the grid and new experiments.",
    );
    expect(dialog).toHaveTextContent(
      "Running a whole prompt, evaluation or other generated column still includes them and their cost.",
    );
    expect(screen.getByTestId("archive-confirm")).toBeDisabled();
    fireEvent.change(screen.getByTestId("archive-reason"), {
      target: { value: " Duplicates " },
    });
    fireEvent.click(screen.getByTestId("archive-confirm"));
    expect(onArchive).toHaveBeenCalledExactlyOnceWith("Duplicates");
  });
});
