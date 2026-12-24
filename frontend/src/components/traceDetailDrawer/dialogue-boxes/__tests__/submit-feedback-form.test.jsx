import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import FeedbackSubmissionModal from "../submit-feedback-form";

const enqueueSnackbarMock = vi.fn();

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: enqueueSnackbarMock }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
    },
  };
});

describe("FeedbackSubmissionModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("invalidates span and trace eval queries after applying feedback", async () => {
    axios.post.mockResolvedValueOnce({ data: { result: { message: "ok" } } });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const onClose = vi.fn();

    render(
      <QueryClientProvider client={queryClient}>
        <FeedbackSubmissionModal
          open
          onClose={onClose}
          observeId="span-123"
          customEvalConfigId="cfg-456"
          feedbackId="fb-789"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /apply/i }));

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["observationSpan"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["observationSpan-loading"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["trace-detail"],
    });
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      "Your feedback has been applied",
      { variant: "success" },
    );
  });

  it("does not invalidate eval queries when applying feedback fails", async () => {
    axios.post.mockRejectedValueOnce(new Error("network error"));
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const onClose = vi.fn();

    render(
      <QueryClientProvider client={queryClient}>
        <FeedbackSubmissionModal
          open
          onClose={onClose}
          observeId="span-123"
          customEvalConfigId="cfg-456"
          feedbackId="fb-789"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /apply/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        "Failed to apply feedback. Please try again.",
        { variant: "error" },
      );
    });

    expect(onClose).not.toHaveBeenCalled();
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("shows server refusal message when recalculation fails with a 400 reason", async () => {
    const refusalMessage =
      "This result was never finished because its evaluation task stopped. Resume or rerun the task, then recalculate.";
    axios.post.mockRejectedValueOnce({
      statusCode: 400,
      result: refusalMessage,
    });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const onClose = vi.fn();

    render(
      <QueryClientProvider client={queryClient}>
        <FeedbackSubmissionModal
          open
          onClose={onClose}
          observeId="span-123"
          customEvalConfigId="cfg-456"
          feedbackId="fb-789"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /apply/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(refusalMessage, {
        variant: "error",
      });
    });

    expect(onClose).not.toHaveBeenCalled();
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("shows server refusal message when a recalculation is already running", async () => {
    const runningMessage = "A recalculation is already running for this result.";
    axios.post.mockRejectedValueOnce({
      statusCode: 400,
      result: runningMessage,
    });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <FeedbackSubmissionModal
          open
          onClose={vi.fn()}
          observeId="span-123"
          customEvalConfigId="cfg-456"
          feedbackId="fb-789"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /apply/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(runningMessage, {
        variant: "error",
      });
    });
  });

  it("falls back to generic error when 400 result contains internal detail", async () => {
    axios.post.mockRejectedValueOnce({
      statusCode: 400,
      result: "DB::Exception: Code: 241 Memory limit exceeded",
    });
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <FeedbackSubmissionModal
          open
          onClose={vi.fn()}
          observeId="span-123"
          customEvalConfigId="cfg-456"
          feedbackId="fb-789"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /apply/i }));

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        "Failed to apply feedback. Please try again.",
        { variant: "error" },
      );
    });
  });
});
