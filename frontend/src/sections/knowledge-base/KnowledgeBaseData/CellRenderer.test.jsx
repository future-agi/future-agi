import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({
  default: React.forwardRef(function Iconify(props, ref) {
    return <span ref={ref} data-testid="kb-file-error-icon" {...props} />;
  }),
}));

import { ProcessingStatusCell } from "./CellRenderer";

// Both the knowledge base list and the files table inside one render this.
describe("knowledge base ProcessingStatusCell", () => {
  it("shows why a failed file failed", async () => {
    const error =
      "Knowledge bases need the model serving service to embed documents";
    render(<ProcessingStatusCell value="Failed" data={{ error }} />);

    expect(screen.getByText("Failed")).toBeInTheDocument();
    fireEvent.mouseOver(screen.getByTestId("kb-file-error-icon"));
    expect(await screen.findByText(error)).toBeInTheDocument();
  });

  it("shows no empty tooltip when a failure has no reason", () => {
    render(<ProcessingStatusCell value="Failed" data={{}} />);

    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.queryByTestId("kb-file-error-icon")).not.toBeInTheDocument();
  });

  it("shows no error affordance for completed files", () => {
    render(
      <ProcessingStatusCell
        value="Completed"
        data={{ error: "stale error" }}
      />,
    );

    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.queryByTestId("kb-file-error-icon")).not.toBeInTheDocument();
  });

  it("offers to read a finished file again when it says why", () => {
    const onRetry = vi.fn();
    const row = { id: "file-1", read_again: "Signs such as < are missing." };
    render(
      <ProcessingStatusCell value="Completed" data={row} onRetry={onRetry} />,
    );

    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: `Read again: ${row.read_again}` }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Read again" }));
    expect(onRetry).toHaveBeenCalledWith(row);
  });

  it("offers nothing for a finished file without a note", () => {
    render(
      <ProcessingStatusCell
        value="Completed"
        data={{ id: "file-1" }}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("exposes the failed-file error affordance as a keyboard-focusable button with aria-label", () => {
    const error = "Embedding service unavailable";
    render(<ProcessingStatusCell value="Failed" data={{ error }} />);

    const btn = screen.getByRole("button", {
      name: `Indexing error: ${error}`,
    });
    btn.focus();
    expect(btn).toHaveFocus();
  });

  it("renders a Retry indexing button for failed rows when onRetry is supplied", () => {
    const onRetry = vi.fn();
    const row = { id: "file-1", error: "Embedding service unavailable" };
    render(
      <ProcessingStatusCell value="Failed" data={row} onRetry={onRetry} />,
    );

    const retryBtn = screen.getByRole("button", { name: "Retry indexing" });
    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalledWith(row);
  });

  // A row of the list as develop_dataset.py sends it. One made from a dataset
  // has no files, and the retry reads failed files only (400 otherwise).
  const listRow = (over) => ({
    id: "kb-1",
    name: "Refund answers",
    files_uploaded: 0,
    status: "Failed",
    error: "2 row(s) failed to index. Timeout",
    updated_at: "2026-12-20T10:00:00Z",
    created_by: "Ana",
    ...over,
  });

  it("offers no retry for a knowledge base without files, and keeps the reason", () => {
    const row = listRow();
    render(
      <ProcessingStatusCell value="Failed" data={row} onRetry={vi.fn()} />,
    );

    expect(screen.queryByRole("button", { name: "Retry indexing" })).toBeNull();
    expect(
      screen.getByRole("button", { name: `Indexing error: ${row.error}` }),
    ).toBeInTheDocument();
  });

  it("says rows, not files, when some rows of a dataset failed", () => {
    const row = listRow({ status: "PartialCompleted" });
    render(
      <ProcessingStatusCell
        value="PartialCompleted"
        data={row}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getByText("Some rows failed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry indexing" })).toBeNull();
  });

  it("says that a knowledge base created without files has none yet", () => {
    const row = listRow({ status: "NotStarted", error: null });
    render(
      <ProcessingStatusCell value="NotStarted" data={row} onRetry={vi.fn()} />,
    );

    expect(screen.getByText("No files yet")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("keeps the retry for a knowledge base with failed files", () => {
    const row = listRow({ status: "PartialCompleted", files_uploaded: 3 });
    render(
      <ProcessingStatusCell
        value="PartialCompleted"
        data={row}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getByText("Some files failed")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry indexing" }),
    ).toBeInTheDocument();
  });
});

// v2.1 g8 (kb:page): a knowledge base with a failed file is not shown as
// processing.
describe("kbStatusLabel (g8)", () => {
  it("PartialCompleted reads 'Some files failed'", async () => {
    const { kbStatusLabel } = await import("./CellRenderer");
    expect(kbStatusLabel("PartialCompleted")).toBe("Some files failed");
    expect(kbStatusLabel("Failed")).toBe("Failed");
  });
});
