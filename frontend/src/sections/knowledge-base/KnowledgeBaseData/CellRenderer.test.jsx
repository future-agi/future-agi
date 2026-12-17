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
    render(<ProcessingStatusCell value="Failed" data={row} onRetry={onRetry} />);

    const retryBtn = screen.getByRole("button", { name: "Retry indexing" });
    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalledWith(row);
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
