import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderPage } from "../../guardrails/__tests__/helpers";
import { PENDING_SAVE_TIMEOUT_MS } from "../../hooks/usePendingSave";
import CreateKeyDialog from "../CreateKeyDialog";

const post = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post },
}));
vi.mock("../AccessListField", () => ({ default: () => null }));
vi.mock("../AllowedProvidersField", () => ({ default: () => null }));
vi.mock("../useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  post.mockReset();
});

async function startCreate({
  cancelImmediately = false,
  draftName = "service",
  clock = false,
} = {}) {
  let resolve;
  let reject;
  post.mockImplementation(
    () =>
      new Promise((resolvePost, rejectPost) => {
        resolve = resolvePost;
        reject = rejectPost;
      }),
  );
  const user = userEvent.setup();
  const onCreated = vi.fn();
  const onClose = vi.fn();
  renderPage(
    <CreateKeyDialog
      open
      gatewayId="fixture-gateway"
      onCreated={onCreated}
      onClose={onClose}
    />,
  );
  const dialog = screen.getByRole("dialog", { name: "Create API key" });
  await user.type(
    within(dialog).getByRole("textbox", { name: /Name/ }),
    draftName,
  );
  const submit = within(dialog).getByRole("button", { name: "Create key" });
  if (cancelImmediately) {
    const cancel = within(dialog).getByRole("button", { name: "Cancel" });
    act(() => {
      fireEvent.click(submit);
      fireEvent.click(cancel);
    });
  } else if (clock) {
    vi.useFakeTimers();
    fireEvent.click(submit);
  } else {
    await user.click(submit);
  }
  if (clock) {
    expect(post).toHaveBeenCalledOnce();
  } else {
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
  }
  return { dialog, onClose, onCreated, resolve, reject, user };
}

it("prevents dismissal while creating and hands off the one-time key when it is ready", async () => {
  const { dialog, onClose, onCreated, resolve, user } = await startCreate();
  const cancel = within(dialog).getByRole("button", { name: "Cancel" });
  const close = within(dialog).getByRole("button", { name: "Close" });
  expect(cancel).toBeDisabled();
  expect(close).toBeDisabled();
  expect(
    within(dialog).getByRole("button", { name: /Creating key/ }),
  ).toBeDisabled();

  fireEvent.click(cancel);
  fireEvent.click(close);
  await user.keyboard("{Escape}");
  const backdropTarget = dialog.parentElement;
  fireEvent.mouseDown(backdropTarget);
  fireEvent.click(backdropTarget);
  expect(onClose).not.toHaveBeenCalled();

  resolve({
    data: { result: { name: "service", key: "synthetic-show-once" } },
  });
  await waitFor(() =>
    expect(onCreated).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        name: "service",
        secret: "synthetic-show-once",
      }),
    ),
  );
  expect(onClose).toHaveBeenCalledOnce();
});

it("keeps the reveal when Cancel is pressed before the pending state renders", async () => {
  const { onClose, onCreated, resolve } = await startCreate({
    cancelImmediately: true,
  });
  expect(onClose).not.toHaveBeenCalled();
  resolve({
    data: { result: { name: "service", key: "synthetic-show-once" } },
  });
  await waitFor(() => expect(onCreated).toHaveBeenCalledOnce());
  expect(onClose).toHaveBeenCalledOnce();
});

it("restores dismissal if creating fails and keeps the draft", async () => {
  const { dialog, onClose, onCreated, reject, user } = await startCreate();
  const cancel = within(dialog).getByRole("button", { name: "Cancel" });
  expect(cancel).toBeDisabled();
  reject({ message: "The request failed" });
  expect(await within(dialog).findByRole("alert")).toHaveTextContent(
    "The request failed",
  );
  expect(within(dialog).getByRole("textbox", { name: /Name/ })).toHaveValue(
    "service",
  );
  expect(cancel).toBeEnabled();
  expect(within(dialog).getByRole("button", { name: "Close" })).toBeEnabled();
  expect(onCreated).not.toHaveBeenCalled();
  await user.click(cancel);
  expect(onClose).toHaveBeenCalledOnce();
});

it("shows a rejected name under its input and clears that message on edit", async () => {
  const { dialog, reject, user } = await startCreate({
    draftName: "checkout service",
  });
  const field = within(dialog).getByRole("textbox", { name: /Name/ });
  const rule =
    "Name can only contain letters, numbers, hyphens, and underscores";
  reject({ statusCode: 400, result: `name: ${rule}` });

  await waitFor(() => expect(field).toHaveAccessibleDescription(rule));
  expect(field).toHaveAttribute("aria-invalid", "true");
  expect(field).toHaveValue("checkout service");
  expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
  await user.clear(field);
  await user.type(field, "checkout-service");
  expect(field).not.toHaveAccessibleDescription(rule);
  expect(field).toHaveAttribute("aria-invalid", "false");
});

it("does not mark a corrected draft invalid when the submitted name is rejected", async () => {
  const { dialog, reject } = await startCreate({
    draftName: "checkout service",
    clock: true,
  });
  // The name can be corrected once the timeout unlocks the form.
  await act(() => vi.advanceTimersByTimeAsync(PENDING_SAVE_TIMEOUT_MS));
  vi.useRealTimers();
  const field = within(dialog).getByRole("textbox", { name: /Name/ });
  fireEvent.change(field, { target: { value: "checkout-service" } });
  reject({ statusCode: 400, result: "name: Use hyphens instead of spaces" });

  await within(dialog).findByRole("button", { name: "Create key" });
  expect(field).toHaveValue("checkout-service");
  expect(field).toHaveAttribute("aria-invalid", "false");
  expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
  expect(field).toHaveAccessibleDescription(
    'The name "checkout service" was refused: Use hyphens instead of spaces',
  );
});

it("hands off the one-time key when Name changes before a retry renders as pending", async () => {
  const { dialog, onClose, onCreated, reject } = await startCreate({
    draftName: "checkout service",
  });
  const field = within(dialog).getByRole("textbox", { name: /Name/ });
  reject({ statusCode: 400, result: "name: Use hyphens instead of spaces" });
  await within(dialog).findByRole("button", { name: "Create key" });
  fireEvent.change(field, { target: { value: "checkout-service" } });
  const retry = await within(dialog).findByRole("button", {
    name: "Create key",
  });
  post.mockResolvedValueOnce({
    data: { result: { name: "checkout-service", key: "synthetic-retry-key" } },
  });

  act(() => {
    fireEvent.click(retry);
    fireEvent.change(field, {
      target: { value: "checkout-service-new-draft" },
    });
  });

  await waitFor(() =>
    expect(post).toHaveBeenNthCalledWith(
      2,
      expect.any(String),
      expect.objectContaining({ name: "checkout-service" }),
    ),
  );
  await waitFor(() =>
    expect(onCreated).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        name: "checkout-service",
        secret: "synthetic-retry-key",
      }),
    ),
  );
  expect(onClose).toHaveBeenCalledOnce();
});
