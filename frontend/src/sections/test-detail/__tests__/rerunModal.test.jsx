import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  response: {
    data: {
      message:
        "Bulk call execution rerun prepared and initiated successfully (eval_only)",
      dispatch_error: null,
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/api/tests/testDetails", () => ({
  useRerunTest: (_executionId, options) => ({
    mutate: () => options?.onSuccess?.(mocks.response),
    isPending: false,
  }),
}));

import RerunModal from "../RerunModal";

const renderModal = (onClose = vi.fn()) =>
  render(
    <RerunModal
      open
      onClose={onClose}
      selectedNodes={["call-1"]}
      selectAll={false}
      selectedCount={1}
      executionId="exec-1"
      agentType="chat"
    />,
  );

describe("RerunModal", () => {
  beforeEach(() => {
    mocks.enqueueSnackbar.mockReset();
  });

  it("shows an error toast when dispatch_error is returned", () => {
    mocks.response = {
      data: {
        message:
          "Bulk call execution rerun prepared; async dispatch failed and can be retried (eval_only)",
        dispatch_error: "superseded before dispatch was recorded",
      },
    };
    const onClose = vi.fn();
    renderModal(onClose);

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Bulk call execution rerun prepared; async dispatch failed and can be retried (eval_only)",
      { variant: "error" },
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("falls back to dispatch_error when message is missing", () => {
    mocks.response = {
      data: {
        dispatch_error: "temporal dispatch timed out",
      },
    };
    const onClose = vi.fn();
    renderModal(onClose);

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "temporal dispatch timed out",
      { variant: "error" },
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("does not show an error toast when dispatch succeeds", () => {
    mocks.response = {
      data: {
        message:
          "Bulk call execution rerun prepared and initiated successfully (eval_only)",
        dispatch_error: null,
      },
    };
    const onClose = vi.fn();
    renderModal(onClose);

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
