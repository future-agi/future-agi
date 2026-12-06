import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GatewaySettingsSection from "./GatewaySettingsSection";
import {
  BATCH_DISCARD_HINT,
  BATCH_DISCARD_LABEL,
  BATCH_OUTCOME_UNKNOWN_MESSAGE,
} from "./hooks/batchSubmitOutcome";

const { mockSubmitMutate, mockResetKey, mockSubmitState } = vi.hoisted(() => ({
  mockSubmitMutate: vi.fn(),
  mockResetKey: vi.fn(),
  // What the hook reports: a submission in flight, and whether an attempt of
  // the current submission had an unknown outcome.
  mockSubmitState: { isPending: false, hasUnknownOutcome: false },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => ({ tab: "batch-jobs" }),
  };
});

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("../hooks/useGatewayHealthCheck", () => ({
  useGatewayHealthCheck: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: {}, isLoading: false }),
  useReloadConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gateway-1",
    isLoading: false,
    gateway: { id: "gateway-1", name: "Gateway One" },
  }),
}));

vi.mock("./OrgConfigSection", () => ({ default: () => null }));
vi.mock("./EmailAlertsCard", () => ({ default: () => null }));

// The organization and signed-in user the Batch Jobs tab is keyed by.
vi.mock("./hooks/useBatchSubmissionOwner", () => ({
  useBatchSubmissionOwner: () => ({ organizationId: "org-1", userId: "user-1" }),
}));

vi.mock("./hooks/useBatchJobs", () => ({
  useSubmitBatch: () => ({
    mutate: mockSubmitMutate,
    isPending: mockSubmitState.isPending,
    resetIdempotencyKey: mockResetKey,
    hasUnknownOutcome: () => mockSubmitState.hasUnknownOutcome,
  }),
  useBatchStatus: () => ({ data: undefined, isLoading: false }),
  useCancelBatch: () => ({ mutate: vi.fn(), isPending: false }),
}));

const EDITED_REQUESTS = [
  { model: "m-edited", messages: [{ role: "user", content: "hi" }] },
];
const EDITED = JSON.stringify(EDITED_REQUESTS);

// The submission's outcome: the result handed to onSuccess, or the error
// handed to onError.
const answerWith = (outcome) =>
  mockSubmitMutate.mockImplementationOnce((_, callbacks) => {
    if (outcome.error) callbacks.onError(outcome.error);
    else callbacks.onSuccess(outcome.result);
  });

// The form the dialog starts from (SAMPLE_REQUEST in the section).
const SAMPLE = JSON.stringify(
  [
    {
      model: "gpt-4o-mini",
      messages: [{ role: "user", content: "Say hello in one sentence." }],
    },
  ],
  null,
  2,
);

const openSubmitDialog = (user) =>
  user.click(screen.getAllByRole("button", { name: /submit batch job/i })[0]);

const discardButton = () =>
  screen.getByRole("button", { name: BATCH_DISCARD_LABEL });

async function openDialogAndEdit(user) {
  render(<GatewaySettingsSection />);
  await user.click(
    screen.getAllByRole("button", { name: /submit batch job/i })[0],
  );
  fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockSubmitState.isPending = false;
  mockSubmitState.hasUnknownOutcome = false;
});

describe("Batch submit dialog", () => {
  it("keeps the dialog and the form open after an outcome_unknown and tracks the batch", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    answerWith({
      result: {
        status: "outcome_unknown",
        idempotency_key: "key-1",
        batch_id: "batch-unknown-1",
      },
    });

    await user.click(screen.getByRole("button", { name: "Submit" }));
    // As the hook reports after that answer.
    mockSubmitState.hasUnknownOutcome = true;

    expect(mockSubmitMutate).toHaveBeenCalledWith(
      { gatewayId: "gateway-1", requests: EDITED_REQUESTS, maxConcurrency: 5 },
      expect.any(Object),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    expect(screen.getByText("batch-unknow...")).toBeInTheDocument();
    expect(mockResetKey).not.toHaveBeenCalled();

    answerWith({
      result: { batch_id: "batch-unknown-1", status: "processing" },
    });
    await user.click(screen.getByRole("button", { name: "Retry" }));

    expect(mockSubmitMutate).toHaveBeenCalledTimes(2);
    expect(mockSubmitMutate.mock.calls[1][0]).toEqual(
      mockSubmitMutate.mock.calls[0][0],
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getAllByText("batch-unknow...")).toHaveLength(1);
  });

  it("keeps the form after a submission that got no answer", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    answerWith({ error: { transportCode: "ECONNABORTED" } });

    await user.click(screen.getByRole("button", { name: "Submit" }));

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(mockResetKey).not.toHaveBeenCalled();
  });

  it("drops the key when the dialog is closed after a definite answer", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    answerWith({ error: { statusCode: 400, result: "Gateway error" } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(mockResetKey).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await openSubmitDialog(user);
    expect(screen.getByRole("button", { name: "Submit" })).toBeInTheDocument();
  });

  it("cannot be closed while a submission is in flight", async () => {
    mockSubmitState.isPending = true;
    const user = userEvent.setup();
    await openDialogAndEdit(user);

    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    expect(mockResetKey).not.toHaveBeenCalled();
  });

  it("keeps the key and the form when closed after an unknown outcome", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    answerWith({ error: { statusCode: 504, result: "Gateway timeout" } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    mockSubmitState.hasUnknownOutcome = true;

    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(mockResetKey).not.toHaveBeenCalled();

    await openSubmitDialog(user);
    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("keeps the Retry state after a definite error that follows an unknown outcome", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    answerWith({ error: { transportCode: "ECONNABORTED" } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    // As the hook reports after that answer.
    mockSubmitState.hasUnknownOutcome = true;
    answerWith({ error: { statusCode: 422, result: "Key used" } });

    await user.click(screen.getByRole("button", { name: "Retry" }));

    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(discardButton()).toBeInTheDocument();
    expect(mockResetKey).not.toHaveBeenCalled();
  });

  it("makes the requests and concurrency read-only after an unknown outcome, until Discard", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
    expect(screen.getByRole("slider")).toBeEnabled();
    answerWith({ error: { statusCode: 504, result: "Gateway timeout" } });

    await user.click(screen.getByRole("button", { name: "Submit" }));
    mockSubmitState.hasUnknownOutcome = true;

    expect(screen.getByRole("textbox")).toHaveAttribute("readonly");
    expect(screen.getByRole("slider")).toBeDisabled();
    // Discard says, on the button itself and in the note, that the earlier
    // attempt may have run.
    expect(discardButton()).toHaveTextContent(/earlier attempt may have run/);
    expect(screen.getByText(BATCH_DISCARD_HINT)).toHaveTextContent(
      /earlier attempt may have run/,
    );

    await user.click(discardButton());
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await openSubmitDialog(user);
    expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
    expect(screen.getByRole("slider")).toBeEnabled();
  });

  it("starts a new submission from a fresh form after Discard", async () => {
    const user = userEvent.setup();
    await openDialogAndEdit(user);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "20" } });
    expect(screen.getByText("Max Concurrency: 20")).toBeInTheDocument();
    answerWith({ result: { status: "outcome_unknown", idempotency_key: "k" } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(mockSubmitMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gateway-1",
      requests: EDITED_REQUESTS,
      maxConcurrency: 20,
    });
    mockSubmitState.hasUnknownOutcome = true;

    await user.click(discardButton());

    expect(mockResetKey).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await openSubmitDialog(user);
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(SAMPLE);
    expect(screen.getByText("Max Concurrency: 5")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Submit" }));
    expect(mockSubmitMutate).toHaveBeenCalledTimes(2);
    expect(mockSubmitMutate.mock.calls[1][0]).toEqual({
      gatewayId: "gateway-1",
      requests: JSON.parse(SAMPLE),
      maxConcurrency: 5,
    });
  });
});
