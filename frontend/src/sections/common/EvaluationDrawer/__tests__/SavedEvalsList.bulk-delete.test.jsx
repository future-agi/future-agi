import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import SavedEvalsList from "../SavedEvalsList";

const evalRow = (id, name) => ({
  id,
  name,
  eval_type: "llm",
  template_name: name,
  mapping: { output: "model_output" },
  eval_required_keys: ["output"],
});

const A = evalRow("e1", "toxicity");
const B = evalRow("e2", "groundedness");
const C = evalRow("e3", "relevance");

describe("SavedEvalsList — bulk delete", () => {
  it("calls onBulkDeleteEvalClick once with all selected evals instead of K single deletes", async () => {
    const user = userEvent.setup();
    const onDeleteEvalClick = vi.fn().mockResolvedValue(undefined);
    const onBulkDeleteEvalClick = vi
      .fn()
      .mockResolvedValue({ deletedIds: ["e1", "e2", "e3"], failed: [] });
    const onClose = vi.fn();

    render(
      <SavedEvalsList
        evals={[A, B, C]}
        allColumns={[]}
        onDeleteEvalClick={onDeleteEvalClick}
        onBulkDeleteEvalClick={onBulkDeleteEvalClick}
        onClose={onClose}
      />,
    );

    // Select all 3 evaluations via select-all checkbox
    const selectAll = screen.getAllByRole("checkbox")[0];
    await user.click(selectAll);

    // Open bulk-delete confirmation dialog
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));

    // Confirm deletion inside ConfirmDialog
    const deleteButtons = screen.getAllByRole("button", { name: /^Delete$/i });
    await user.click(deleteButtons[deleteButtons.length - 1]);

    await waitFor(() => {
      expect(onBulkDeleteEvalClick).toHaveBeenCalledTimes(1);
    });
    expect(onBulkDeleteEvalClick).toHaveBeenCalledWith([A, B, C]);
    expect(onDeleteEvalClick).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps failed evals selected and does not close drawer on partial failure", async () => {
    const user = userEvent.setup();
    const onBulkDeleteEvalClick = vi.fn().mockResolvedValue({
      deletedIds: ["e1"],
      failed: [{ id: "e2", error: "Eval not found" }],
    });
    const onClose = vi.fn();

    render(
      <SavedEvalsList
        evals={[A, B]}
        allColumns={[]}
        onBulkDeleteEvalClick={onBulkDeleteEvalClick}
        onClose={onClose}
      />,
    );

    const selectAll = screen.getAllByRole("checkbox")[0];
    await user.click(selectAll);
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    const deleteButtons = screen.getAllByRole("button", { name: /^Delete$/i });
    await user.click(deleteButtons[deleteButtons.length - 1]);

    await waitFor(() => {
      expect(onBulkDeleteEvalClick).toHaveBeenCalledTimes(1);
    });
    expect(onClose).not.toHaveBeenCalled();
    // Wait for ConfirmDialog to finish closing, then assert only failed item (e2) remains selected
    await waitFor(() => {
      const checkboxes = screen.getAllByRole("checkbox");
      expect(checkboxes[1]).not.toBeChecked();
      expect(checkboxes[2]).toBeChecked();
    });
  });

  it("preserves existing single-row delete behavior without calling bulk delete", async () => {
    const user = userEvent.setup();
    const onDeleteEvalClick = vi.fn().mockResolvedValue(undefined);
    const onBulkDeleteEvalClick = vi.fn();

    render(
      <SavedEvalsList
        evals={[A, B]}
        allColumns={[]}
        onDeleteEvalClick={onDeleteEvalClick}
        onBulkDeleteEvalClick={onBulkDeleteEvalClick}
      />,
    );

    // Click single-row delete icon button for first row
    await user.click(screen.getByRole("button", { name: "Delete toxicity" }));

    // Confirm single-row delete in dialog
    const confirmBtn = screen.getByRole("button", { name: /^Delete$/i });
    await user.click(confirmBtn);

    await waitFor(() => {
      expect(onDeleteEvalClick).toHaveBeenCalledTimes(1);
    });
    expect(onDeleteEvalClick).toHaveBeenCalledWith(A);
    expect(onBulkDeleteEvalClick).not.toHaveBeenCalled();
  });

  it("fallback without onBulkDeleteEvalClick settles all deletes and keeps rejected items selected", async () => {
    const user = userEvent.setup();
    const onDeleteEvalClick = vi
      .fn()
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce(undefined);
    const onClose = vi.fn();

    render(
      <SavedEvalsList
        evals={[A, B]}
        allColumns={[]}
        onDeleteEvalClick={onDeleteEvalClick}
        onClose={onClose}
      />,
    );

    const selectAll = screen.getAllByRole("checkbox")[0];
    await user.click(selectAll);
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    const deleteButtons = screen.getAllByRole("button", { name: /^Delete$/i });
    await user.click(deleteButtons[deleteButtons.length - 1]);

    await waitFor(() => {
      expect(onDeleteEvalClick).toHaveBeenCalledTimes(2);
    });
    expect(onClose).not.toHaveBeenCalled();
    await waitFor(() => {
      const checkboxes = screen.getAllByRole("checkbox");
      expect(checkboxes[1]).toBeChecked();
      expect(checkboxes[2]).not.toBeChecked();
    });
  });
});
