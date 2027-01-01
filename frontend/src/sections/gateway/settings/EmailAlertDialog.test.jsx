import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import EmailAlertDialog from "./EmailAlertDialog";

const mockCreateMutate = vi.fn();
const mockUpdateMutate = vi.fn();
const mockTestMutate = vi.fn();

vi.mock("./hooks/useEmailAlerts", () => ({
  useCreateEmailAlert: () => ({ mutate: mockCreateMutate, isPending: false }),
  useUpdateEmailAlert: () => ({ mutate: mockUpdateMutate, isPending: false }),
  useTestEmailAlert: () => ({ mutate: mockTestMutate, isPending: false }),
}));

describe("EmailAlertDialog", () => {
  beforeEach(() => {
    mockCreateMutate.mockReset();
    mockUpdateMutate.mockReset();
    mockTestMutate.mockReset();
  });

  it("prefills edit form values returned by the snake_case email alert API", async () => {
    const user = userEvent.setup();

    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-1",
          name: "Browser settings alert",
          recipients: ["ops@example.com"],
          events: ["budget.exceeded"],
          provider: "smtp",
          provider_config: {
            host: "smtp.example.com",
            port: 2525,
            username: "ops-user",
            password: "****",
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 15,
          is_active: false,
        }}
      />,
    );

    expect(screen.getByText("Edit email alert")).toBeInTheDocument();
    expect(
      screen.getByDisplayValue("Browser settings alert"),
    ).toBeInTheDocument();
    expect(screen.getByText("ops@example.com")).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Budget exceeded" }),
    ).toBeChecked();
    expect(await screen.findByLabelText(/SMTP host/i)).toHaveValue(
      "smtp.example.com",
    );
    expect(screen.getByLabelText(/SMTP port/i)).toHaveValue(2525);
    expect(screen.getByLabelText("Username")).toHaveValue("ops-user");
    expect(screen.getByLabelText(/From email/)).toHaveValue(
      "alerts@example.com",
    );
    expect(screen.getByLabelText("Cooldown (minutes)")).toHaveValue(15);
    expect(
      screen.getByRole("checkbox", { name: "Alert is active" }),
    ).not.toBeChecked();

    await user.click(screen.getByRole("button", { name: "Update" }));

    // Nothing was changed, so the server keeps everything. The form's thresholds are
    // the defaults of an alert that has none, and no event that uses them is chosen.
    expect(mockUpdateMutate).toHaveBeenCalledWith(
      { id: "alert-1" },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });

  it("removes the saved SMTP login when the username is cleared", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-1",
          name: "SMTP alert",
          recipients: ["ops@example.com"],
          events: ["error.occurred"],
          provider: "smtp",
          provider_config: {
            host: "smtp.example.com",
            port: 587,
            username: "ops-user",
            password: "****",
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 5,
          is_active: true,
        }}
      />,
    );

    await user.clear(await screen.findByLabelText("Username"));
    await user.click(screen.getByRole("button", { name: "Update" }));

    expect(mockUpdateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        provider_config: expect.objectContaining({
          username: "",
          password: "",
        }),
      }),
      expect.anything(),
    );
  });

  it("saves an SMTP alert that holds a password and no username", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-1",
          name: "SMTP alert",
          recipients: ["ops@example.com"],
          events: ["error.occurred"],
          provider: "smtp",
          provider_config: {
            host: "smtp.example.com",
            port: 587,
            password: "****",
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 5,
          is_active: true,
        }}
      />,
    );
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());
    await user.clear(screen.getByLabelText("Cooldown (minutes)"));
    await user.type(screen.getByLabelText("Cooldown (minutes)"), "7");

    await user.click(update);

    // The login is as it was, so the server hears nothing of it.
    expect(mockUpdateMutate).toHaveBeenCalledWith(
      { id: "alert-1", cooldown_minutes: 7 },
      expect.anything(),
    );
  });

  describe("sends what the person changed, and nothing else", () => {
    const saved = {
      id: "alert-1",
      name: "SMTP alert",
      recipients: ["ops@example.com"],
      events: ["error.occurred"],
      thresholds: { latency_ms: 900 },
      provider: "smtp",
      provider_config: {
        host: "smtp.example.com",
        port: 587,
        username: "ops-user",
        password: "****",
        from_email: "alerts@example.com",
        use_tls: false,
      },
      cooldown_minutes: 5,
      is_active: true,
      filters: {},
    };
    const type = async (user, label, value) => {
      const field = screen.getByLabelText(label);
      await user.clear(field);
      await user.type(field, value);
    };
    const open = async (alert = saved) => {
      const user = userEvent.setup();
      render(<EmailAlertDialog open onClose={vi.fn()} alert={alert} />);
      return user;
    };
    const sent = async (user) => {
      const update = screen.getByRole("button", { name: "Update" });
      await vi.waitFor(() => expect(update).toBeEnabled());
      await user.click(update);
      expect(mockUpdateMutate).toHaveBeenCalledTimes(1);
      return mockUpdateMutate.mock.calls[0][0];
    };

    it("a cooldown", async () => {
      const user = await open();
      await type(user, "Cooldown (minutes)", "9");
      expect(await sent(user)).toEqual({ id: "alert-1", cooldown_minutes: 9 });
    });

    it("a sender", async () => {
      const user = await open();
      await type(user, /From email/, "new@example.com");
      expect(await sent(user)).toEqual({
        id: "alert-1",
        provider_config: { from_email: "new@example.com" },
      });
    });

    it("another server, with its password", async () => {
      const user = await open();
      await type(user, /SMTP host/, "smtp.other.example");
      await type(user, "Password", "a-new-one");
      expect(await sent(user)).toEqual({
        id: "alert-1",
        provider_config: {
          host: "smtp.other.example",
          password: "a-new-one",
        },
        // The server that the form was opened with, so that the password goes to no
        // other one when somebody else moved the alert meanwhile.
        shown_connection: {
          provider: "smtp",
          host: "smtp.example.com",
          port: 587,
        },
      });
    });

    it("a password, with the server that it was typed for", async () => {
      const user = await open();
      await type(user, "Password", "a-new-one");
      expect(await sent(user)).toEqual({
        id: "alert-1",
        provider_config: { password: "a-new-one" },
        shown_connection: {
          provider: "smtp",
          host: "smtp.example.com",
          port: 587,
        },
      });
    });

    it("another provider, with all of its settings", async () => {
      const user = await open();
      await user.click(screen.getByLabelText(/Email provider/));
      await user.click(screen.getByRole("option", { name: "Resend" }));
      await type(user, /API key/i, "a-made-up-key");
      expect(await sent(user)).toMatchObject({
        name: "SMTP alert",
        provider: "resend",
        provider_config: {
          api_key: "a-made-up-key",
          from_email: "alerts@example.com",
        },
        shown_connection: { provider: "smtp" },
      });
    });
  });

  it("says that the server did not confirm the last email, or the test", async () => {
    const user = userEvent.setup();
    const alert = {
      id: "a1",
      name: "Errors",
      recipients: ["ops@example.com"],
      events: ["error.occurred"],
      provider: "smtp",
      provider_config: { host: "mail.example.com", from_email: "a@b.example" },
      delivery_unconfirmed: true,
    };
    const { rerender } = render(
      <EmailAlertDialog open onClose={vi.fn()} alert={alert} />,
    );
    expect(
      screen.getByText(
        "The mail server took the last email and has not confirmed it yet. Check the inbox.",
      ),
    ).toBeInTheDocument();
    rerender(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{ ...alert, delivery_unconfirmed: false }}
      />,
    );
    expect(screen.queryByText(/has not confirmed/)).toBeNull();

    const message =
      "The mail server took the test email and has not confirmed it yet. Check the inbox.";
    mockTestMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({ status: true, result: { message, unconfirmed: true } }),
    );
    await user.click(screen.getByRole("button", { name: /Send test/ }));
    expect(screen.getByText(message).closest(".MuiAlert-root")).toHaveClass(
      "MuiAlert-standardWarning",
    );
  });

  it.each([
    ["SMTP host", "smtp.other.example"],
    ["SMTP port", "2525"],
  ])(
    "asks for the saved SMTP password again when the %s changes",
    async (label, value) => {
      const user = userEvent.setup();
      render(
        <EmailAlertDialog
          open
          onClose={vi.fn()}
          alert={{
            id: "alert-1",
            name: "SMTP alert",
            recipients: ["ops@example.com"],
            events: ["error.occurred"],
            provider: "smtp",
            provider_config: {
              host: "smtp.example.com",
              port: 587,
              username: "ops-user",
              password: "****",
              from_email: "alerts@example.com",
            },
            cooldown_minutes: 5,
            is_active: true,
          }}
        />,
      );
      const update = screen.getByRole("button", { name: "Update" });
      await vi.waitFor(() => expect(update).toBeEnabled());

      const field = screen.getByLabelText(new RegExp(label));
      await user.clear(field);
      await user.type(field, value);
      await user.tab();

      expect(
        await screen.findByText(/Enter the password again/),
      ).toBeInTheDocument();
      expect(update).toBeDisabled();

      await user.type(screen.getByLabelText("Password"), "new-password");
      await vi.waitFor(() => expect(update).toBeEnabled());
    },
  );

  it("says at the end of the form which recipient keeps Create off", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} />);
    await user.type(screen.getByLabelText(/Recipients/), "ops@{Enter}");
    await user.tab();
    expect(
      await screen.findByText("Recipients: Not a valid email: ops@"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });

  it("keeps Create off until the required fields are valid, with the reason next to each", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} />);
    const create = screen.getByRole("button", { name: "Create" });
    expect(create).toBeDisabled();

    await user.click(screen.getByLabelText(/Alert name/));
    await user.tab();
    expect(screen.getByText("Enter an alert name.")).toBeInTheDocument();

    await user.type(screen.getByLabelText(/Alert name/), "Checkout errors");
    await user.type(
      screen.getByLabelText(/Recipients/),
      "ops@example.com{Enter}",
    );
    await user.click(screen.getByRole("checkbox", { name: "Error occurred" }));
    await user.type(screen.getByLabelText(/API key/i), "sg.test");
    await user.type(screen.getByLabelText(/From email/), "not-an-email");
    await user.tab();
    expect(
      screen.getByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(create).toBeDisabled();

    await user.clear(screen.getByLabelText(/From email/));
    await user.type(screen.getByLabelText(/From email/), "alerts@example.com");
    const cooldown = screen.getByLabelText("Cooldown (minutes)");
    await user.clear(cooldown);
    await user.tab();
    expect(
      screen.getByText("Enter a whole number of minutes, 0 or more."),
    ).toBeInTheDocument();
    await user.type(cooldown, "0");
    expect(
      screen.getByText("No cooldown, sends on every matching event."),
    ).toBeInTheDocument();

    await user.click(create);
    expect(mockCreateMutate.mock.calls[0][0]).not.toHaveProperty(
      "shown_connection",
    );
    expect(mockCreateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        recipients: ["ops@example.com"],
        cooldown_minutes: 0,
        provider_config: {
          api_key: "sg.test",
          from_email: "alerts@example.com",
        },
      }),
      expect.any(Object),
    );
  });

  it("keeps a stored API key on edit, but asks for one when the provider changes", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-2",
          name: "Budget",
          recipients: ["ops@example.com"],
          events: ["budget.exceeded"],
          provider: "sendgrid",
          provider_config: {
            api_key: "****",
            from_email: "alerts@example.com",
          },
          cooldown_minutes: 5,
          is_active: true,
        }}
      />,
    );
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());

    await user.click(screen.getByLabelText(/Email provider/));
    await user.click(screen.getByRole("option", { name: "Resend" }));

    await vi.waitFor(() => expect(update).toBeDisabled());
  });

  it("says in the form, whole, why the last email failed and that a certificate is not verified", () => {
    const alert = {
      id: "a1",
      name: "Errors",
      recipients: ["ops@example.com"],
      events: ["error.occurred"],
      provider: "smtp",
      provider_config: { host: "mail.example.com", port: 587 },
      last_error: "The SMTP server did not accept the username and password.",
      certificate_unverified: true,
    };
    const { rerender } = render(
      <EmailAlertDialog open onClose={vi.fn()} alert={alert} />,
    );
    expect(
      screen.getByText(
        "Last delivery failed: The SMTP server did not accept the username and password.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/certificate could not be verified.*then use Send test/),
    ).toBeInTheDocument();
    rerender(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{ ...alert, last_error: null, certificate_unverified: false }}
      />,
    );
    expect(screen.queryByText(/could not be verified/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Last delivery failed/)).not.toBeInTheDocument();
  });

  const namedAlert = (fields) => ({
    id: "alert-4",
    name: "Named sender",
    recipients: ["Ops <ops@example.com>"],
    events: ["error.occurred"],
    provider: "resend",
    provider_config: {
      api_key: "****",
      from_email: "Acme Alerts <alerts@acme.example>",
    },
    cooldown_minutes: 5,
    is_active: true,
    ...fields,
  });
  const smtp = { host: "smtp.example.com", port: 587 };

  it.each([
    [
      "Resend",
      "resend",
      {
        api_key: "****",
        from_email: '"Acme, Inc." <alerts@acme.example>',
      },
    ],
    [
      "SMTP",
      "smtp",
      { ...smtp, from_email: '"Acme, Inc." <alerts@acme.example>' },
    ],
    [
      "SMTP, with a sender on a host name without a dot,",
      "smtp",
      { ...smtp, from_email: "alerts@mailhost" },
    ],
    [
      "SMTP, with a username and no password,",
      "smtp",
      { ...smtp, username: "ops-user", from_email: "alerts@example.com" },
    ],
  ])(
    "edits an alert over %s that sends as it is",
    async (_, provider, provider_config) => {
      const user = userEvent.setup();
      render(
        <EmailAlertDialog
          open
          onClose={vi.fn()}
          alert={namedAlert({ provider, provider_config })}
        />,
      );
      const update = screen.getByRole("button", { name: "Update" });
      await vi.waitFor(() => expect(update).toBeEnabled());
      const name = screen.getByLabelText(/Alert name/);
      await user.clear(name);
      await user.type(name, "Renamed");
      await user.click(update);

      expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
        id: "alert-4",
        name: "Renamed",
      });
    },
  );

  it.each([
    ["resend", { api_key: "****" }],
    ["smtp", { host: "smtp.example.com", port: 587 }],
  ])("edits a %s alert whose addresses carry a name", async (provider, cfg) => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={namedAlert({
          provider,
          provider_config: {
            ...cfg,
            from_email: '"Acme, Inc." <alerts@acme.example>',
          },
        })}
      />,
    );
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());
    const sender = screen.getByLabelText(/From email/);
    await user.clear(sender);
    await user.type(sender, '"Acme, Inc." <billing@acme.example>');
    await vi.waitFor(() => expect(update).toBeEnabled());
    await user.click(update);

    // Sent as typed: the name is part of the email's From line. The recipients
    // were not changed, so the server keeps them with their name.
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      id: "alert-4",
      provider_config: { from_email: '"Acme, Inc." <billing@acme.example>' },
    });
  });

  it("asks for the password when the username of an alert without one changes", async () => {
    const user = userEvent.setup();
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={namedAlert({
          provider: "smtp",
          provider_config: {
            ...smtp,
            username: "ops-user",
            from_email: "alerts@example.com",
          },
        })}
      />,
    );
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());

    await user.type(screen.getByLabelText("Username"), "-2");
    await user.tab();

    expect(
      await screen.findByText("Enter the password too, or clear the username."),
    ).toBeInTheDocument();
    expect(update).toBeDisabled();
  });

  it.each([
    "a@example.com, Bob <b@example.com>",
    "Acme, Inc. <a@example.com>",
    "Acme <not an address>",
    "Acme <a@example.com",
  ])("refuses %s as a new sender", async (sender) => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} alert={namedAlert()} />);
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());

    const from = screen.getByLabelText(/From email/);
    await user.clear(from);
    await user.type(from, sender);
    await user.tab();

    expect(
      await screen.findByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(update).toBeDisabled();
  });

  it("takes only plain addresses for SendGrid, and says so after a switch", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} alert={namedAlert()} />);
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());

    await user.click(screen.getByLabelText(/Email provider/));
    await user.click(screen.getByRole("option", { name: "SendGrid" }));
    await user.type(screen.getByLabelText(/API key/i), "sg.new");

    expect(
      await screen.findByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Not a valid email: Ops <ops@example.com>"),
    ).toBeInTheDocument();
    expect(update).toBeDisabled();
  });

  it("checks the addresses of a new alert again when the provider changes", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} />);
    const choose = async (provider) => {
      await user.click(screen.getByLabelText(/Email provider/));
      await user.click(screen.getByRole("option", { name: provider }));
      await user.click(screen.getByLabelText(/Alert name/));
    };
    const badRecipient = "Not a valid email: Ops <ops@example.com>";

    // SendGrid, the default, takes only plain addresses.
    await user.type(
      screen.getByLabelText(/Recipients/),
      "Ops <ops@example.com>{Enter}",
    );
    await user.tab();
    expect(await screen.findByText(badRecipient)).toBeInTheDocument();

    await choose("Resend");
    await vi.waitFor(() =>
      expect(screen.queryByText(badRecipient)).not.toBeInTheDocument(),
    );
    // Not visited yet, so nothing is asked for.
    expect(screen.queryByText("Enter the from email.")).not.toBeInTheDocument();

    await user.type(
      screen.getByLabelText(/From email/),
      "Acme <alerts@acme.example>",
    );
    await choose("SendGrid");
    expect(
      await screen.findByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(screen.getByText(badRecipient)).toBeInTheDocument();
  });

  it("shows what a saved alert is missing as soon as it opens", async () => {
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={{
          id: "alert-3",
          name: "Old alert",
          recipients: [],
          events: ["error.occurred"],
          provider: "sendgrid",
          provider_config: {},
          cooldown_minutes: 5,
          is_active: true,
        }}
      />,
    );

    expect(
      await screen.findByText("Add at least one recipient."),
    ).toBeInTheDocument();
    expect(screen.getByText("Enter the API key.")).toBeInTheDocument();
    expect(screen.getByText("Enter the from email.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();
  });
});
