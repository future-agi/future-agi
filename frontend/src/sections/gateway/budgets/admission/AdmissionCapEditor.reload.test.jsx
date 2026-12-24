import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { PENDING_SAVE_TIMEOUT_MS } from "../../hooks/usePendingSave";
import AdmissionCapEditor from "./AdmissionCapEditor";
import { ACTIVE_URL, createFakeBackend } from "./testing/serverFake";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
      orgConfig: {
        active: "/agentcc/org-configs/active/",
        create: "/agentcc/org-configs/",
      },
      apiKeys: "/agentcc/api-keys/",
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));

const button = (name) => screen.getByRole("button", { name });
const ceiling = () => screen.getByLabelText("Per-run ceiling (USD)");
const setCeiling = (value) =>
  fireEvent.change(ceiling(), { target: { value } });

async function openDraft({ active = false } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const config = {
    organization: "org-a",
    budgets: {
      policy_revision: 5,
      ...(active && {
        admission_caps_enabled: true,
        enabled: true,
        fail_mode: "closed",
        no_max_tokens: "clamp",
      }),
    },
    ...(active && { routing: { agents: { max_run_usd: 10 } } }),
  };
  const backend = createFakeBackend({ config, ledger: "ready" });
  get.mockImplementation(backend.get);
  post.mockImplementation(backend.post);
  render(
    <QueryClientProvider client={client}>
      <AdmissionCapEditor gatewayId="gw-1" />
    </QueryClientProvider>,
  );
  fireEvent.click(await screen.findByTestId("admission-edit"));
  await waitFor(() =>
    expect(screen.getByTestId("admission-keys-status")).toHaveAttribute(
      "data-state",
      "ready",
    ),
  );
  setCeiling("29.14");
  const reads = [];
  get.mockImplementation((url, options) =>
    url === ACTIVE_URL
      ? new Promise((resolve, reject) => reads.push({ resolve, reject }))
      : backend.get(url, options),
  );
  const reply = (revision = 5) => ({
    data: {
      status: true,
      admission_cap_ledger: "ready",
      result: {
        ...config,
        budgets: { ...config.budgets, policy_revision: revision },
      },
    },
  });
  return { reads, reply };
}

afterEach(() => {
  vi.useRealTimers();
  vi.resetAllMocks();
});

it("preserves the draft and edits typed while the policy is reloading", async () => {
  const { reads, reply } = await openDraft();
  fireEvent.click(button("Reload admission policy"));

  expect(ceiling()).toHaveValue(29.14);
  expect(button("Reloading admission policy…")).toBeDisabled();
  expect(button("Activate draft")).toBeDisabled();
  setCeiling("37.24");
  await act(async () => reads[0].resolve(reply()));

  expect(ceiling()).toHaveValue(37.24);
  expect(button("Activate draft")).toBeEnabled();
  expect(post).not.toHaveBeenCalled();
});

it("shows a server error, then loads the saved policy on retry without losing the draft", async () => {
  const { reads, reply } = await openDraft({ active: true });
  expect(
    screen.getByText("Daily caps active in saved policy"),
  ).toBeInTheDocument();
  expect(button("Activate draft")).toBeEnabled();

  fireEvent.click(button("Reload admission policy"));
  await act(async () => reads[0].reject({ statusCode: 500 }));

  expect(ceiling()).toHaveValue(29.14);
  expect(button("Activate draft")).toBeDisabled();
  expect(screen.queryByText(/in this release/i)).not.toBeInTheDocument();
  expect(screen.getByTestId("admission-error")).toHaveTextContent(
    /server error/i,
  );
  const retry = button("Retry");
  fireEvent.click(retry);
  fireEvent.click(retry);
  expect(reads).toHaveLength(2);
  expect(ceiling()).toHaveValue(29.14);
  expect(button("Reloading admission policy…")).toBeDisabled();
  expect(screen.queryByText(/in this release/i)).not.toBeInTheDocument();
  expect(button("Activate draft")).toBeDisabled();
  expect(screen.queryByText("Daily caps inactive")).not.toBeInTheDocument();
  expect(
    screen.queryByText("No admission caps configured"),
  ).not.toBeInTheDocument();
  expect(
    screen.getByRole("status", { name: "Loading admission policy" }),
  ).toBeVisible();
  await act(async () => reads[1].resolve(reply(6)));

  expect(screen.getByText("Daily caps active in saved policy")).toBeVisible();
  expect(screen.queryByTestId("admission-error")).not.toBeInTheDocument();
  expect(ceiling()).toHaveValue(29.14);
  expect(button("Activate draft")).toBeDisabled();
  expect(screen.getByText(/The saved policy changed/)).toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it.each(["success", "server error"])(
  "keeps the draft after a timeout and ignores a late %s after a newer reload",
  async (outcome) => {
    const { reads, reply } = await openDraft();
    vi.useFakeTimers();
    fireEvent.click(button("Reload admission policy"));
    act(() => vi.advanceTimersByTime(PENDING_SAVE_TIMEOUT_MS));

    expect(screen.getByText(/The server did not reply/)).toBeInTheDocument();
    expect(ceiling()).toHaveValue(29.14);
    fireEvent.click(button("Try again"));
    await act(async () => reads[1].resolve(reply(6)));
    setCeiling("37.24");
    await act(async () => {
      if (outcome === "success") reads[0].resolve(reply(5));
      else reads[0].reject({ statusCode: 500 });
    });

    expect(screen.queryByTestId("admission-error")).not.toBeInTheDocument();
    expect(ceiling()).toHaveValue(37.24);
    expect(button("Activate draft")).toBeDisabled();
    expect(screen.getByText(/The saved policy changed/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  },
);
