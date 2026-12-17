// TH-15428: a notification channel can be edited in place and sent a test
// notification from its row; the page shows what the destination answered.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider } from "@mui/material/styles";

import AlertsSection from "./AlertsSection";
import { faTestTheme } from "../__tests__/faTheme";
import { grid } from "../logs/__tests__/fakeAgGrid";
import {
  cutHeaders,
  gridBudget1440,
  minimumGridWidth,
} from "../logs/__tests__/gridFit";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));
const state = vi.hoisted(() => ({
  config: null,
  level: 8,
  testMutate: vi.fn(),
  editMutate: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: state.toast }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: state.config,
    isLoading: false,
    refetch: vi.fn(),
  }),
  useUpdateConfig: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn(),
    isPending: false,
  }),
  useTestAlertChannel: () => ({ mutate: state.testMutate, isPending: false }),
  useUpdateAlertChannel: () => ({
    mutate: state.editMutate,
    isPending: false,
    isError: false,
    error: null,
  }),
}));

const TEAMS = {
  name: "teams",
  type: "webhook",
  url: "https://contoso.webhook.office.com/webhookb2/__encrypted__",
  headers: { "X-Api-Key": "__encrypted__" },
};

const view = () => (
  <HelmetProvider>
    <ThemeProvider theme={faTestTheme("light")}>
      <MemoryRouter>
        <AlertsSection tab="channels" />
      </MemoryRouter>
    </ThemeProvider>
  </HelmetProvider>
);

beforeEach(() => {
  state.level = 8;
  state.config = {
    org_sections_enforced: ["alerting"],
    alerting: {
      enabled: true,
      rules: [{ name: "errors", metric: "error_count", channels: ["teams"] }],
      channels: [TEAMS, { name: "off", type: "log", enabled: false }],
    },
  };
  state.testMutate.mockReset();
  state.editMutate.mockReset();
  state.toast.mockReset();
});

const answer = (result) =>
  state.testMutate.mockImplementation((_vars, options) => {
    options.onSuccess(result);
    options.onSettled?.();
  });

describe("notification channel edit and test", () => {
  it("keeps the channel actions within the desktop grid budget", () => {
    render(view());
    expect(cutHeaders(grid.props)).toEqual([]);
    expect(minimumGridWidth(grid.props)).toBeLessThanOrEqual(gridBudget1440());
  });

  it("opens the channel in an edit dialog and saves through update-alert-channel", async () => {
    const user = userEvent.setup();
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Edit channel teams" }),
    );
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Edit channel teams")).toBeInTheDocument();
    expect(
      dialog.getByText(/1 rule notifies this channel/),
    ).toBeInTheDocument();
    await user.clear(dialog.getByLabelText(/Channel name/));
    await user.type(dialog.getByLabelText(/Channel name/), "teams-oncall");
    await user.click(dialog.getByRole("button", { name: "Save changes" }));

    expect(state.editMutate).toHaveBeenCalledWith(
      {
        gatewayId: "default",
        name: "teams",
        channel: {
          name: "teams-oncall",
          type: "webhook",
          url: TEAMS.url,
          headers: { "X-Api-Key": "__encrypted__" },
        },
      },
      expect.any(Object),
    );
  });

  it("sends a test and shows the destination's HTTP status", async () => {
    const user = userEvent.setup();
    answer({
      channel: "teams",
      delivered: true,
      status_code: 200,
      refused: false,
      error: "",
      response_body: "",
    });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    expect(state.testMutate).toHaveBeenCalledWith(
      { gatewayId: "default", name: "teams" },
      expect.any(Object),
    );
    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).toHaveTextContent(
      'Test notification sent to "teams". The destination answered HTTP 200.',
    );
  });

  it("says real alerts are not sent when a test is delivered with alerting off", async () => {
    const user = userEvent.setup();
    state.config.alerting.enabled = false;
    answer({
      channel: "teams",
      delivered: true,
      status_code: 200,
      refused: false,
      error: "",
      response_body: "",
    });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).toHaveTextContent(
      'Test notification sent to "teams". The destination answered HTTP 200.',
    );
    expect(result).toHaveTextContent(
      /Alerting is switched off for this organization .* so real alerts are not sent to this channel/,
    );
  });

  it("does not warn about alerting when it is on", async () => {
    const user = userEvent.setup();
    answer({ channel: "teams", delivered: true, status_code: 200 });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).not.toHaveTextContent(/Alerting is switched off/);
  });

  it("shows the destination's error status and answer", async () => {
    const user = userEvent.setup();
    answer({
      channel: "teams",
      delivered: false,
      status_code: 400,
      refused: false,
      error: "webhook returned 400",
      response_body: "Webhook message delivery failed",
    });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).toHaveTextContent(
      'The test to "teams" failed: the destination answered HTTP 400.',
    );
    expect(result).toHaveTextContent("Webhook message delivery failed");
  });

  it("says when the gateway refused the destination's address", async () => {
    const user = userEvent.setup();
    answer({
      channel: "teams",
      delivered: false,
      status_code: 0,
      refused: true,
      error:
        "egress refused: a private address that mcp.egress.private_allow does not list",
      response_body: "",
    });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).toHaveTextContent(/The gateway refused to send the test/);
    expect(result).toHaveTextContent(/mcp\.egress\.private_allow/);
  });

  it("shows a refused request's own message", async () => {
    const user = userEvent.setup();
    state.testMutate.mockImplementation((_vars, options) => {
      options.onError({
        result: "alerting.channels has no channel named 'teams'.",
      });
      options.onSettled?.();
    });
    render(view());
    await user.click(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    );

    const result = await screen.findByTestId("gateway-channel-test-result");
    expect(result).toHaveTextContent(/no channel named 'teams'/);
  });

  it("does not offer a test for a channel that is off", () => {
    render(view());
    expect(
      screen.getByRole("button", { name: "Send test to channel off" }),
    ).toBeDisabled();
  });

  it("keeps Edit and Send test from a non-admin", () => {
    state.level = 1;
    render(view());
    expect(
      screen.getByRole("button", { name: "Edit channel teams" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Send test to channel teams" }),
    ).toBeDisabled();
  });
});
