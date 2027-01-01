import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import EmailAlertDialog from "./EmailAlertDialog";
import { GatewayContext } from "../context/GatewayContext";
import EmailAlertsCard from "./EmailAlertsCard";

// The alerts are listed on the gateway grid; its stand-in draws each alert
// as a row, as the real grid does in a browser.
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("./testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});

// R7-ALERTS NG-18: every event the dialog offers is produced by the backend
// (request events at ingestion, threshold events by the every-minute
// evaluator), the threshold events have the thresholds they are evaluated
// against, and the dialog says what the cooldown does.

const mockCreateMutate = vi.fn();
const mockUpdateMutate = vi.fn();
const mockAlerts = vi.hoisted(() => ({ data: [] }));

vi.mock("./hooks/useEmailAlerts", () => ({
  useEmailAlerts: () => ({ data: mockAlerts.data, isLoading: false }),
  useCreateEmailAlert: () => ({ mutate: mockCreateMutate, isPending: false }),
  useUpdateEmailAlert: () => ({ mutate: mockUpdateMutate, isPending: false }),
  useDeleteEmailAlert: () => ({ mutate: vi.fn(), isPending: false }),
  useTestEmailAlert: () => ({ mutate: vi.fn(), isPending: false }),
}));

const EVENT_LABELS = [
  "Budget exceeded",
  "Error occurred",
  "Error rate spike",
  "Guardrail triggered",
  "Latency spike",
  "Cost threshold",
];

async function fillRequired(user) {
  await user.type(screen.getByLabelText(/Alert name/), "R7 alert");
  const recipients = screen.getByLabelText(/Recipients/);
  await user.type(recipients, "ops@example.com{Enter}");
  await user.type(screen.getByLabelText(/API key/i), "sg.test");
  await user.type(screen.getByLabelText(/From email/), "alerts@example.com");
}

const mockOrganization = vi.hoisted(() => ({ orgLevel: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mockOrganization,
}));
const mockGateway = vi.hoisted(() => ({ config: undefined }));
vi.mock("../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayConfig: () => ({ data: mockGateway.config }),
}));

describe("EmailAlertDialog (R7 alerts)", () => {
  beforeEach(() => {
    mockCreateMutate.mockReset();
    mockUpdateMutate.mockReset();
    mockAlerts.data = [];
  });

  it("offers the six produced events and states when each is sent", async () => {
    render(<EmailAlertDialog open onClose={vi.fn()} />);

    for (const label of EVENT_LABELS) {
      expect(screen.getByRole("checkbox", { name: label })).toBeInTheDocument();
    }
    // Both halves of the dedupe (contract K1): a refusal that names its budget
    // level is sent once per level and period, one that does not (the gateway
    // before R7-BUDGET) once per error code per UTC day.
    // The full timing sits in the info tip.
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "When alert events send" }),
    );
    expect(
      await screen.findByText(
        /once per budget level per budget period, or, when the gateway does not name the level, once per error code per UTC day\./i,
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByText(/checked every minute/i).length).toBeGreaterThan(
      0,
    );
  });

  it("states the cooldown: one email per window, later events in the next email", () => {
    render(<EmailAlertDialog open onClose={vi.fn()} />);

    expect(
      screen.getByText(
        /at most one email per alert every cooldown period.*events in between are sent together in the next email/i,
      ),
    ).toBeInTheDocument();
  });

  it("shows threshold fields only for the threshold events and sends them", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} />);

    expect(screen.queryByLabelText(/Error rate \(%\)/)).not.toBeInTheDocument();
    expect(
      screen.queryByLabelText(/p95 latency \(ms\)/),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Spend \(USD\)/)).not.toBeInTheDocument();

    await fillRequired(user);
    await user.click(
      screen.getByRole("checkbox", { name: "Error rate spike" }),
    );
    await user.click(screen.getByRole("checkbox", { name: "Latency spike" }));
    await user.click(screen.getByRole("checkbox", { name: "Cost threshold" }));

    const rate = screen.getByLabelText(/Error rate \(%\)/);
    expect(rate).toHaveValue(5);
    expect(screen.getByLabelText(/p95 latency \(ms\)/)).toHaveValue(5000);
    expect(screen.getByLabelText(/Spend \(USD\)/)).toHaveValue(10);
    expect(screen.getByLabelText(/Window \(minutes\)/)).toHaveValue(5);
    expect(screen.getByLabelText(/Minimum requests/)).toHaveValue(5);

    await user.clear(rate);
    await user.type(rate, "12.5");
    const spend = screen.getByLabelText(/Spend \(USD\)/);
    await user.clear(spend);
    await user.type(spend, "250");

    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(mockCreateMutate).toHaveBeenCalledTimes(1);
    const payload = mockCreateMutate.mock.calls[0][0];
    expect(payload.events).toEqual([
      "error.rate_spike",
      "latency.spike",
      "cost.threshold",
    ]);
    expect(payload.thresholds).toEqual({
      error_rate_percent: 12.5,
      latency_ms: 5000,
      cost_usd: 250,
      window_minutes: 5,
      min_requests: 5,
    });
  });

  it("keeps stored thresholds when editing", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-r7",
          name: "Latency",
          recipients: ["ops@example.com"],
          events: ["latency.spike"],
          thresholds: { latency_ms: 2500, window_minutes: 10, legacy_key: 1 },
          provider: "smtp",
          provider_config: {
            host: "smtp.example.com",
            port: 587,
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 15,
          is_active: true,
        }}
      />,
    );

    expect(screen.getByLabelText(/p95 latency \(ms\)/)).toHaveValue(2500);
    expect(screen.getByLabelText(/Window \(minutes\)/)).toHaveValue(10);

    await user.click(screen.getByRole("button", { name: "Update" }));

    const payload = mockUpdateMutate.mock.calls[0][0];
    expect(payload.thresholds).toEqual({
      legacy_key: 1,
      latency_ms: 2500,
      window_minutes: 10,
      min_requests: 5,
    });
  });

  it("drops a hidden stored threshold the backend would refuse", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-r7-hidden",
          name: "Errors",
          recipients: ["ops@example.com"],
          events: ["error.occurred"],
          thresholds: { error_rate_percent: 0, cost_usd: 3, legacy_key: 2 },
          provider: "smtp",
          provider_config: {
            host: "smtp.example.com",
            port: 587,
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 5,
          is_active: true,
        }}
      />,
    );

    expect(screen.queryByLabelText(/Error rate \(%\)/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Update" }));

    expect(mockUpdateMutate).toHaveBeenCalledTimes(1);
    expect(mockUpdateMutate.mock.calls[0][0].thresholds).toEqual({
      cost_usd: 3,
      legacy_key: 2,
    });
  });

  it("refuses a threshold outside its range before saving", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} />);
    await fillRequired(user);
    await user.click(
      screen.getByRole("checkbox", { name: "Error rate spike" }),
    );
    const rate = screen.getByLabelText(/Error rate \(%\)/);
    await user.clear(rate);
    await user.type(rate, "150");
    await user.tab();

    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(
      screen.getByText(/error rate must be above 0 and at most 100/i),
    ).toBeInTheDocument();
  });
});

describe("EmailAlertsCard (R7 alerts)", () => {
  it("shows when each alert last sent and its last delivery failure", () => {
    mockAlerts.data = [
      {
        id: "a1",
        name: "Errors",
        recipients: ["ops@example.com"],
        events: ["error.occurred"],
        provider: "smtp",
        is_active: true,
        cooldown_minutes: 5,
        last_triggered_at: "2026-10-21T09:00:00Z",
        last_error: "",
        last_error_at: null,
      },
      {
        id: "a2",
        name: "Budget",
        recipients: ["ops@example.com"],
        events: ["budget.exceeded"],
        provider: "sendgrid",
        is_active: true,
        cooldown_minutes: 5,
        last_triggered_at: null,
        last_error: "SendGrid error (HTTP 401): bad key",
        last_error_at: "2026-10-21T09:05:00Z",
      },
    ];

    render(<EmailAlertsCard />);

    const rows = screen.getAllByRole("row");
    const errors = within(rows.find((r) => r.textContent.includes("Errors")));
    expect(errors.getByText(/^Last sent/)).toBeInTheDocument();
    const budget = within(rows.find((r) => r.textContent.includes("Budget")));
    expect(budget.getByText(/Never sent/)).toBeInTheDocument();
    expect(budget.getByText(/Last delivery failed/)).toBeInTheDocument();
    expect(budget.getByText(/HTTP 401/)).toBeInTheDocument();
  });

  const alert = {
    id: "a1",
    name: "Errors",
    recipients: ["ops@example.com"],
    events: ["error.occurred"],
    provider: "smtp",
    is_active: true,
    cooldown_minutes: 5,
  };

  it("leaves a Viewer nothing to press, and says why", () => {
    mockAlerts.data = [alert];
    mockOrganization.orgLevel = 1;
    render(<EmailAlertsCard />);
    for (const name of [
      "Add alert",
      "Send a test email for Errors",
      "Edit Errors",
      "Delete Errors",
    ]) {
      expect(screen.getByRole("button", { name })).toBeDisabled();
    }
    expect(
      screen.getByRole("checkbox", { name: "Errors active" }),
    ).toBeDisabled();
    expect(
      screen.getAllByLabelText("Owner, Admin or Member only").length,
    ).toBeGreaterThan(0);
  });

  it("lets a Member change alerts, as the server does", () => {
    mockAlerts.data = [alert];
    mockOrganization.orgLevel = 3;
    render(<EmailAlertsCard />);
    expect(screen.getByRole("button", { name: "Add alert" })).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Send a test email for Errors" }),
    ).toBeEnabled();
  });

  it("says when a mail server's certificate could not be verified", () => {
    mockAlerts.data = [{ ...alert, certificate_unverified: true }];
    mockOrganization.orgLevel = 8;
    const { unmount } = render(<EmailAlertsCard />);
    expect(
      screen.getByText(/certificate could not be verified.*use Send test/),
    ).toBeInTheDocument();
    unmount();
    mockAlerts.data = [{ ...alert, certificate_unverified: false }];
    render(<EmailAlertsCard />);
    expect(screen.queryByText(/certificate/)).toBeNull();
  });

  it("says that no email comes while request logging is off", () => {
    mockAlerts.data = [alert];
    mockOrganization.orgLevel = 8;
    mockGateway.config = {
      gateway_log_storage_mode: "raw_050",
      logging: { request_logging: false },
    };
    const card = (
      <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
        <EmailAlertsCard />
      </GatewayContext.Provider>
    );
    const { unmount } = render(card);
    expect(
      screen.getByTestId("gateway-email-alerts-log-storage-off"),
    ).toHaveTextContent(
      "Request logging is off, so requests, errors, guardrails and budgets send no emails. Send test still works. Check Gateway settings.",
    );
    unmount();
    mockGateway.config = {
      gateway_log_storage_mode: "off",
      logging: { request_logging: false },
    };
    render(card);
    expect(
      screen.queryByTestId("gateway-email-alerts-log-storage-off"),
    ).toBeNull();
  });
});
