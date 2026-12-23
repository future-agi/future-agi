import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { endpoints } from "src/utils/axios";

import WebhookManagementSection from "../WebhookManagementSection";
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
}));

// Use the real mobile cards and dialog rather than relying on grid layout in jsdom.
vi.mock("@mui/material/useMediaQuery", () => ({ default: () => true }));

const http = vi.hoisted(() => ({
  list: vi.fn(),
  patch: vi.fn(),
  post: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (url) =>
        url === actual.endpoints.gateway.webhooks.list
          ? http.list()
          : Promise.resolve({ data: { result: [] } }),
      patch: http.patch,
      post: http.post,
    },
  };
});

const original = {
  id: "wh-ops",
  name: "ops-events",
  url: "https://hooks.example.com/ops",
  events: ["error.occurred"],
  is_active: true,
  description: "Operations notifications",
};
const renamed = { ...original, name: "incident-events" };
const reply = (result) => ({ data: { result } });

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const root = "/dashboard/gateway/webhooks";

function renderWebhooks({ path = root, cached } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (cached) {
    client.setQueryData(["agentcc-webhooks"], cached, {
      updatedAt: Date.now() - 60_000,
    });
  }
  window.history.pushState({}, "", path);
  render(
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <HelmetProvider>
          <Routes>
            <Route path={root} element={<WebhookManagementSection />} />
            <Route
              path={`${root}/:tab`}
              element={<WebhookManagementSection />}
            />
          </Routes>
        </HelmetProvider>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
  return client;
}

async function openEdit() {
  await userEvent.click(
    await screen.findByRole("button", { name: /actions for/i }),
  );
  await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
  return within(await screen.findByRole("dialog", { name: "Edit webhook" }));
}

function setName(dialog, name) {
  fireEvent.change(dialog.getByRole("textbox", { name: /Name/ }), {
    target: { value: name },
  });
}

function setDescription(dialog) {
  fireEvent.change(dialog.getByRole("textbox", { name: "Description" }), {
    target: { value: "A new description" },
  });
}

async function save(dialog) {
  await userEvent.click(dialog.getByRole("button", { name: "Save" }));
}

beforeEach(() => {
  http.list.mockReset().mockResolvedValue(reply([renamed]));
  http.patch.mockReset().mockResolvedValue(reply(renamed));
  http.post.mockReset().mockResolvedValue(reply(renamed));
});
afterEach(() => {
  focusManager.setFocused(undefined);
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("keeps an acknowledged rename when a reopened edit saves after a stale list reply", async () => {
  const readback = deferred();
  http.list
    .mockResolvedValueOnce(reply([original]))
    .mockReturnValueOnce(readback.promise);
  renderWebhooks();

  const edit = await openEdit();
  setName(edit, renamed.name);
  await save(edit);
  expect(await screen.findByText("Webhook saved")).toBeInTheDocument();
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(http.list).toHaveBeenCalledTimes(2);
  const visibleName = screen
    .getByRole("button", { name: /actions for/i })
    .getAttribute("aria-label");

  const reopened = await openEdit();
  setDescription(reopened);
  await act(async () => readback.resolve(reply([original])));
  const formName = reopened.getByRole("textbox", { name: /Name/ }).value;
  await save(reopened);
  await waitFor(() =>
    expect(http.patch).toHaveBeenNthCalledWith(
      2,
      endpoints.gateway.webhooks.update(original.id),
      expect.objectContaining({
        name: renamed.name,
        description: "A new description",
      }),
    ),
  );
  expect(visibleName).toContain(renamed.name);
  expect(formName).toBe(renamed.name);
});

it("updates the name in an older open draft without replacing its description", async () => {
  const rename = deferred();
  const readback = deferred();
  http.list
    .mockResolvedValueOnce(reply([original]))
    .mockReturnValueOnce(readback.promise);
  http.patch.mockReturnValueOnce(rename.promise);
  renderWebhooks();

  const edit = await openEdit();
  setName(edit, renamed.name);
  await save(edit);
  await userEvent.click(edit.getByRole("button", { name: "Cancel" }));
  const reopened = await openEdit();
  setDescription(reopened);
  await act(async () => rename.resolve(reply(renamed)));
  expect(
    await screen.findByText(`Webhook ${renamed.name} saved`),
  ).toBeInTheDocument();
  expect(reopened.getByRole("textbox", { name: /Name/ })).toHaveValue(
    renamed.name,
  );
  expect(reopened.getByRole("textbox", { name: "Description" })).toHaveValue(
    "A new description",
  );
  await save(reopened);
  await waitFor(() =>
    expect(http.patch).toHaveBeenNthCalledWith(
      2,
      endpoints.gateway.webhooks.update(original.id),
      expect.objectContaining({
        name: renamed.name,
        description: "A new description",
      }),
    ),
  );
});

it("ignores an older rename reply after the retry is acknowledged", async () => {
  const first = deferred();
  const second = deferred();
  const olderName = "previous-attempt";
  http.list
    .mockResolvedValueOnce(reply([original]))
    .mockResolvedValueOnce(reply([renamed]))
    .mockResolvedValue(reply([{ ...original, name: olderName }]));
  http.patch
    .mockReturnValueOnce(first.promise)
    .mockReturnValueOnce(second.promise);
  renderWebhooks();
  const edit = await openEdit();

  vi.useFakeTimers();
  try {
    setName(edit, olderName);
    fireEvent.click(edit.getByRole("button", { name: "Save" }));
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    setName(edit, renamed.name);
    fireEvent.click(edit.getByRole("button", { name: "Try again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(http.patch).toHaveBeenCalledTimes(2);
    await act(async () => second.resolve(reply(renamed)));
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(http.list).toHaveBeenCalledTimes(2);

    await act(async () =>
      first.resolve(reply({ ...original, name: olderName })),
    );
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(http.list).toHaveBeenCalledTimes(2);
  } finally {
    vi.useRealTimers();
  }
  expect(
    await screen.findByRole("button", { name: `Actions for ${renamed.name}` }),
  ).toBeInTheDocument();
});

it("keeps an intentional return to the previous name while a rename is saving", async () => {
  const rename = deferred();
  http.list.mockResolvedValueOnce(reply([original]));
  http.patch
    .mockReturnValueOnce(rename.promise)
    .mockImplementation(async (_, updates) =>
      reply({ ...original, ...updates }),
    );
  renderWebhooks();
  const edit = await openEdit();

  setName(edit, renamed.name);
  await save(edit);
  expect(edit.getByRole("button", { name: "Saving…" })).toBeDisabled();
  // The same form is still editable. Explicitly request a return to the
  // initial name as a new change, together with a new description.
  setName(edit, original.name);
  setDescription(edit);
  await act(async () => rename.resolve(reply(renamed)));
  expect(
    await edit.findByText("Saved. Your newer changes are not saved yet."),
  ).toBeInTheDocument();
  expect(edit.getByRole("textbox", { name: "Description" })).toHaveValue(
    "A new description",
  );
  const draftName = edit.getByRole("textbox", { name: /Name/ }).value;
  await save(edit);
  await waitFor(() =>
    expect(http.patch).toHaveBeenNthCalledWith(
      2,
      endpoints.gateway.webhooks.update(original.id),
      expect.objectContaining({
        name: original.name,
        description: "A new description",
      }),
    ),
  );
  expect(draftName).toBe(original.name);
});

it("keeps a confirmed rename when a later focus refresh returns the old name", async () => {
  const staleRead = deferred();
  const oldRow = { ...original, updated_at: "2026-11-20T12:00:00Z" };
  const confirmed = { ...renamed, updated_at: "2026-11-20T12:00:01Z" };
  http.list
    .mockResolvedValueOnce(reply([oldRow]))
    .mockResolvedValueOnce(reply([confirmed]))
    .mockReturnValueOnce(staleRead.promise);
  http.patch.mockResolvedValueOnce(reply(confirmed));
  renderWebhooks();
  const edit = await openEdit();
  setName(edit, renamed.name);
  await save(edit);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(
    await screen.findByRole("button", { name: `Actions for ${renamed.name}` }),
  ).toBeInTheDocument();
  expect(http.list).toHaveBeenCalledTimes(2);

  vi.useFakeTimers();
  try {
    await act(async () => focusManager.setFocused(false));
    await act(async () => vi.advanceTimersByTimeAsync(31_000));
    await act(async () => focusManager.setFocused(true));
    expect(http.list).toHaveBeenCalledTimes(3);
    await act(async () => staleRead.resolve(reply([oldRow])));
    await act(async () => vi.advanceTimersByTimeAsync(10));
  } finally {
    vi.useRealTimers();
  }
  const visibleName = screen
    .getByRole("button", { name: /actions for/i })
    .getAttribute("aria-label");
  const reopened = await openEdit();
  const formName = reopened.getByRole("textbox", { name: /Name/ }).value;
  setDescription(reopened);
  await save(reopened);
  await waitFor(() =>
    expect(http.patch).toHaveBeenNthCalledWith(
      2,
      endpoints.gateway.webhooks.update(original.id),
      expect.objectContaining({
        name: renamed.name,
        description: "A new description",
      }),
    ),
  );
  expect(visibleName).toBe(`Actions for ${renamed.name}`);
  expect(formName).toBe(renamed.name);
});

it("shows a newer server rename after a local rename", async () => {
  const confirmed = { ...renamed, updated_at: "2026-11-20T12:00:01Z" };
  const external = {
    ...renamed,
    name: "team-events",
    updated_at: "2026-11-20T12:00:02Z",
  };
  http.list
    .mockResolvedValueOnce(reply([original]))
    .mockResolvedValueOnce(reply([confirmed]))
    .mockResolvedValueOnce(reply([external]));
  http.patch.mockResolvedValueOnce(reply(confirmed));
  const client = renderWebhooks();
  const edit = await openEdit();
  setName(edit, renamed.name);
  await save(edit);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(http.list).toHaveBeenCalledTimes(2);

  await act(async () =>
    client.refetchQueries({ queryKey: ["agentcc-webhooks"], exact: true }),
  );
  expect(
    await screen.findByRole("button", { name: `Actions for ${external.name}` }),
  ).toBeInTheDocument();
  const reopened = await openEdit();
  expect(reopened.getByRole("textbox", { name: /Name/ })).toHaveValue(
    external.name,
  );
});

async function fillFirstCreate() {
  await userEvent.click(
    await screen.findByRole("button", { name: "Create webhook" }),
  );
  const dialog = within(
    await screen.findByRole("dialog", { name: "Create webhook" }),
  );
  setName(dialog, renamed.name);
  fireEvent.change(dialog.getByRole("textbox", { name: /^URL/ }), {
    target: { value: renamed.url },
  });
  await userEvent.click(
    dialog.getByRole("checkbox", { name: /Error occurred/ }),
  );
  return dialog;
}

async function submitFirstCreate() {
  const dialog = await fillFirstCreate();
  await userEvent.click(dialog.getByRole("button", { name: "Create" }));
  await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
}

it("replaces the empty state while the first create is in flight", async () => {
  const create = deferred();
  http.list.mockResolvedValueOnce(reply([]));
  http.post.mockReturnValueOnce(create.promise);
  renderWebhooks();
  expect(await screen.findByText("No webhooks yet")).toBeInTheDocument();

  await submitFirstCreate();
  expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
  expect(screen.getByText("Creating webhook…")).toBeInTheDocument();
  await act(async () => create.resolve(reply(renamed)));
});

it("does not show an empty list after the first create is acknowledged", async () => {
  const readback = deferred();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockReturnValueOnce(readback.promise);
  renderWebhooks();
  await submitFirstCreate();

  expect(await screen.findByText("Webhook created")).toBeInTheDocument();
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(http.list).toHaveBeenCalledTimes(2);
  expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
  expect(await screen.findByText("Refreshing webhooks…")).toBeInTheDocument();

  await act(async () => readback.resolve(reply([])));
  const refresh = await screen.findByRole("button", { name: "Refresh list" });
  expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
  await userEvent.click(refresh);
  expect(
    await screen.findByRole("button", { name: `Actions for ${renamed.name}` }),
  ).toBeInTheDocument();
  expect(http.post).toHaveBeenCalledTimes(1);
});

it("keeps the first create visible as pending readback while a create with no reply is checked", async () => {
  const first = deferred();
  const check = deferred();
  const readback = deferred();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockReturnValueOnce(check.promise)
    .mockReturnValueOnce(readback.promise);
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillFirstCreate();

  vi.useFakeTimers();
  try {
    fireEvent.click(dialog.getByRole("button", { name: "Create" }));
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    // No reply: the list is read to see whether the webhook was created,
    // and the Create is not offered again while that is unknown.
    expect(http.list).toHaveBeenCalledTimes(2);
    expect(
      dialog.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();

    await act(async () => check.resolve(reply([])));
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();

    await act(async () => first.resolve(reply(renamed)));
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(http.list).toHaveBeenCalledTimes(3);
    expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();

    await act(async () => readback.resolve(reply([renamed])));
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  expect(
    await screen.findByRole("button", { name: `Actions for ${renamed.name}` }),
  ).toBeInTheDocument();
  expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
});

it("shows create progress when a background refresh removes the last cached webhook", async () => {
  const backgroundRead = deferred();
  const create = deferred();
  const readback = deferred();
  const created = { ...renamed, id: "wh-new" };
  http.list
    .mockReturnValueOnce(backgroundRead.promise)
    .mockReturnValueOnce(readback.promise);
  http.post.mockReturnValueOnce(create.promise);
  renderWebhooks({ cached: [original] });

  expect(await screen.findByText(original.name)).toBeInTheDocument();
  await submitFirstCreate();
  // The only cached row was already removed by another client.
  await act(async () => backgroundRead.resolve(reply([])));
  await waitFor(() =>
    expect(screen.queryByText(original.name)).not.toBeInTheDocument(),
  );
  await act(async () => create.resolve(reply(created)));
  expect(await screen.findByText("Webhook created")).toBeInTheDocument();
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(http.list).toHaveBeenCalledTimes(2);
  expect(screen.queryByText("No webhooks yet")).not.toBeInTheDocument();
  expect(await screen.findByText("Refreshing webhooks…")).toBeInTheDocument();

  await act(async () => readback.resolve(reply([created])));
  expect(
    await screen.findByRole("button", { name: `Actions for ${created.name}` }),
  ).toBeInTheDocument();
});

it("offers a list refresh instead of another create in Deliveries after the first success", async () => {
  const readback = deferred();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockReturnValueOnce(readback.promise);
  renderWebhooks({ path: `${root}/delivery` });
  await submitFirstCreate();

  expect(await screen.findByText("Webhook created")).toBeInTheDocument();
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(http.list).toHaveBeenCalledTimes(2);
  expect(
    screen.queryByRole("button", { name: "Create webhook" }),
  ).not.toBeInTheDocument();
  expect(await screen.findByText("Refreshing webhooks…")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Send a test" }),
  ).not.toBeInTheDocument();

  await act(async () => readback.resolve(reply([])));
  await userEvent.click(
    await screen.findByRole("button", { name: "Refresh list" }),
  );
  expect(
    await screen.findByRole("button", { name: "Send a test" }),
  ).toBeInTheDocument();
  expect(http.post).toHaveBeenCalledTimes(1);
});
