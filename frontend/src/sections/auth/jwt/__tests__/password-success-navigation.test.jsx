import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import InviteAcceptedPage from "../invite-accepted";
import ResetPasswordView from "../jwt-password-reset-view";
import {
  NOTICE_MAX_AGE_MS,
  consumePasswordSuccessNotice,
  redirectToLoginWithNotice,
} from "../password-success-notice";

const mocks = vi.hoisted(() => ({ login: vi.fn(), post: vi.fn() }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ login: mocks.login }),
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ uuid: "id", token: "example" }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn().mockResolvedValue({}), post: mocks.post },
  endpoints: {
    invite: { accept_invitation: () => "/invite" },
    auth: { passwordReset: () => "/reset" },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../RightSectionAuth", () => ({ default: () => null }));

const replace = vi.fn();
beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("location", { ...window.location, replace });
});
afterEach(() => {
  sessionStorage.clear();
  vi.unstubAllGlobals();
});

async function submitPassword(view, button) {
  render(
    <QueryClientProvider client={new QueryClient()}>{view}</QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.type(
    await screen.findByPlaceholderText("Enter your password"),
    "Example123",
  );
  await user.type(
    screen.getByPlaceholderText("Confirm your password"),
    "Example123",
  );
  const submit = screen.getByRole("button", { name: button });
  await user.click(submit);
  return submit;
}

it.each([
  [false, "/dashboard"],
  [true, "/auth/jwt/setup-org"],
])("replaces the document after invite login (first: %s, target: %s)", async (first, target) => {
  const response = { status: 200, data: { is_first_login: first } };
  mocks.post.mockResolvedValue(response);
  let finishLogin;
  mocks.login.mockReturnValueOnce(
    new Promise((resolve) => {
      finishLogin = resolve;
    }),
  );
  await submitPassword(<InviteAcceptedPage />, "Set password & continue");
  await waitFor(() => expect(mocks.login).toHaveBeenCalledWith(response));
  expect(replace).not.toHaveBeenCalled();
  finishLogin();
  await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith(target));
});

it.each([
  [false, "New password set successfully"],
  [true, "Password set successfully. Please log in."],
])("carries the success notice to a fresh login page (invite: %s)", async (invite, message) => {
  mocks.post.mockResolvedValue({ status: 200, data: {} });
  if (invite) mocks.login.mockRejectedValueOnce(new Error("Login unavailable"));
  await submitPassword(
    invite ? <InviteAcceptedPage /> : <ResetPasswordView />,
    invite ? "Set password & continue" : "Update password",
  );
  await waitFor(() =>
    expect(replace).toHaveBeenCalledExactlyOnceWith("/auth/jwt/login"),
  );
  const enqueue = vi.fn();
  consumePasswordSuccessNotice(enqueue);
  consumePasswordSuccessNotice(enqueue);
  expect(enqueue).toHaveBeenCalledExactlyOnceWith(message, { variant: "success" });
});

it("shows a notice inside the age limit once", () => {
  sessionStorage.setItem(
    "passwordSuccessNotice",
    JSON.stringify({ id: "reset", at: Date.now() - NOTICE_MAX_AGE_MS + 5_000 }),
  );
  const enqueue = vi.fn();
  consumePasswordSuccessNotice(enqueue);
  consumePasswordSuccessNotice(enqueue);
  expect(enqueue).toHaveBeenCalledExactlyOnceWith("New password set successfully", {
    variant: "success",
  });
});

it.each([
  [
    "an expired",
    () => JSON.stringify({ id: "reset", at: Date.now() - NOTICE_MAX_AGE_MS - 5_000 }),
  ],
  ["a future-dated", () => JSON.stringify({ id: "reset", at: Date.now() + 60_000 })],
  ["an unreadable", () => "reset"],
  ["an unknown", () => JSON.stringify({ id: "other", at: Date.now() })],
])("drops %s stored notice without showing it", (_, stored) => {
  sessionStorage.setItem("passwordSuccessNotice", stored());
  const enqueue = vi.fn();
  consumePasswordSuccessNotice(enqueue);
  expect(enqueue).not.toHaveBeenCalled();
  expect(sessionStorage.getItem("passwordSuccessNotice")).toBeNull();
});

it.each([
  [false, "Update password"],
  [true, "Set password & continue"],
])("keeps the submit busy while the page leaves (invite: %s)", async (invite, button) => {
  mocks.post.mockResolvedValue({ status: 200, data: {} });
  // The busy submit shows its progress label, so keep the element itself.
  const submit = await submitPassword(
    invite ? <InviteAcceptedPage /> : <ResetPasswordView />,
    button,
  );
  await waitFor(() => expect(replace).toHaveBeenCalledOnce());
  expect(submit).toBeDisabled();
});

it("keeps the in-memory success toast when a storage write fails", () => {
  const enqueue = vi.fn();
  const navigate = vi.fn();
  const write = vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
    throw new Error("Storage unavailable");
  });
  try {
    redirectToLoginWithNotice("reset", enqueue, navigate);
    expect(navigate).toHaveBeenCalledExactlyOnceWith("/auth/jwt/login", {
      replace: true,
    });
    expect(enqueue).toHaveBeenCalledExactlyOnceWith("New password set successfully", {
      variant: "success",
    });
    expect(replace).not.toHaveBeenCalled();
  } finally {
    write.mockRestore();
  }
});

it("renders the invitation page under the replay text-mask class", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <InviteAcceptedPage />
    </QueryClientProvider>,
  );
  const field = await screen.findByPlaceholderText("Enter your password");
  expect(field.closest(`.${AUTH_REPLAY_MASK_CLASS}`)).not.toBeNull();
});
