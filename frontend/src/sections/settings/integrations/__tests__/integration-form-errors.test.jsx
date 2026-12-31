import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import StepCredentials from "../AddIntegrationWizard/StepCredentials";
import EditIntegrationDialog from "../EditIntegrationDialog";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  patch: vi.fn(),
}));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      post: (...args) => h.post(...args),
      patch: (...args) => h.patch(...args),
    },
  };
});

const connection = {
  id: "c0a80101-0000-4000-8000-000000000003",
  platform: "langfuse",
  display_name: "Production Langfuse",
  host_url: "https://langfuse.example.test",
  status: "active",
  sync_interval_seconds: 300,
};

const credentialError =
  "API key: Invalid credentials.; CA certificate: Certificate rejected.";
const credentialErrorResult =
  "api_key: Invalid credentials.; ca_certificate: Certificate rejected.";
const nestedError =
  "Credentials: API key: Invalid credentials.; " +
  "CA certificate: Bad certificate.";
const nestedErrorResult =
  "credentials: api_key: Invalid credentials.; " +
  "ca_certificate: Bad certificate.";
const supportSessionMessage =
  "Sign in to the web app yourself to do this; a session started by " +
  "support cannot";

const createDeferred = () => {
  let reject;
  const promise = new Promise((_, rejectPromise) => {
    reject = rejectPromise;
  });
  return { promise, reject };
};

const openCredentials = () =>
  render(
    <StepCredentials
      data={{ platform: "langfuse" }}
      onUpdate={vi.fn()}
      onNext={vi.fn()}
      onBack={vi.fn()}
    />,
  );

const openEdit = (onClose = vi.fn()) =>
  render(
    <EditIntegrationDialog open onClose={onClose} connection={connection} />,
  );

const submitEdit = async (user) => {
  await user.clear(screen.getByLabelText("Display Name"));
  await user.click(screen.getByRole("button", { name: "Save Changes" }));
};

beforeEach(() => {
  h.post.mockReset();
  h.patch.mockReset();
});

describe("integration form error recovery", () => {
  it("clears credential errors when a field changes or submit is invalid", async () => {
    const user = userEvent.setup();
    h.post.mockImplementation(() =>
      Promise.reject({ statusCode: 400, result: credentialErrorResult }),
    );
    openCredentials();

    await user.type(screen.getByLabelText(/^Public Key/), "pk-new");
    await user.type(screen.getByLabelText(/^Secret Key/), "sk-new");
    await user.click(
      screen.getByRole("button", { name: "Validate & Continue" }),
    );
    await waitFor(() =>
      expect(screen.getByText(credentialError)).toBeInTheDocument(),
    );

    await user.type(screen.getByLabelText(/^Public Key/), "-edited");
    await waitFor(() =>
      expect(screen.queryByText(credentialError)).not.toBeInTheDocument(),
    );

    const pending = createDeferred();
    h.post.mockImplementation(() => pending.promise);
    await user.click(
      screen.getByRole("button", { name: "Validate & Continue" }),
    );
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(2));

    const host = screen.getByLabelText(/^Host URL/);
    await user.clear(host);
    await user.type(host, "abc");
    pending.reject({ statusCode: 400, result: credentialErrorResult });
    await waitFor(() =>
      expect(screen.getByText(credentialError)).toBeInTheDocument(),
    );

    await user.click(
      screen.getByRole("button", { name: "Validate & Continue" }),
    );
    await waitFor(() =>
      expect(screen.getByText("Must be a valid URL")).toBeInTheDocument(),
    );
    expect(h.post).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(credentialError)).not.toBeInTheDocument();
  });

  it("formats nested validation fields without raw names", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({ statusCode: 400, result: nestedErrorResult }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(screen.getByText(nestedError)).toBeInTheDocument(),
    );
    expect(
      screen.queryByText(/api_key|ca_certificate/),
    ).not.toBeInTheDocument();
  });

  it("uses the safe fallback for a stack trace response", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({
        statusCode: 400,
        result:
          "Traceback (most recent call last):\n" +
          "  File integrations.py, line 42, in update",
      }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(
        screen.getByText("Failed to update integration"),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText(/Traceback/)).not.toBeInTheDocument();
  });

  it("shows the backend not-found message for a missing connection", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({
        statusCode: 404,
        result: "Integration connection not found.",
      }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(
        screen.getByText("Integration connection not found."),
      ).toBeInTheDocument(),
    );
  });

  it("shows the support-session permission message", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({
        statusCode: 403,
        code: "support_session",
        result: supportSessionMessage,
      }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(screen.getByText(supportSessionMessage)).toBeInTheDocument(),
    );
  });

  it("does not show permission text from a server error", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({
        statusCode: 500,
        code: "permission_denied",
        result: "Permission denied.",
      }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(
        screen.getByText("Failed to update integration"),
      ).toBeInTheDocument(),
    );
  });

  it("clears edit errors when the invalid submit follows a server error", async () => {
    const user = userEvent.setup();
    const pending = createDeferred();
    h.patch.mockImplementation(() => pending.promise);
    openEdit();

    await submitEdit(user);
    await waitFor(() => expect(h.patch).toHaveBeenCalledTimes(1));

    const host = screen.getByLabelText("Host URL");
    await user.clear(host);
    await user.type(host, "abc");
    pending.reject({
      statusCode: 400,
      result: "display_name: This field may not be blank.",
    });
    await waitFor(() =>
      expect(
        screen.getByText("Display name: This field may not be blank."),
      ).toBeInTheDocument(),
    );

    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(screen.getByText("Must be a valid URL")).toBeInTheDocument(),
    );
    expect(h.patch).toHaveBeenCalledTimes(1);
    expect(
      screen.queryByText("Display name: This field may not be blank."),
    ).not.toBeInTheDocument();
  });

  it("clears edit errors and submits an explicitly cleared name", async () => {
    const user = userEvent.setup();
    h.patch.mockImplementation(() =>
      Promise.reject({
        statusCode: 400,
        result: "display_name: This field may not be blank.",
      }),
    );
    openEdit();

    await submitEdit(user);
    await waitFor(() =>
      expect(
        screen.getByText("Display name: This field may not be blank."),
      ).toBeInTheDocument(),
    );
    await user.type(screen.getByLabelText("Display Name"), "restored");
    await waitFor(() =>
      expect(
        screen.queryByText("Display name: This field may not be blank."),
      ).not.toBeInTheDocument(),
    );

    h.patch.mockImplementation(() => Promise.resolve({ data: {} }));
    await user.clear(screen.getByLabelText("Display Name"));
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(h.patch).toHaveBeenCalledTimes(2));
    expect(h.patch.mock.calls[1][1]).toEqual({ display_name: "" });
  });
});
