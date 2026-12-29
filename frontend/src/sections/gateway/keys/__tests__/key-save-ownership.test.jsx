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
import EditKeyDialog from "../EditKeyDialog";
import { useApiKeys } from "../hooks/useApiKeys";

const { get, patch, post, enqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  patch: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../../custom-properties/hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({ data: [] }),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get, patch, post },
}));
vi.mock("notistack", () => ({ enqueueSnackbar }));
vi.mock("../useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("../hooks/useKeyProviderOptions", () => ({
  useKeyProviderOptions: () => ({
    options: ["anthropic"],
    labelFor: (id) => id,
  }),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  [get, patch, post, enqueueSnackbar].forEach((mock) => mock.mockReset());
});

const GATEWAY = "fixture-gateway";
const KEY = { id: "fixture-key", name: "service", owner: "ops" };
const response = (name, secret) => ({
  data: { result: { name, key: secret } },
});
const nameField = (dialog) =>
  within(dialog).getByRole("textbox", { name: /Name/ });
const action = (dialog, name) => within(dialog).getByRole("button", { name });

function holdReply(transport) {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  transport.mockImplementationOnce(() => promise);
  return { resolve };
}

async function advanceToTimeout() {
  try {
    await act(() => vi.advanceTimersByTimeAsync(PENDING_SAVE_TIMEOUT_MS));
  } finally {
    vi.useRealTimers();
  }
}

function KeyList() {
  const { data } = useApiKeys(GATEWAY);
  return (
    <ul>
      {data?.map(({ id, name }) => (
        <li key={id}>{name}</li>
      ))}
    </ul>
  );
}

function showCreate({ showList = false } = {}) {
  const onCreated = vi.fn();
  const onClose = vi.fn();
  const form = (open) => (
    <>
      {showList && <KeyList />}
      <CreateKeyDialog
        open={open}
        gatewayId={GATEWAY}
        onCreated={onCreated}
        onClose={onClose}
      />
    </>
  );
  const view = renderPage(form(true));
  return {
    onCreated,
    onClose,
    setOpen: (open) => view.rerender(form(open)),
    dialog: screen.getByRole("dialog", { name: "Create API key" }),
  };
}

async function submitCreate(
  dialog,
  { clock = false, label = "Create key" } = {},
) {
  if (clock) vi.useFakeTimers();
  await act(async () => {
    fireEvent.click(action(dialog, label));
  });
}

it("shows the submitted key name and restrictions as locked while creating", async () => {
  const { resolve } = holdReply(post);
  const { dialog, onCreated } = showCreate();
  const user = userEvent.setup();
  await user.type(nameField(dialog), "service");
  const provider = within(dialog).getByRole("combobox", {
    name: "Allowed providers",
  });
  await user.type(provider, "anthropic{Enter}");
  await submitCreate(dialog);

  expect(
    await within(dialog).findByRole("button", { name: "Creating key…" }),
  ).toBeDisabled();
  expect(nameField(dialog)).toBeDisabled();
  expect(provider).toBeDisabled();
  expect(
    within(dialog).getByRole("combobox", { name: "Allowed models" }),
  ).toBeDisabled();
  expect(post).toHaveBeenCalledExactlyOnceWith(
    expect.any(String),
    expect.objectContaining({
      name: "service",
      allowed_providers: ["anthropic"],
    }),
  );
  await act(async () => resolve(response("service", "synthetic-secret")));
  expect(onCreated).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({
      name: "service",
      secret: "synthetic-secret",
      requestedProviders: ["anthropic"],
    }),
  );
});

it.each(["Cancel", "Close", "Escape", "backdrop"])(
  "allows dismissal with %s after create stops waiting",
  async (method) => {
    holdReply(post);
    const { dialog, onClose } = showCreate();
    fireEvent.change(nameField(dialog), { target: { value: "service" } });
    await submitCreate(dialog, { clock: true });
    await advanceToTimeout();

    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "The server did not reply",
    );
    expect(action(dialog, "Try again")).toBeEnabled();
    expect(nameField(dialog)).toHaveValue("service");
    if (method === "Escape") {
      await userEvent.setup().keyboard("{Escape}");
    } else if (method === "backdrop") {
      const backdropTarget = dialog.parentElement;
      fireEvent.mouseDown(backdropTarget);
      fireEvent.click(backdropTarget);
    } else {
      fireEvent.click(action(dialog, method));
    }
    expect(onClose).toHaveBeenCalledOnce();
  },
);

it("hands off a late key once if the timed out form is still open", async () => {
  const { resolve } = holdReply(post);
  const { dialog, onClose, onCreated } = showCreate();
  fireEvent.change(nameField(dialog), { target: { value: "service" } });
  await submitCreate(dialog, { clock: true });
  await advanceToTimeout();
  expect(action(dialog, "Try again")).toBeEnabled();

  await act(async () => resolve(response("service", "synthetic-late-secret")));

  expect(onCreated).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({
      name: "service",
      secret: "synthetic-late-secret",
    }),
  );
  expect(onClose).toHaveBeenCalledOnce();
});

it("keeps a draft edited after the timeout while handing off the key that was created", async () => {
  const { resolve } = holdReply(post);
  const { dialog, onClose, onCreated } = showCreate();
  const field = nameField(dialog);
  fireEvent.change(field, { target: { value: "service" } });
  await submitCreate(dialog, { clock: true });
  await advanceToTimeout();
  fireEvent.change(field, { target: { value: "another-service" } });

  await act(async () => resolve(response("service", "synthetic-late-secret")));

  expect(onCreated).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({
      name: "service",
      secret: "synthetic-late-secret",
    }),
  );
  expect(onClose).not.toHaveBeenCalled();
  expect(field).toHaveValue("another-service");
  expect(within(dialog).getByRole("status")).toHaveTextContent(
    "Your newer changes were not used.",
  );
});

it("refreshes the list and reports an earlier key without revealing it in a reopened form", async () => {
  get.mockResolvedValueOnce({ data: { result: [] } }).mockResolvedValue({
    data: { result: [{ id: KEY.id, name: "service" }] },
  });
  const { resolve } = holdReply(post);
  const { dialog, onClose, onCreated, setOpen } = showCreate({
    showList: true,
  });
  await waitFor(() => expect(get).toHaveBeenCalledOnce());
  fireEvent.change(nameField(dialog), { target: { value: "service" } });
  await submitCreate(dialog, { clock: true });
  await advanceToTimeout();
  fireEvent.click(action(dialog, "Cancel"));
  expect(onClose).toHaveBeenCalledOnce();
  setOpen(false);
  setOpen(true);
  fireEvent.change(nameField(dialog), { target: { value: "new-draft" } });

  await act(async () => resolve(response("service", "synthetic-stale-secret")));

  expect(
    await screen.findByText("service", { selector: "li" }),
  ).toBeInTheDocument();
  expect(enqueueSnackbar).toHaveBeenCalledWith(
    expect.stringMatching(
      /created an API key.*Rotate the key to get a new secret/,
    ),
    expect.any(Object),
  );
  expect(onCreated).not.toHaveBeenCalled();
  expect(onClose).toHaveBeenCalledOnce();
  expect(nameField(dialog)).toHaveValue("new-draft");
});

it("does not let an earlier creation take over a retry", async () => {
  const earlier = holdReply(post);
  const retry = holdReply(post);
  const { dialog, onClose, onCreated } = showCreate();
  fireEvent.change(nameField(dialog), { target: { value: "service" } });
  await submitCreate(dialog, { clock: true });
  await advanceToTimeout();
  fireEvent.change(nameField(dialog), { target: { value: "service-retry" } });
  await submitCreate(dialog, { label: "Try again" });
  expect(post).toHaveBeenCalledTimes(2);

  await act(async () =>
    earlier.resolve(response("service", "synthetic-earlier-secret")),
  );
  expect(action(dialog, "Creating key…")).toBeDisabled();
  expect(enqueueSnackbar).toHaveBeenCalledOnce();
  expect(onCreated).not.toHaveBeenCalled();

  await act(async () =>
    retry.resolve(response("service-retry", "synthetic-retry-secret")),
  );
  expect(onCreated).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({
      name: "service-retry",
      secret: "synthetic-retry-secret",
    }),
  );
  expect(onClose).toHaveBeenCalledOnce();
});

it("does not reveal the old key when the form was closed from outside while waiting", async () => {
  const { resolve } = holdReply(post);
  const { dialog, onCreated, onClose, setOpen } = showCreate();
  fireEvent.change(nameField(dialog), { target: { value: "service" } });
  await submitCreate(dialog);
  setOpen(false);
  setOpen(true);
  const nextDialog = screen.getByRole("dialog", { name: "Create API key" });
  fireEvent.change(nameField(nextDialog), { target: { value: "new-draft" } });

  await act(async () => resolve(response("service", "synthetic-stale-secret")));

  expect(onCreated).not.toHaveBeenCalled();
  expect(onClose).not.toHaveBeenCalled();
  expect(nameField(nextDialog)).toHaveValue("new-draft");
  expect(enqueueSnackbar).toHaveBeenCalledOnce();
});

function showEdit() {
  const onClose = vi.fn();
  const form = (keyData, open) => (
    <EditKeyDialog
      open={open}
      gatewayId={GATEWAY}
      keyData={keyData}
      onClose={onClose}
    />
  );
  const view = renderPage(form(KEY, true));
  return {
    onClose,
    setKey: (keyData, open = true) => view.rerender(form(keyData, open)),
    dialog: screen.getByRole("dialog"),
  };
}

async function submitEdit(dialog, { clock = false } = {}) {
  if (clock) vi.useFakeTimers();
  await act(async () => {
    fireEvent.click(action(dialog, "Save changes"));
  });
}

it("keeps newer edits when the submitted edit succeeds", async () => {
  const { resolve } = holdReply(patch);
  const { dialog, onClose } = showEdit();
  const field = nameField(dialog);
  fireEvent.change(field, { target: { value: "submitted-name" } });
  await submitEdit(dialog);
  expect(
    await within(dialog).findByRole("button", { name: /Saving/ }),
  ).toBeDisabled();
  await userEvent.setup().type(field, "-new-draft");
  expect(patch).toHaveBeenCalledExactlyOnceWith(
    expect.any(String),
    expect.objectContaining({ name: "submitted-name" }),
  );

  await act(async () => resolve(response("submitted-name")));

  expect(onClose).not.toHaveBeenCalled();
  expect(field).toHaveValue("submitted-name-new-draft");
  expect(within(dialog).getByRole("status")).toHaveTextContent(
    "Saved. Your newer changes are not saved yet.",
  );
  expect(action(dialog, "Save changes")).toBeEnabled();
});

it("lets a stalled edit retry without erasing form values", async () => {
  const earlier = holdReply(patch);
  const retry = holdReply(patch);
  const { dialog, onClose } = showEdit();
  const field = nameField(dialog);
  fireEvent.change(field, { target: { value: "updated-name" } });
  await submitEdit(dialog, { clock: true });
  await advanceToTimeout();
  expect(within(dialog).getByRole("alert")).toHaveTextContent(
    "The server did not reply",
  );
  expect(field).toHaveValue("updated-name");
  await act(async () => {
    fireEvent.click(action(dialog, "Try again"));
  });
  expect(patch).toHaveBeenNthCalledWith(
    2,
    expect.any(String),
    expect.objectContaining({ name: "updated-name" }),
  );

  await act(async () => earlier.resolve(response("updated-name")));
  expect(onClose).not.toHaveBeenCalled();
  expect(action(dialog, /Saving/)).toBeDisabled();
  await act(async () => retry.resolve(response("updated-name")));
  expect(onClose).toHaveBeenCalledOnce();
});

it("does not close a different key's editor when an older save succeeds", async () => {
  const { resolve } = holdReply(patch);
  const { dialog, onClose, setKey } = showEdit();
  await submitEdit(dialog);
  setKey({ id: "other-key", name: "second-service" });
  const field = nameField(dialog);
  fireEvent.change(field, { target: { value: "second-service-draft" } });

  await act(async () => resolve(response("service")));

  expect(onClose).not.toHaveBeenCalled();
  expect(field).toHaveValue("second-service-draft");
  expect(action(dialog, "Save changes")).toBeEnabled();
});
