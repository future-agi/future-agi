// "Request log retention (days)" could be saved before anything was deleted by it.
// Such days delete nothing until somebody saves them again: the Security tab says so,
// and the editor asks once before a save that deletes logs.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";
import { logDeletionToConfirm, withStartedLogDeletion } from "./logRetention";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
const { post, get, state, stub } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  state: { current: undefined },
  stub: (label) => () => ({ default: () => `${label} body` }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post, get },
  endpoints: {
    gateway: {
      config: (id) => `/agentcc/gateways/${id}/config/`,
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("./ProviderConfigTab", stub("Providers"));
vi.mock("./GuardrailConfigTab", stub("Guardrails"));
vi.mock("./GatewayLogStorage", stub("Log storage"));

const DAY = 24 * 60 * 60 * 1000;
const daysAgo = (days) => new Date(Date.now() - days * DAY).toISOString();
const LABEL = "Request log retention (days)";
const NOTE = /Nothing has been deleted by these 30 days so far\./;
const START = "When I save, start deleting logs older than 30 days";
const QUESTION = "Delete gateway logs older than 30 days?";

function openEditor(privacy, logRetention) {
  state.current = logRetention;
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          mutationCache: new MutationCache({ onError: () => {} }),
          defaultOptions: {
            mutations: { retry: false },
            queries: { retry: false },
          },
        })
      }
    >
      <OrgConfigEditor
        open
        onClose={vi.fn()}
        defaultTab={6}
        initialConfig={{ version: 4, privacy, tool_policy: {} }}
      />
    </QueryClientProvider>,
  );
}
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save and activate" }));
const sent = () => post.mock.calls.map(([, body]) => body);

beforeEach(() => {
  post.mockReset();
  get.mockReset();
  post.mockResolvedValue({
    data: { status: true, result: { version: 5, gateway_synced: true } },
  });
  get.mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        org_sections_enforced: ["ip_acl"],
        ...(state.current ? { log_retention: state.current } : {}),
      },
    },
  }));
});

describe("days for gateway logs that were saved before the update", () => {
  const old = { retention: { request_log_days: 30 } };
  const waiting = { days: 30, deletes: false, oldest_log_at: daysAgo(400) };

  it("says that nothing was deleted, and another save leaves it so", async () => {
    openEditor(old, waiting);
    expect(await screen.findByText(NOTE)).toHaveTextContent(
      /The oldest gateway log is from \d{2} \w{3} \d{4}\./,
    );
    expect(screen.getByLabelText(START)).not.toBeChecked();

    fireEvent.click(screen.getByLabelText("Enable tool policy"));
    save();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(sent()[0]).toMatchObject({ tool_policy: { enabled: true } });
    expect(sent()[0]).not.toHaveProperty("privacy");
    expect(screen.queryByText(QUESTION)).toBeNull();
  });

  it("asks once, and only then sends the same days", async () => {
    openEditor(old, waiting);
    fireEvent.click(await screen.findByLabelText(START));
    save();

    const dialog = (await screen.findByText(QUESTION)).closest(
      "[role='dialog']",
    );
    expect(dialog).toHaveTextContent(
      /The oldest log is from .* Deleted logs cannot be brought back\. Spend totals are kept\./,
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(post).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByText(QUESTION)).toBeNull());

    save();
    fireEvent.click(
      await screen.findByRole("button", { name: "Save and delete logs" }),
    );
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(sent()[0].privacy).toEqual({ retention: { request_log_days: 30 } });
  });
});

describe("other days for gateway logs", () => {
  it("asks for a new value only when it deletes a log", async () => {
    openEditor({}, { days: null, deletes: false, oldest_log_at: daysAgo(40) });
    const field = await screen.findByLabelText(LABEL);
    await waitFor(() => expect(get).toHaveBeenCalled());
    fireEvent.change(field, { target: { value: "30" } });
    expect(screen.queryByText(NOTE)).toBeNull();
    save();
    await screen.findByText(QUESTION);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText(QUESTION)).toBeNull());

    fireEvent.change(field, { target: { value: "60" } });
    save();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(sent()[0].privacy.retention.request_log_days).toBe(60);
  });

  it("says that days which delete already do so", async () => {
    openEditor(
      { retention: { request_log_days: 30 } },
      { days: 30, deletes: true, oldest_log_at: daysAgo(29) },
    );
    await screen.findByText(
      /Gateway logs older than 30 days are deleted every night\./,
    );
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(screen.queryByLabelText(START)).toBeNull();
  });
});

describe("the patch and the question", () => {
  const patch = { privacy: { retention: { request_log_days: 30 } } };

  it("asks without a date while the server has not said when the oldest log is from", () => {
    expect(logDeletionToConfirm(patch, undefined)).toEqual({
      days: 30,
      oldest: null,
    });
    expect(logDeletionToConfirm(patch, { oldest_log_at: null })).toBeNull();
    expect(logDeletionToConfirm({ privacy: {} }, undefined)).toBeNull();
    expect(
      logDeletionToConfirm({
        privacy: { retention: { request_log_days: null } },
      }),
    ).toBeNull();
  });

  it("keeps the other changes, and writes an old spelling anew", () => {
    expect(
      withStartedLogDeletion(
        { audit: { enabled: true }, privacy: { trace_content: false } },
        { retention: { requestLogDays: 14 } },
      ),
    ).toEqual({
      audit: { enabled: true },
      privacy: {
        trace_content: false,
        retention: { request_log_days: 14, requestLogDays: null },
      },
    });
  });
});
