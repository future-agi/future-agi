import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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

import WebhookManagementSection from "../WebhookManagementSection";

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "" }),
}));
// A Create whose reply does not arrive within the save timeout may still
// land on the server. The dialog must never send it a second time while it
// may still land: it reads the webhook list instead, and sends again only
// once the first request failed and the list shows no such webhook.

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

const created = {
  id: "wh-new",
  name: "incident-events",
  url: "https://hooks.example.com/ops",
  events: ["error.occurred"],
  is_active: true,
  description: "",
};
const reply = (result) => ({ data: { result } });

// A request that stays open until the test answers it.
function held() {
  const request = {};
  request.promise = new Promise((resolve, reject) => {
    request.resolve = resolve;
    request.reject = reject;
  });
  return request;
}

const NOT_IN_LIST =
  "The server did not reply, and the webhook is not in the list yet. It may still be created, so it is not sent again until the server replies. Your changes are still here.";
const NOT_READ =
  "The server did not reply, and the webhook list could not be read. The webhook may still be created. Your changes are still here.";
const DID_NOT_COMPLETE =
  "The save did not complete. Your changes are still here. Try again.";

const root = "/dashboard/gateway/webhooks";

function renderWebhooks() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  window.history.pushState({}, "", root);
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

async function fillCreate() {
  await userEvent.click(
    await screen.findByRole("button", { name: "Create webhook" }),
  );
  const dialog = within(
    await screen.findByRole("dialog", { name: "Create webhook" }),
  );
  fireEvent.change(dialog.getByRole("textbox", { name: /Name/ }), {
    target: { value: created.name },
  });
  fireEvent.change(dialog.getByRole("textbox", { name: /^URL/ }), {
    target: { value: created.url },
  });
  await userEvent.click(
    dialog.getByRole("checkbox", { name: /Error occurred/ }),
  );
  return dialog;
}

// Sends the Create and lets the save timeout pass with no reply.
async function createWithNoReply(dialog) {
  fireEvent.click(dialog.getByRole("button", { name: "Create" }));
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  await act(async () => vi.advanceTimersByTimeAsync(0));
}

beforeEach(() => {
  http.list.mockReset();
  http.patch.mockReset();
  http.post.mockReset();
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("waits for a create with no reply instead of sending it again, then closes once when it lands", async () => {
  const first = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValue(reply([created]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    // The list was read once more, and the webhook is not in it yet.
    expect(http.list).toHaveBeenCalledTimes(2);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();
    expect(
      dialog.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled();

    fireEvent.click(dialog.getByRole("button", { name: "Check again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(http.list).toHaveBeenCalledTimes(3);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();
    expect(dialog.getByRole("textbox", { name: /Name/ })).toHaveValue(
      created.name,
    );

    await act(async () => first.resolve(reply(created)));
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(screen.getAllByText("Webhook created")).toHaveLength(1);
  expect(http.post).toHaveBeenCalledTimes(1);
});

it("closes a create with no reply as created when the list shows the new webhook, and stays quiet when the reply lands later", async () => {
  const first = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValue(reply([created]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(http.list).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(500));
    await act(async () => first.resolve(reply(created)));
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(screen.getAllByText("Webhook created")).toHaveLength(1);
  expect(
    screen.queryByText(`Webhook ${created.name} created`),
  ).not.toBeInTheDocument();
  expect(http.post).toHaveBeenCalledTimes(1);
  expect(
    await screen.findByRole("button", { name: `Actions for ${created.name}` }),
  ).toBeInTheDocument();
});

it("does not treat a webhook that was already listed under the same name as the new one", async () => {
  const first = held();
  const listed = { ...created, id: "wh-listed" };
  http.list.mockResolvedValue(reply([listed]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  expect(
    await screen.findByRole("button", { name: `Actions for ${listed.name}` }),
  ).toBeInTheDocument();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(http.list).toHaveBeenCalledTimes(2);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
  expect(screen.getByRole("dialog", { name: "Create webhook" })).toBeVisible();
  expect(screen.queryByText("Webhook created")).not.toBeInTheDocument();
});

it("does not send a create with no reply again when the webhook list cannot be read", async () => {
  const first = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockRejectedValueOnce(new Error("The list did not load"))
    .mockResolvedValueOnce(reply([]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(http.list).toHaveBeenCalledTimes(2);
    expect(dialog.getByText(NOT_READ)).toBeVisible();
    expect(
      dialog.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();

    fireEvent.click(dialog.getByRole("button", { name: "Check again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(http.list).toHaveBeenCalledTimes(3);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

it("does not send the same webhook from a reopened dialog while the first create has no reply", async () => {
  const first = held();
  http.list.mockResolvedValue(reply([]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();
    fireEvent.click(dialog.getByRole("button", { name: "Cancel" }));
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );

  const reopened = await fillCreate();
  await userEvent.click(reopened.getByRole("button", { name: "Create" }));
  expect(await reopened.findByText(NOT_IN_LIST)).toBeVisible();
  expect(http.post).toHaveBeenCalledTimes(1);
  expect(reopened.getByRole("textbox", { name: /Name/ })).toHaveValue(
    created.name,
  );
});

it("keeps the draft when a create with no reply then fails, and sends it again only after the list shows no webhook", async () => {
  const first = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValue(reply([created]));
  http.post
    .mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(reply(created));
  renderWebhooks();
  const dialog = await fillCreate();
  const description = dialog.getByRole("textbox", { name: "Description" });
  fireEvent.change(description, { target: { value: "Keep this draft" } });

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(dialog.getByText(NOT_IN_LIST)).toBeVisible();

    await act(async () => first.reject(new Error("Network Error")));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(dialog.getByText(DID_NOT_COMPLETE)).toBeVisible();
    expect(description).toHaveValue("Keep this draft");
    expect(dialog.getByRole("textbox", { name: /Name/ })).toHaveValue(
      created.name,
    );
    expect(dialog.getByRole("textbox", { name: /^URL/ })).toHaveValue(
      created.url,
    );
    expect(http.post).toHaveBeenCalledTimes(1);
    const listReadsBeforeRetry = http.list.mock.calls.length;

    fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    // The list was read again before the second request went out.
    expect(http.list.mock.calls.length).toBeGreaterThan(listReadsBeforeRetry);
    expect(http.post).toHaveBeenCalledTimes(2);
    expect(
      http.list.mock.invocationCallOrder[listReadsBeforeRetry],
    ).toBeLessThan(http.post.mock.invocationCallOrder[1]);
    expect(http.post.mock.calls[1][1]).toMatchObject({
      name: created.name,
      url: created.url,
      description: "Keep this draft",
    });
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(screen.getAllByText("Webhook created")).toHaveLength(1);
});

it("reads the list again before sending when the first create failed while the earlier check was still reading", async () => {
  const first = held();
  const check = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockReturnValueOnce(check.promise)
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValue(reply([created]));
  http.post
    .mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(reply(created));
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    expect(http.list).toHaveBeenCalledTimes(2);
    await act(async () => first.reject(new Error("Network Error")));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => check.resolve(reply([])));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(dialog.getByText(DID_NOT_COMPLETE)).toBeVisible();
    expect(http.post).toHaveBeenCalledTimes(1);

    fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(http.post).toHaveBeenCalledTimes(2);
    // A read that began after the failure came before the second request.
    expect(http.list.mock.invocationCallOrder[2]).toBeLessThan(
      http.post.mock.invocationCallOrder[1],
    );
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
});

it("finishes a failed create with no reply as created when the list shows it landed after all", async () => {
  const first = held();
  http.list
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValueOnce(reply([]))
    .mockResolvedValue(reply([created]));
  http.post.mockReturnValueOnce(first.promise);
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    await act(async () => first.reject(new Error("Network Error")));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(dialog.getByRole("button", { name: "Try again" }));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => vi.advanceTimersByTimeAsync(500));
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
  expect(http.post).toHaveBeenCalledTimes(1);
  expect(screen.getAllByText("Webhook created")).toHaveLength(1);
});

it("keeps the draft and the server's refusal on a create that is refused after no reply", async () => {
  const first = held();
  http.list.mockResolvedValue(reply([]));
  http.post
    .mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce(reply(created));
  renderWebhooks();
  const dialog = await fillCreate();

  vi.useFakeTimers();
  try {
    await createWithNoReply(dialog);
    const readsAtNoReply = http.list.mock.calls.length;
    await act(async () =>
      first.reject({
        status: false,
        message: "url: Enter a valid URL.",
        result: "url: Enter a valid URL.",
        details: { url: ["Enter a valid URL."] },
        statusCode: 400,
      }),
    );
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(dialog.getByRole("textbox", { name: /Name/ })).toHaveValue(
      created.name,
    );
    expect(dialog.getByRole("textbox", { name: /^URL/ })).toHaveValue(
      created.url,
    );
    expect(dialog.getByRole("textbox", { name: /^URL/ })).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(dialog.queryByText(NOT_IN_LIST)).not.toBeInTheDocument();
    expect(http.list).toHaveBeenCalledTimes(readsAtNoReply);
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});
