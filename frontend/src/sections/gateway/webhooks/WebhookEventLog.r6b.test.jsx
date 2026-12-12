import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { MockAgGrid } from "../settings/testing/agGridMock";
import WebhookEventLog from "./WebhookEventLog";
import {
  LIST_NOT_RETRIED_NOTE,
  NOT_RETRIED_NOTE,
  RETRY_NOTE,
  deliveryState,
} from "./webhookEvents";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

const hooks = vi.hoisted(() => ({
  events: vi.fn(),
  mutate: vi.fn(),
}));
vi.mock("./hooks/useWebhooks", () => ({
  useWebhookEvents: hooks.events,
  useRetryWebhookEvent: () => ({
    mutateAsync: (id) =>
      new Promise((onSuccess, onError) =>
        hooks.mutate(id, { onSuccess, onError }),
      ),
  }),
}));

// A2: "Try again", never Retry, in anything the user reads.
const RETRY_WORD = /\bretr(y|ying|ied|ies)\b/i;

const FAILED = {
  id: "event-1",
  webhook: "webhook-1",
  webhook_name: "Ops",
  event_type: "error.occurred",
  status: "failed",
  attempts: 2,
  last_response_code: 503,
  last_error: "temporary delivery failure",
};
const AWAITING = {
  id: "event-2",
  webhook: "webhook-1",
  webhook_name: "Ops",
  event_type: "budget.exceeded",
  status: "pending",
  attempts: 1,
  last_error: "Receiver unavailable",
};

const show = (rows = [FAILED, AWAITING]) => {
  hooks.events.mockReturnValue({ data: rows, isLoading: false });
  return render(
    <WebhookEventLog
      webhooks={[{ id: "webhook-1", name: "Ops" }]}
      onOpenEndpoints={vi.fn()}
    />,
  );
};

beforeEach(() => {
  hooks.events.mockReset();
  hooks.mutate.mockReset();
  enqueueSnackbar.mockReset();
});

describe("WebhookEventLog wording (r6b)", () => {
  it("names no Retry in the status labels or the notes", () => {
    expect(deliveryState(AWAITING).label).toBe("Failed, will try again");
    for (const text of [RETRY_NOTE, NOT_RETRIED_NOTE, LIST_NOT_RETRIED_NOTE]) {
      expect(text).not.toMatch(RETRY_WORD);
    }
  });

  it("shows the list, its notes and the status filter without Retry", async () => {
    show();
    expect(document.body.textContent).not.toMatch(RETRY_WORD);
    await userEvent.click(screen.getByLabelText("Status"));
    expect(
      screen.getByRole("option", { name: "Queued or failed, will try again" }),
    ).toBeInTheDocument();
    for (const option of screen.getAllByRole("option")) {
      expect(option.textContent).not.toMatch(RETRY_WORD);
    }
  });

  it("offers Try again in a failed delivery's drawer and says so in its toasts", async () => {
    show();
    fireEvent.click(screen.getAllByRole("row")[0]);
    const drawer = screen.getByRole("dialog");
    expect(drawer.textContent).not.toMatch(RETRY_WORD);
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Try again" }),
    );
    expect(hooks.mutate).toHaveBeenCalledWith("event-1", expect.any(Object));
    await act(async () =>
      hooks.mutate.mock.calls[0][1].onError(new Error("down")),
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Try again" }),
    );
    await act(async () => hooks.mutate.mock.calls[1][1].onSuccess({}));
    const toasts = enqueueSnackbar.mock.calls.map(([text]) => text);
    expect(toasts).toHaveLength(2);
    for (const text of toasts) expect(text).not.toMatch(RETRY_WORD);
  });

  it("reads Trying again while the delivery is being sent again", () => {
    show();
    fireEvent.click(screen.getAllByRole("row")[0]);
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Try again",
      }),
    );
    const button = within(screen.getByRole("dialog")).getByRole("button", {
      name: "Trying again…",
    });
    expect(button).toBeDisabled();
  });
});
