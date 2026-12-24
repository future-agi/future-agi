import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import ConfirmRunEvaluations from "../ConfirmRunEvaluations";

const renderDialog = (props = {}) => {
  const defaultProps = {
    open: true,
    onClose: vi.fn(),
    onConfirm: vi.fn(),
    selectedUserEvalList: [],
    loading: false,
    ...props,
  };

  const utils = render(<ConfirmRunEvaluations {...defaultProps} />);

  return { ...utils, ...defaultProps };
};

describe("ConfirmRunEvaluations", () => {
  it("asks before overwriting and says so", () => {
    renderDialog({ selectedUserEvalList: [{ id: "a", name: "A" }] });

    expect(
      screen.getByText(
        /Are you sure you want to run the following evaluation\?/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("This will overwrite previous evaluation results."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/harness/i)).toBeNull();
  });

  it("shows the note only while the eval it is about is still listed", async () => {
    const user = userEvent.setup();
    const getNote = (list) =>
      list.some((e) => e.harness)
        ? "Scores the harness gave will be replaced by the platform's."
        : null;

    renderDialog({
      selectedUserEvalList: [
        { id: "a", name: "A", harness: true },
        { id: "b", name: "B" },
      ],
      getNote,
    });

    expect(
      screen.getByText(
        "Scores the harness gave will be replaced by the platform's.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getAllByRole("button", { name: "remove-eval" })[0]);

    expect(
      screen.queryByText(
        "Scores the harness gave will be replaced by the platform's.",
      ),
    ).toBeNull();
    expect(screen.getByText("B")).toBeInTheDocument();
  });

  it("confirms with the evals still listed", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();

    renderDialog({
      selectedUserEvalList: [
        { id: "a", name: "A" },
        { id: "b", name: "B" },
      ],
      onConfirm,
    });

    await user.click(screen.getAllByRole("button", { name: "remove-eval" })[0]);
    await user.click(screen.getByText("Run Evaluations"));

    expect(onConfirm).toHaveBeenCalledWith([{ id: "b", name: "B" }]);
  });

  it("narrows to a single evaluation in one click with Only and updates note", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const getNote = (list) =>
      list.some((e) => e.harness)
        ? "Scores the harness gave will be replaced by the platform's."
        : null;

    renderDialog({
      selectedUserEvalList: [
        { id: "a", name: "A", harness: true },
        { id: "b", name: "B" },
        { id: "c", name: "C" },
      ],
      onConfirm,
      getNote,
    });

    await user.click(screen.getByRole("button", { name: "Run only B" }));

    expect(screen.queryByText("A")).toBeNull();
    expect(screen.queryByText("C")).toBeNull();
    expect(screen.getByText("B")).toBeInTheDocument();
    expect(screen.getByText("1 of 3 selected")).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Scores the harness gave will be replaced by the platform's.",
      ),
    ).toBeNull();

    await user.click(screen.getByText("Run Evaluations"));
    expect(onConfirm).toHaveBeenCalledWith([{ id: "b", name: "B" }]);
  });

  it("restores all evaluations with Select all after narrowing", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const list = [
      { id: "a", name: "A" },
      { id: "b", name: "B" },
      { id: "c", name: "C" },
    ];

    renderDialog({ selectedUserEvalList: list, onConfirm });

    await user.click(screen.getByRole("button", { name: "Run only B" }));
    expect(screen.queryByText("A")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Select all" }));
    expect(screen.getByText("A")).toBeInTheDocument();
    expect(screen.getByText("B")).toBeInTheDocument();
    expect(screen.getByText("C")).toBeInTheDocument();

    await user.click(screen.getByText("Run Evaluations"));
    expect(onConfirm).toHaveBeenCalledWith(list);
  });
});
