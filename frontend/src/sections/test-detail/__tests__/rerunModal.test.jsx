import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  enqueueSnackbar: vi.fn(),
  response: null,
}));

const CALL_ID = "7b0f3f0e-2f0b-4a53-9c1c-0a6f6f0d9a11";

// The body of a rerun-calls answer: one call, sent to be graded again.
const RERUN_BODY = {
  message:
    "Bulk call execution rerun prepared and initiated successfully (eval_only)",
  test_execution_id: "2d0c8a52-6a51-4b0e-8a0f-5b1f3f6f7c22",
  rerun_type: "eval_only",
  total_processed: 1,
  successful_reruns: [CALL_ID],
  failed_reruns: [],
  success_count: 1,
  failure_count: 0,
  dispatch_error: null,
};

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
        ...RERUN_BODY,
        message:
          "Bulk call execution rerun prepared; async dispatch failed and can be retried (eval_only)",
        successful_reruns: [],
        failed_reruns: [
          {
            call_execution_id: CALL_ID,
            error:
              "Async dispatch failed: superseded before dispatch was recorded",
          },
        ],
        success_count: 0,
        failure_count: 1,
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

  it("says why calls were not rerun", () => {
    mocks.response = {
      data: {
        ...RERUN_BODY,
        successful_reruns: [],
        failed_reruns: [
          {
            call_execution_id: CALL_ID,
            error: "The call result could not be verified.",
          },
        ],
        success_count: 0,
        failure_count: 1,
      },
    };
    const onClose = vi.fn();
    renderModal(onClose);

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "1 not rerun: The call result could not be verified.",
      { variant: "error" },
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("does not show an error toast when dispatch succeeds", () => {
    mocks.response = { data: RERUN_BODY };
    const onClose = vi.fn();
    renderModal(onClose);

    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
