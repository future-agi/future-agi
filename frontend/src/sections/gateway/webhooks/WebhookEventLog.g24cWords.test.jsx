import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, within, fireEvent } from "src/utils/test-utils";
import { MockAgGrid } from "../settings/testing/agGridMock";
import WebhookEventLog from "./WebhookEventLog";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));
const mockUseWebhookEvents = vi.hoisted(() => vi.fn());
vi.mock("./hooks/useWebhooks", () => ({
  useWebhookEvents: mockUseWebhookEvents,
  useRetryWebhookEvent: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const writeText = vi.fn();
const EVENT = {
  id: "event-1",
  webhook_name: "Ops",
  event_type: "error.occurred",
  status: "failed",
  attempts: 1,
  max_attempts: 5,
  last_response_code: 500,
  payload: { request_id: "req_ev01", model: "gpt-4o" },
  created_at: "2026-11-20T10:00:00Z",
};

beforeEach(() => {
  writeText.mockReset();
  writeText.mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  mockUseWebhookEvents.mockReset();
  mockUseWebhookEvents.mockReturnValue({ data: [EVENT], isLoading: false });
});

function open() {
  render(<WebhookEventLog />);
  fireEvent.click(screen.getByRole("row"));
  return screen.getByRole("dialog");
}

describe("WebhookEventLog drawer g24c: raw ids are not content (A6)", () => {
  it("shows no request id, no raw event key and no raw JSON", () => {
    const dialog = open();
    expect(dialog.textContent).not.toContain("req_ev01");
    expect(dialog.textContent).not.toContain("error.occurred");
    expect(dialog.textContent).not.toContain("request_id");
    expect(within(dialog).getByText("Error occurred")).toBeVisible();
  });

  it("copies the request id with Copy reference", () => {
    const dialog = open();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Copy reference" }),
    );
    expect(writeText).toHaveBeenCalledWith("req_ev01");
  });

  it("omits the request ID from the preview without changing the copied payload", async () => {
    const dialog = open();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Show payload" }),
    );
    expect(dialog).toHaveTextContent("gpt-4o");
    expect(dialog).not.toHaveTextContent(EVENT.payload.request_id);

    await act(async () => {
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Copy payload" }),
      );
    });
    expect(writeText).toHaveBeenCalledWith(
      JSON.stringify(EVENT.payload, null, 2),
    );
  });

  it("keeps the payload behind a disclosure and still copies it", () => {
    const dialog = open();
    expect(
      within(dialog).getByRole("button", { name: "Copy payload" }),
    ).toBeVisible();
    const toggle = within(dialog).getByRole("button", { name: /Show payload/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(dialog.textContent).toContain("gpt-4o");
  });
});
