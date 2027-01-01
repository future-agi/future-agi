import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import EmailAlertsCard from "../EmailAlertsCard";

const grid = vi.hoisted(() => ({ props: null }));
const dialog = vi.hoisted(() => ({ props: null }));
const state = vi.hoisted(() => ({
  alerts: [],
  isLoading: false,
  remove: vi.fn(),
  update: vi.fn(),
  test: vi.fn(),
  snackbars: [],
  level: 3,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));

vi.mock("../../components/frame", async () => {
  const actual = await vi.importActual("../../components/frame");
  return {
    ...actual,
    GatewayGrid: (props) => {
      grid.props = props;
      return <div data-testid="gateway-grid" />;
    },
  };
});
vi.mock("../EmailAlertDialog", () => ({
  default: (props) => {
    dialog.props = props;
    return props.open ? (
      <div>{props.alert ? `editing ${props.alert.name}` : "adding"}</div>
    ) : null;
  },
}));
vi.mock("../hooks/useEmailAlerts", () => ({
  useEmailAlerts: () => ({ data: state.alerts, isLoading: state.isLoading }),
  useUpdateEmailAlert: () => ({ mutate: state.update }),
  useDeleteEmailAlert: () => ({ mutate: state.remove }),
  useTestEmailAlert: () => ({ mutate: state.test, isPending: false }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) =>
    state.snackbars.push({ message, variant: options?.variant }),
}));

const ALERT = {
  id: "a1",
  name: "Errors to on-call",
  recipients: ["oncall@example.com", "lead@example.com", "cto@example.com"],
  events: ["error.occurred", "guardrail.triggered"],
  provider: "smtp",
  is_active: true,
  last_triggered_at: null,
  last_error: "SMTP 535 authentication failed",
  last_error_at: "2026-10-21T10:00:00Z",
};

const column = (name) =>
  grid.props.columnDefs.find((col) => col.headerName === name);

function renderActions(data = ALERT) {
  const Actions = column("").cellRenderer;
  render(<Actions data={data} context={grid.props.context} />);
}

// Email alerts on Gateway settings > General: the gateway sends an alert's
// events by email, so an alert can be added, switched on or off, edited,
// tested and deleted.
describe("Email alerts on General", () => {
  beforeEach(() => {
    state.alerts = [ALERT];
    state.isLoading = false;
    state.remove = vi.fn();
    state.update = vi.fn();
    state.test = vi.fn();
    state.snackbars = [];
    state.level = 3;
    grid.props = null;
    dialog.props = null;
  });

  it("is an FA settings panel in sentence case, not a legacy MUI card and table", () => {
    render(<EmailAlertsCard />);
    screen.getByRole("region", { name: "Email alerts" });
    expect(screen.queryByText("Email Alerts")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("adds an alert from the panel", async () => {
    const user = userEvent.setup();
    render(<EmailAlertsCard />);
    const panel = screen.getByRole("region", { name: "Email alerts" });
    await user.click(within(panel).getByRole("button", { name: "Add alert" }));
    expect(screen.getByText("adding")).toBeInTheDocument();
  });

  it("offers Add alert with no alert saved yet", () => {
    state.alerts = [];
    render(<EmailAlertsCard />);
    const panel = screen.getByRole("region", { name: "Email alerts" });
    expect(
      within(panel).getByRole("button", { name: "Add alert" }),
    ).toBeInTheDocument();
    expect(
      within(panel).getByText("No email alerts configured"),
    ).toBeInTheDocument();
  });

  it("edits a saved alert from its row", async () => {
    const user = userEvent.setup();
    render(<EmailAlertsCard />);
    renderActions();
    await user.click(
      screen.getByRole("button", { name: "Edit Errors to on-call" }),
    );
    expect(screen.getByText("editing Errors to on-call")).toBeInTheDocument();
  });

  it("switches an alert off from its row", async () => {
    const user = userEvent.setup();
    render(<EmailAlertsCard />);
    const Active = column("Active").cellRenderer;
    render(<Active data={ALERT} context={grid.props.context} />);
    const toggle = screen.getByRole("checkbox", {
      name: "Errors to on-call active",
    });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(state.update).toHaveBeenCalledWith(
      { id: "a1", is_active: false },
      expect.anything(),
    );
  });

  it("opens an alert to fill in when switching it on is refused", async () => {
    const user = userEvent.setup();
    state.update = vi.fn((_, { onError }) => onError({ statusCode: 400 }));
    render(<EmailAlertsCard />);
    const Active = column("Active").cellRenderer;
    render(
      <Active
        data={{ ...ALERT, is_active: false }}
        context={grid.props.context}
      />,
    );

    await user.click(
      screen.getByRole("checkbox", { name: "Errors to on-call active" }),
    );

    expect(screen.getByText("editing Errors to on-call")).toBeInTheDocument();
  });

  it("says when an alert was last sent and why its last delivery failed", () => {
    render(<EmailAlertsCard />);
    const Name = column("Name").cellRenderer;
    const { container } = render(<Name data={ALERT} />);
    expect(container).toHaveTextContent("Never sent");
    expect(container).toHaveTextContent(
      /Last delivery failed .*: SMTP 535 authentication failed/,
    );
  });

  it("says above the table, whole, which alerts use an unverified certificate", () => {
    state.alerts = [
      { ...ALERT, last_error: null, certificate_unverified: true },
      { ...ALERT, id: "a2", name: "Budgets", certificate_unverified: true },
      { ...ALERT, id: "a3", name: "Latency", certificate_unverified: false },
    ];
    render(<EmailAlertsCard />);
    expect(
      screen.getByTestId("gateway-email-alerts-certificate"),
    ).toHaveTextContent(
      /^Errors to on-call, Budgets: The mail server's certificate .* setting changes\.$/,
    );
    const Name = column("Name").cellRenderer;
    render(<Name data={state.alerts[0]} />);
    expect(screen.getByText("Certificate not verified")).toBeInTheDocument();
  });

  it("names the alerts whose last email the server did not confirm", () => {
    state.alerts = [
      { ...ALERT, last_error: null, delivery_unconfirmed: true },
      {
        ...ALERT,
        id: "a2",
        name: "Budgets",
        provider: "resend",
        certificate_unverified: true,
        delivery_unconfirmed: true,
      },
      { ...ALERT, id: "a3", name: "Latency", delivery_unconfirmed: false },
    ];
    render(<EmailAlertsCard />);
    const said = screen
      .getAllByText(/has not confirmed it yet\. Check the inbox\./)
      .map((alert) => alert.textContent);
    expect(said).toEqual([
      "Errors to on-call: The mail server took the last email and has not confirmed it yet. Check the inbox.",
      "Budgets: The email provider took the last email and has not confirmed it yet. Check the inbox.",
    ]);
    const Name = column("Name").cellRenderer;
    render(<Name data={state.alerts[1]} />);
    expect(
      screen.getByText("Certificate not verified. Last email not confirmed"),
    ).toBeInTheDocument();
  });

  it("says nothing of certificates when each one is verified", () => {
    render(<EmailAlertsCard />);
    expect(
      screen.queryByTestId("gateway-email-alerts-certificate"),
    ).not.toBeInTheDocument();
  });

  it("warns when no Temporal worker is there to send event emails", () => {
    state.alerts = [{ ...ALERT, delivery_worker_available: false }];
    render(<EmailAlertsCard />);
    const panel = screen.getByRole("region", { name: "Email alerts" });
    expect(within(panel).getByRole("alert")).toHaveTextContent(
      /No Temporal worker is sending alert emails/,
    );
  });

  it("shows no worker warning while a worker sends them", () => {
    state.alerts = [{ ...ALERT, delivery_worker_available: true }];
    render(<EmailAlertsCard />);
    expect(
      screen.queryByTestId("gateway-email-alerts-no-worker"),
    ).not.toBeInTheDocument();
  });

  it("sends a test email from the row and says how it went", async () => {
    const user = userEvent.setup();
    state.test = vi.fn((_vars, { onSuccess }) =>
      onSuccess({ status: true, result: { message: "Test email sent" } }),
    );
    render(<EmailAlertsCard />);
    renderActions();
    await user.click(
      screen.getByRole("button", {
        name: "Send a test email for Errors to on-call",
      }),
    );
    expect(state.test).toHaveBeenCalledWith({ id: "a1" }, expect.any(Object));
    expect(state.snackbars).toEqual([
      { message: "Test email sent", variant: "success" },
    ]);
  });

  it("does not call a test sent that the mail server did not confirm", async () => {
    const user = userEvent.setup();
    const message = "The mail server took the test email.";
    state.test = vi.fn((_vars, { onSuccess }) =>
      onSuccess({ status: true, result: { message, unconfirmed: true } }),
    );
    render(<EmailAlertsCard />);
    renderActions();
    await user.click(
      screen.getByRole("button", {
        name: "Send a test email for Errors to on-call",
      }),
    );
    expect(state.snackbars).toEqual([{ message, variant: "warning" }]);
  });

  async function askToDelete(user) {
    render(<EmailAlertsCard />);
    renderActions();
    await user.click(
      screen.getByRole("button", { name: "Delete Errors to on-call" }),
    );
    return screen.findByRole("dialog", { name: "Delete email alert?" });
  }

  it("asks before it deletes an alert, and says that it did", async () => {
    const user = userEvent.setup();
    state.remove = vi.fn((_id, { onSuccess }) => onSuccess());
    const ask = await askToDelete(user);
    expect(state.remove).not.toHaveBeenCalled();
    expect(ask).toHaveTextContent(
      "Errors to on-call stops sending emails, and this cannot be undone.",
    );
    await user.click(within(ask).getByRole("button", { name: "Delete alert" }));
    expect(state.remove).toHaveBeenCalledWith("a1", expect.any(Object));
    expect(state.snackbars).toEqual([
      { message: "Email alert deleted", variant: "success" },
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("keeps the alert when the question is cancelled", async () => {
    const user = userEvent.setup();
    const ask = await askToDelete(user);
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.remove).not.toHaveBeenCalled();
  });

  // Every control of the card and its row, by the server's rule
  // (agentcc/permissions.py IsOrganizationMemberOrAbove).
  function controls() {
    render(<EmailAlertsCard />);
    const add = screen.getByRole("button", { name: "Add alert" });
    renderActions();
    const Active = column("Active").cellRenderer;
    render(<Active data={ALERT} context={grid.props.context} />);
    return [
      add,
      ...[
        "Send a test email for Errors to on-call",
        "Edit Errors to on-call",
        "Delete Errors to on-call",
      ].map((name) => screen.getByRole("button", { name })),
      screen.getByRole("checkbox", { name: "Errors to on-call active" }),
    ];
  }

  it("is read-only for a Viewer, and says so", () => {
    state.level = 1;
    controls().forEach((control) => expect(control).toBeDisabled());
    expect(
      screen.getByText(/Viewers have read-only access .* email alerts/),
    ).toBeInTheDocument();
  });

  it("offers a Viewer no first alert", () => {
    state.level = 1;
    state.alerts = [];
    render(<EmailAlertsCard />);
    expect(screen.getByText("No email alerts configured")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add alert" })).toBeNull();
  });

  it.each([
    ["a Member", 3],
    ["an Admin", 8],
    ["an Owner", 15],
    ["a person whose role is not loaded", null],
  ])("keeps every control for %s", (_who, level) => {
    state.level = level;
    controls().forEach((control) => expect(control).toBeEnabled());
    expect(screen.queryByText(/read-only access|Owner or Admin/)).toBeNull();
    expect(screen.queryByLabelText(/Owner or Admin/)).toBeNull();
  });

  it("carries no not-enforced note: the gateway sends these emails", () => {
    render(<EmailAlertsCard />);
    const panel = screen.getByRole("region", { name: "Email alerts" });
    expect(
      within(panel).queryByText(/Not enforced on this gateway/),
    ).toBeNull();
  });

  it("lists the alerts on the gateway grid, remembered per person", () => {
    render(<EmailAlertsCard />);
    expect(grid.props.stateKey).toBe("gateway-email-alerts");
    expect(grid.props.rowData).toEqual([ALERT]);
    expect(grid.props.columnDefs.map((col) => col.headerName)).toEqual([
      "Name",
      "Recipients",
      "Events",
      "Provider",
      "Active",
      "",
    ]);
  });

  it("gives every header room to be read whole, with a sort arrow", () => {
    render(<EmailAlertsCard />);
    const min = (name) => column(name).minWidth;
    expect(min("Events")).toBeGreaterThanOrEqual(124);
    expect(min("Provider")).toBeGreaterThanOrEqual(134);
    expect(min("Active")).toBeGreaterThanOrEqual(110);
  });
});
