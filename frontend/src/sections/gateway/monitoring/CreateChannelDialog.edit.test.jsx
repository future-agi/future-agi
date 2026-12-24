// The channel dialog in edit mode. The same fields as create; a
// URL or header value stored as a credential reads back masked and is kept
// unless the user replaces it.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import CreateChannelDialog from "./CreateChannelDialog";

const edit = vi.hoisted(() => ({ mutate: vi.fn(), state: {} }));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null,
  }),
  useUpdateAlertChannel: () => ({
    mutate: edit.mutate,
    isPending: false,
    isError: false,
    error: null,
    ...edit.state,
  }),
}));

const MASKED_URL = "https://contoso.webhook.office.com/webhookb2/__encrypted__";
const TEAMS = {
  name: "teams",
  type: "webhook",
  url: MASKED_URL,
  headers: { "X-Api-Key": "__encrypted__", "X-Env": "prod" },
  severity_filter: "critical",
};
const channels = [TEAMS, { name: "audit-log", type: "log" }];

function open(channel = TEAMS, props = {}) {
  render(
    <CreateChannelDialog
      open
      onClose={vi.fn()}
      gatewayId="default"
      existingChannels={channels}
      channel={channel}
      {...props}
    />,
  );
}

const sent = () => edit.mutate.mock.calls[0][0];

describe("CreateChannelDialog edit mode", () => {
  beforeEach(() => {
    edit.mutate.mockReset();
    edit.state = {};
  });

  it("keeps the saved URL and header values when left blank", async () => {
    const user = userEvent.setup();
    open(TEAMS, { usedBy: 2 });
    expect(screen.getByText("Edit channel teams")).toBeInTheDocument();
    expect(screen.getByText(/2 rules notify this channel/)).toBeInTheDocument();
    expect(screen.getByLabelText(/URL/)).toHaveValue("");
    expect(
      screen.getByText(/Saved URL \(https:\/\/contoso.webhook.office.com\/…\)/),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent()).toEqual({
      gatewayId: "default",
      name: "teams",
      channel: {
        name: "teams",
        type: "webhook",
        url: MASKED_URL,
        headers: { "X-Api-Key": "__encrypted__", "X-Env": "prod" },
      },
    });
  });

  it("replaces the URL and header values the user enters", async () => {
    const user = userEvent.setup();
    open();
    await user.type(
      screen.getByLabelText(/URL/),
      "https://contoso.webhook.office.com/webhookb2/new",
    );
    const values = screen.getAllByLabelText("Value");
    await user.type(values[0], "k-456");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().channel).toEqual({
      name: "teams",
      type: "webhook",
      url: "https://contoso.webhook.office.com/webhookb2/new",
      headers: { "X-Api-Key": "k-456", "X-Env": "prod" },
    });
  });

  it("asks for saved header values again when the URL changes", async () => {
    const user = userEvent.setup();
    open();
    await user.type(
      screen.getByLabelText(/URL/),
      "https://contoso.webhook.office.com/webhookb2/new",
    );

    expect(
      screen.getByText(/A new URL needs its header values entered again/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("asks for the value again when a header with a saved value is renamed", async () => {
    const user = userEvent.setup();
    open();
    const names = screen.getAllByLabelText("Header name");
    await user.clear(names[0]);
    await user.type(names[0], "Authorization");

    // The saved value is not sent under the new name and the row is not
    // dropped either: save waits until the value is typed again.
    expect(
      screen.getByText(/A renamed header needs its value entered again/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(screen.getAllByLabelText("Value")[0]).toHaveAttribute(
      "aria-invalid",
      "true",
    );

    await user.type(screen.getAllByLabelText("Value")[0], "Bearer k-789");
    expect(
      screen.queryByText(/A renamed header needs its value entered again/),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(sent().channel.headers).toEqual({
      Authorization: "Bearer k-789",
      "X-Env": "prod",
    });
  });

  it("keeps a saved header value when its name is changed back", async () => {
    const user = userEvent.setup();
    open();
    const names = screen.getAllByLabelText("Header name");
    await user.clear(names[0]);
    await user.type(names[0], "X-Api-Keys");
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await user.type(names[0], "{Backspace}");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(sent().channel.headers).toEqual({
      "X-Api-Key": "__encrypted__",
      "X-Env": "prod",
    });
  });

  it("adds and removes headers", async () => {
    const user = userEvent.setup();
    open();
    await user.click(
      screen.getByRole("button", { name: "Remove header X-Env" }),
    );
    await user.click(screen.getByRole("button", { name: "Add header" }));
    const names = screen.getAllByLabelText("Header name");
    await user.type(names[names.length - 1], "X-Team");
    const values = screen.getAllByLabelText("Value");
    await user.type(values[values.length - 1], "sre");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().channel.headers).toEqual({
      "X-Api-Key": "__encrypted__",
      "X-Team": "sre",
    });
  });

  it("renames the channel but refuses a name another channel has", async () => {
    const user = userEvent.setup();
    open();
    const name = screen.getByLabelText(/Channel name/);
    await user.clear(name);
    await user.type(name, "audit-log");
    expect(
      screen.getByText(/A channel with this name already exists/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();

    await user.clear(name);
    await user.type(name, "teams-oncall");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(sent().name).toBe("teams");
    expect(sent().channel.name).toBe("teams-oncall");
  });

  it("needs the URL again to change the type of a channel with a saved URL", async () => {
    const user = userEvent.setup();
    open();
    await user.click(screen.getByLabelText(/Type/));
    await user.click(screen.getByRole("option", { name: "Slack" }));

    expect(
      screen.getByText(/Enter the URL again to change the type/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();

    await user.type(
      screen.getByLabelText(/URL/),
      "https://hooks.slack.com/services/T0/B0/new",
    );
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(sent().channel).toEqual({
      name: "teams",
      type: "slack",
      url: "https://hooks.slack.com/services/T0/B0/new",
    });
  });

  it("keeps the URL and the header values out of session replay", () => {
    open();
    for (const field of [
      screen.getByLabelText(/URL/),
      ...screen.getAllByLabelText("Value"),
    ]) {
      expect(field.closest("[data-sentry-block].ph-no-capture")).not.toBeNull();
    }
    expect(
      screen
        .getByLabelText(/Channel name/)
        .closest("[data-sentry-block], .ph-no-capture"),
    ).toBeNull();
  });

  it("prefills a URL that holds no credential", () => {
    open({ name: "plain", type: "webhook", url: "https://example.com/hook" });
    expect(screen.getByLabelText(/URL/)).toHaveValue(
      "https://example.com/hook",
    );
  });

  it("shows why the platform refused the save", () => {
    edit.state = {
      isError: true,
      error: {
        result:
          "alerting entry 'teams' changes its address or auth settings, so its saved credential is not kept. Enter the credential again.",
      },
    };
    open();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /changes its address or auth settings/,
    );
  });

  // The two paths the API answers with (outbound_settings.py
  // alerting_settings_error): by place in a list, by name in a map.
  it.each(["alerting.channels[0].url", "alerting.channels.teams.url"])(
    "names the address as the form does, not by its place in the settings (%s)",
    (path) => {
      edit.state = {
        isError: true,
        error: {
          statusCode: 400,
          result: `${path} must be an https URL`,
        },
      };
      open();
      expect(screen.getByRole("alert")).toHaveTextContent(
        /^The URL must be an https URL$/,
      );
    },
  );

  // A save checks every stored channel that is on, so the refusal can be
  // about another one than the channel in the form.
  it.each(["alerting.channels[1].url", "alerting.channels.on.call.url"])(
    "names the other channel whose address is refused (%s)",
    (path) => {
      edit.state = {
        isError: true,
        error: { statusCode: 400, result: `${path} could not be resolved` },
      };
      open(TEAMS, {
        existingChannels: [
          TEAMS,
          { name: "on.call", type: "webhook", url: "https://gone.example/x" },
        ],
      });
      expect(screen.getByRole("alert")).toHaveTextContent(
        /^The URL of channel "on\.call" could not be resolved$/,
      );
    },
  );
});
