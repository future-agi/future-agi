import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ErrorFeedAlerts from "../ErrorFeedAlerts";

const { alerts } = vi.hoisted(() => ({ alerts: { rows: [], save: null } }));

vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () => ({
    data: alerts.rows,
    isLoading: false,
    isError: false,
  }),
  useErrorFeedAlertOptions: () => ({
    data: { projects: [] },
    isLoading: false,
    isError: false,
  }),
  useSaveErrorFeedAlert: () => ({ mutate: alerts.save, isPending: false }),
  useDeleteErrorFeedAlert: () => ({ mutate: vi.fn() }),
  useTestErrorFeedAlert: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({
    data: [],
    isLoading: false,
    isError: false,
  }),
  useSlackChannels: () => ({ data: { channels: [] } }),
}));

const REASON =
  "Viewers can't create alerts. Ask a workspace admin for Member access.";
const show = (role) =>
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <ErrorFeedAlerts />
    </AuthContext.Provider>,
  );
const createButtons = () =>
  screen.getAllByRole("button", { name: "Create alert" });

beforeEach(() => {
  alerts.rows = [];
  alerts.save = vi.fn();
});

describe("Error Feed alert rules", () => {
  it.each(["Viewer", "workspace_viewer"])(
    "switches Create alert off for a %s and says why",
    (role) => {
      show(role);

      expect(createButtons()).toHaveLength(2);
      createButtons().forEach((button) => expect(button).toBeDisabled());
      expect(screen.getByLabelText(REASON)).toBeInTheDocument();
      expect(screen.getByText(REASON)).toBeInTheDocument();
    },
  );

  it("lets a Viewer read a rule and change nothing", () => {
    alerts.rows = [
      { id: "rule-1", name: "Checkout", enabled: true, email_recipients: [] },
    ];
    show("workspace_viewer");

    expect(screen.getByText("Checkout")).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Toggle Checkout" }),
    ).toBeDisabled();
    for (const name of ["Test", "Edit Checkout", "Delete Checkout"])
      expect(screen.getByRole("button", { name })).toBeDisabled();
    expect(
      screen.getByTitle(
        "Viewers can't change alerts. Ask a workspace admin for Member access.",
      ),
    ).toBeInTheDocument();
  });

  // Without a role the account is still loading: nothing is held back.
  it.each([
    "Owner",
    "Admin",
    "Member",
    "workspace_admin",
    "workspace_member",
    undefined,
  ])("opens the form for somebody who may write (role %s)", (role) => {
    show(role);

    createButtons().forEach((button) => expect(button).toBeEnabled());
    expect(screen.queryByText(REASON)).toBeNull();
    fireEvent.click(createButtons()[0]);
    expect(screen.getByText("Create Error Feed alert")).toBeVisible();
  });

  it("lets a Member switch a rule off", () => {
    alerts.rows = [
      { id: "rule-1", name: "Checkout", enabled: true, email_recipients: [] },
    ];
    show("workspace_member");

    fireEvent.click(screen.getByRole("checkbox", { name: "Toggle Checkout" }));
    expect(alerts.save).toHaveBeenCalledWith({ id: "rule-1", enabled: false });
    expect(
      screen.getByRole("button", { name: "Delete Checkout" }),
    ).toBeEnabled();
  });
});
