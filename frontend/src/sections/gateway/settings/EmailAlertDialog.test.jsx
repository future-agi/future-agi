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
    expect(await screen.findByLabelText(/SMTP host/)).toHaveValue(
      "smtp.example.com",
    );
    expect(screen.getByLabelText(/SMTP port/)).toHaveValue(2525);
    expect(screen.getByLabelText("Username")).toHaveValue("ops-user");
    expect(screen.getByLabelText(/From email/)).toHaveValue(
      "alerts@example.com",
    );
    expect(screen.getByLabelText("Cooldown (minutes)")).toHaveValue(15);
    expect(
      screen.getByRole("checkbox", { name: "Alert is active" }),
    ).not.toBeChecked();

    await user.click(screen.getByRole("button", { name: "Update" }));

    expect(mockUpdateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "alert-1",
        provider: "smtp",
        cooldown_minutes: 15,
        provider_config: expect.objectContaining({
          host: "smtp.example.com",
          port: 2525,
          from_email: "alerts@example.com",
          username: "ops-user",
        }),
      }),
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

    await user.click(update);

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
    await user.type(screen.getByLabelText(/API Key/), "sg.test");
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
    await user.click(update);

    // Sent as saved: the name is part of the email's From line.
    expect(mockUpdateMutate.mock.calls[0][0]).toMatchObject({
      recipients: ["Ops <ops@example.com>"],
      provider_config: { from_email: '"Acme, Inc." <alerts@acme.example>' },
    });
  });

  it.each([
    "a@example.com, Bob <b@example.com>",
    "Acme, Inc. <a@example.com>",
    "Acme <not an address>",
    "Acme <a@example.com",
  ])("refuses %s as a sender", async (from_email) => {
    render(
      <EmailAlertDialog
        open
        onClose={vi.fn()}
        alert={namedAlert({ provider_config: { api_key: "****", from_email } })}
      />,
    );
    expect(
      await screen.findByText("Enter a valid email address."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update" })).toBeDisabled();
  });

  it("takes only plain addresses for SendGrid, and says so after a switch", async () => {
    const user = userEvent.setup();
    render(<EmailAlertDialog open onClose={vi.fn()} alert={namedAlert()} />);
    const update = screen.getByRole("button", { name: "Update" });
    await vi.waitFor(() => expect(update).toBeEnabled());

    await user.click(screen.getByLabelText(/Email provider/));
    await user.click(screen.getByRole("option", { name: "SendGrid" }));
    await user.type(screen.getByLabelText(/API Key/), "sg.new");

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
