import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import WebhookManagementSection from "../WebhookManagementSection";

// These cases act as an Admin: declaring, editing, deleting and test-sending
// are Owner or Admin writes (useGatewayAdmin); ownerOrAdminWrites.test.jsx
// covers the other roles.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const grids = vi.hoisted(() => ({ list: [], renderActions: false }));
/* eslint-disable react/prop-types -- AG Grid test double */
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grids.list.push(props);
    const Actions = props.columnDefs.find(
      (col) => col.colId === "actions",
    )?.cellRenderer;
    return (
      <div data-testid="ag-grid">
        {grids.renderActions &&
          Actions &&
          props.rowData?.map((row) => (
            <Actions key={row.id} data={row} context={props.context} />
          ))}
      </div>
    );
  }),
}));
/* eslint-enable react/prop-types */

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  // These exports are rebound when SnackbarProvider mounts; look them up at
  // call time so the toast-dismissal assertion exercises a real snackbar.
  enqueueSnackbar.mockImplementation((...args) =>
    actual.enqueueSnackbar(...args),
  );
  return {
    ...actual,
    enqueueSnackbar,
    closeSnackbar: (...args) => actual.closeSnackbar(...args),
  };
});

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...http } };
});

const state = vi.hoisted(() => ({
  webhooks: [],
  webhooksLoading: false,
  webhooksError: null,
  refetch: null,
  events: [],
  eventsCalls: [],
  create: null,
  update: null,
  test: null,
  retry: null,
}));

const { guardrailsRead } = vi.hoisted(() => ({
  guardrailsRead: vi.fn(() => false),
}));
vi.mock("../../guardrails/hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: guardrailsRead,
}));

vi.mock("../hooks/useWebhooks", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    useWebhooks: () => ({
      data: state.webhooksLoading ? undefined : state.webhooks,
      isLoading: state.webhooksLoading,
      error: state.webhooksError,
      refetch: state.refetch,
    }),
    useCreateWebhook: (options) =>
      state.realSaveHooks
        ? actual.useCreateWebhook(options)
        : { mutate: state.create, isPending: false },
    useUpdateWebhook: (options) =>
      state.realSaveHooks
        ? actual.useUpdateWebhook(options)
        : { mutate: state.update, isPending: false },
    useDeleteWebhook: () => ({ mutate: vi.fn(), isPending: false }),
    useTestWebhook: () =>
      state.realDeliveryHooks
        ? actual.useTestWebhook()
        : { mutate: state.test, isPending: false },
    useWebhookEvents: (params) => {
      if (state.realDeliveryHooks) return actual.useWebhookEvents(params);
      state.eventsCalls.push(params);
      const rows = params?.webhook_id
        ? state.events.filter((event) => event.webhook === params.webhook_id)
        : state.events;
      return { data: rows, isLoading: false, error: null, refetch: vi.fn() };
    },
    useRetryWebhookEvent: () => ({ mutate: state.retry, isPending: false }),
  };
});

const OPS = {
  id: "wh-ops",
  name: "ops-events",
  url: "https://hooks.example.com/ops/a-long-path/that/wraps/onto/more/than/one/line",
  events: ["error.occurred", "guardrail.triggered", "budget.exceeded"],
  is_active: true,
  headers: {},
  created_at: "2026-10-20T09:26:39Z",
};

function renderAt(path, client = new QueryClient()) {
  window.history.pushState({}, "", path);
  return render(
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <HelmetProvider>
          <Routes>
            <Route
              path="/dashboard/gateway/webhooks/:tab?"
              element={<WebhookManagementSection />}
            />
          </Routes>
        </HelmetProvider>
      </SnackbarProvider>
    </QueryClientProvider>,
  );
}

function phone(narrow) {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => {
  grids.list = [];
  enqueueSnackbar.mockClear();
  http.get.mockReset();
  http.post.mockReset();
  state.realDeliveryHooks = false;
  state.webhooks = [OPS];
  state.webhooksLoading = false;
  state.webhooksError = null;
  state.refetch = vi.fn();
  state.events = [];
  state.eventsCalls = [];
  state.create = vi.fn();
  state.update = vi.fn();
  state.test = vi.fn();
  state.retry = vi.fn();
});

describe("Webhooks list at 390 (g24d layout)", () => {
  it("loads as card-shaped skeletons below 640px", () => {
    phone(true);
    state.webhooksLoading = true;
    renderAt("/dashboard/gateway/webhooks");
    expect(
      screen.getAllByTestId("stacked-card-skeleton").length,
    ).toBeGreaterThanOrEqual(3);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
  });

  it("keeps the table-shaped skeleton at 640px and up", () => {
    phone(false);
    state.webhooksLoading = true;
    renderAt("/dashboard/gateway/webhooks");
    expect(
      screen.queryByTestId("stacked-card-skeleton"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("webhooks-loading")).toBeInTheDocument();
  });
});

afterEach(() => vi.unstubAllGlobals());

async function sendOnPhone(user) {
  await user.click(
    screen.getByRole("button", { name: "Actions for ops-events" }),
  );
  await user.click(screen.getByRole("menuitem", { name: "Send test" }));
}

const receiverWarning = {
  success: false,
  status_code: 500,
  error: "The receiver is unavailable and could not process this test event.",
};
const resultCard = () =>
  screen.getByRole("status", { name: "Latest webhook test" });

describe("Send test warning placement", () => {
  it.each([360, 390])(
    "keeps the receiver warning in the result card at %s",
    async (width) => {
      const user = userEvent.setup();
      vi.stubGlobal("innerWidth", width);
      phone(true);
      state.test.mockImplementation((_id, callbacks) =>
        callbacks.onSuccess(receiverWarning),
      );
      renderAt("/dashboard/gateway/webhooks");

      await sendOnPhone(user);

      const result = within(resultCard());
      expect(result.getByText("Test to ops-events")).toBeVisible();
      expect(
        result
          .getByText(/^https:\/\/hooks\.example\.com\//)
          .closest("[data-sentry-block].ph-no-capture"),
      ).not.toBeNull();
      expect(result.getByText("Not delivered")).toBeVisible();
      expect(result.getByText("HTTP 500")).toBeVisible();
      expect(result.getByText(receiverWarning.error)).toBeVisible();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      await user.click(result.getByRole("button", { name: "View deliveries" }));
      expect(window.location.search).toBe("?webhook=wh-ops");
    },
  );

  it("ignores a repeated reply after the next test starts", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("innerWidth", 390);
    phone(true);
    renderAt("/dashboard/gateway/webhooks");

    await sendOnPhone(user);
    const first = state.test.mock.calls[0][1];
    act(() => first.onSuccess(receiverWarning));
    await sendOnPhone(user);
    const second = state.test.mock.calls[1][1];
    act(() =>
      first.onSuccess({ ...receiverWarning, error: "Old receiver reply" }),
    );
    expect(resultCard()).toHaveTextContent("Sending test…");
    act(() =>
      second.onSuccess({ ...receiverWarning, error: "New receiver reply" }),
    );
    act(() => first.onSuccess(receiverWarning));
    expect(resultCard()).toHaveTextContent("New receiver reply");
  });

  it("shows the receiver warning after switching tabs during a test", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("innerWidth", 390);
    phone(true);
    state.realDeliveryHooks = true;
    const client = new QueryClient();
    client.setQueryData(["agentcc-webhook-events", {}], []);
    http.get.mockResolvedValue({ data: { result: [] } });
    let reply;
    http.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          reply = resolve;
        }),
    );
    renderAt("/dashboard/gateway/webhooks", client);

    await sendOnPhone(user);
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(resultCard()).toHaveTextContent("Sending test…");
    const deliveries = screen.getByRole("tab", { name: "Deliveries" });
    await user.click(deliveries);
    expect(deliveries).toHaveAttribute("aria-selected", "true");
    const webhooks = screen.getByRole("tab", { name: /^Webhooks/ });
    await user.click(webhooks);
    expect(webhooks).toHaveAttribute("aria-selected", "true");

    await act(async () => reply({ data: { result: receiverWarning } }));
    expect(await screen.findByText(receiverWarning.error)).toBeVisible();
    const result = within(resultCard());
    expect(result.getByText("Not delivered")).toBeVisible();
    expect(result.getByText("HTTP 500")).toBeVisible();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("does not reopen a dismissed warning card when the reply arrives", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("innerWidth", 390);
    phone(true);
    renderAt("/dashboard/gateway/webhooks");

    await sendOnPhone(user);
    const callbacks = state.test.mock.calls[0][1];
    await user.click(
      within(resultCard()).getByRole("button", { name: "Dismiss" }),
    );
    act(() => callbacks.onSuccess(receiverWarning));
    expect(
      screen.queryByRole("status", { name: "Latest webhook test" }),
    ).not.toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
