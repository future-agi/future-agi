import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import RunGuardControl from "./RunGuardControl";

// A Stop or Resume whose answer did not say "nothing changed" (a 502 from
// Django, the 503 audit_unavailable after the gateway applied the change, a
// network error or a timeout) must not read as "the run was not stopped".
// The control says the outcome is not known, reads the run's state again
// and offers a refresh of that state, never a second POST. Only a definite
// refusal (400, 403, 404, 409) says the run was not changed.

const state = vi.hoisted(() => ({
  level: 8,
  get: vi.fn(),
  post: vi.fn(),
  guard: null,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: state.get, post: state.post },
  };
});

const RUN = "run-7";
const GUARD_URL = `/agentcc/mcp/runs/${RUN}/guard/`;

const guard = (overrides = {}) => ({
  org_id: "org-1",
  run_id: RUN,
  stopped: false,
  stop_reason: "",
  calls: 3,
  max_calls: 10,
  on_breach: "pause",
  paused: false,
  ...overrides,
});

// What src/utils/axios rejects with: the response body spread, the HTTP
// status as statusCode and Axios' transport code (no `response`).
const refusal = (
  statusCode,
  body = {},
  transportCode = "ERR_BAD_RESPONSE",
) => ({
  ...body,
  statusCode,
  transportCode,
  responseHeaders: {},
});

const DJANGO_502 = refusal(502, {
  status: false,
  result: "The gateway could not be reached for MCP data.",
  code: "gateway_unreachable",
});
const AUDIT_503 = refusal(503, {
  status: false,
  result:
    "The gateway accepted the run change, but its audit record could not be saved. Refresh the run state before trying again.",
  code: "audit_unavailable",
});
const GUARD_503 = refusal(503, {
  status: false,
  result: "Run guard state is unavailable. Retry shortly.",
  code: "run_guard_unavailable",
});
const NETWORK = refusal(undefined, { message: "Network Error" }, "ERR_NETWORK");
const TIMEOUT = refusal(
  undefined,
  { message: "timeout of 30000ms exceeded" },
  "ECONNABORTED",
);

beforeEach(() => {
  state.level = 8;
  state.get.mockReset();
  state.post.mockReset();
  state.get.mockImplementation(async (url) => {
    if (url === GUARD_URL)
      return { data: { status: true, result: state.guard } };
    throw new Error(`unexpected GET ${url}`);
  });
});

const button = (name) => screen.getByRole("button", { name });

async function stopFailsWith(error, after) {
  state.guard = guard();
  state.post.mockImplementation(async () => {
    state.guard = after;
    throw error;
  });
  renderMcp(<RunGuardControl runId={RUN} />);
  await screen.findByText("Running");
  fireEvent.click(button("Stop run"));
  const dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
  return screen.findByRole("alert");
}

async function resumeFailsWith(error, after) {
  state.guard = guard({ calls: 10, paused: true });
  state.post.mockImplementation(async () => {
    state.guard = after;
    throw error;
  });
  renderMcp(<RunGuardControl runId={RUN} />);
  await screen.findByText("Paused");
  fireEvent.click(button("Resume run"));
  return screen.findByRole("alert");
}

describe("RunGuardControl when a write's outcome is not known", () => {
  it("a 502 gateway_unreachable on stop reads as unknown and shows the state read again", async () => {
    const alert = await stopFailsWith(
      DJANGO_502,
      guard({ stopped: true, stop_reason: "stopped_by_admin" }),
    );
    expect(alert).toHaveTextContent(
      "It is not known whether the run was stopped",
    );
    expect(alert).not.toHaveTextContent("was not stopped");
    expect(await screen.findByText("Stopped")).toBeInTheDocument();
    expect(state.get.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(state.post).toHaveBeenCalledTimes(1);
  });

  it("a 503 audit_unavailable on resume says the gateway resumed it but the record was not saved", async () => {
    const alert = await resumeFailsWith(AUDIT_503, guard({ calls: 0 }));
    expect(alert).toHaveTextContent(
      "The gateway resumed the run, but the record of the change could not be saved.",
    );
    expect(alert).not.toHaveTextContent("was not resumed");
    expect(await screen.findByText("Running")).toBeInTheDocument();
    expect(state.post).toHaveBeenCalledTimes(1);
  });

  it("a 503 run_guard_unavailable on stop reads as unknown", async () => {
    const alert = await stopFailsWith(GUARD_503, guard());
    expect(alert).toHaveTextContent(
      "It is not known whether the run was stopped",
    );
    expect(alert).not.toHaveTextContent("was not stopped");
  });

  it("a network error with no response on stop reads as unknown", async () => {
    const alert = await stopFailsWith(NETWORK, guard());
    expect(alert).toHaveTextContent(
      "It is not known whether the run was stopped",
    );
    expect(alert).not.toHaveTextContent("was not stopped");
    await waitFor(() =>
      expect(state.get.mock.calls.length).toBeGreaterThanOrEqual(2),
    );
  });

  it("a timeout on resume reads as unknown", async () => {
    const alert = await resumeFailsWith(
      TIMEOUT,
      guard({ calls: 10, paused: true }),
    );
    expect(alert).toHaveTextContent(
      "It is not known whether the run was resumed",
    );
    expect(alert).not.toHaveTextContent("was not resumed");
  });

  it("offers a refresh of the state that reads again and sends nothing", async () => {
    await stopFailsWith(DJANGO_502, guard());
    await waitFor(() => expect(state.get).toHaveBeenCalledTimes(2));
    state.guard = guard({ stopped: true, stop_reason: "late" });
    fireEvent.click(button("Refresh run state"));
    await waitFor(() => expect(state.get).toHaveBeenCalledTimes(3));
    expect(await screen.findByText("Stopped")).toBeInTheDocument();
    expect(state.post).toHaveBeenCalledTimes(1);
  });
});

describe("RunGuardControl when a write is definitely refused", () => {
  it.each([
    [
      400,
      {
        status: false,
        result: "Send no body or a JSON object with an optional reason.",
        code: "invalid_stop_reason",
      },
      "The run was not stopped. Send no body or a JSON object with an optional reason.",
    ],
    [
      403,
      {
        detail:
          "Only an organization Owner or Admin can change the gateway's configuration.",
      },
      "Only an organization Owner or Admin can change the gateway's configuration.",
    ],
    [
      404,
      {
        status: false,
        result: "Run not found in this organization.",
        code: "not_found",
      },
      "Run not found in this organization.",
    ],
    [
      400,
      {
        status: false,
        result: "The run was not stopped: the look-up took too long.",
        code: "query_timeout",
      },
      /^The run was not stopped: the look-up took too long\.$/,
    ],
    [409, {}, "The run was not stopped."],
  ])(
    "a %s on stop says the run was not changed",
    async (status, body, text) => {
      const alert = await stopFailsWith(
        refusal(status, body, "ERR_BAD_REQUEST"),
        guard(),
      );
      expect(alert).toHaveTextContent(text);
      expect(alert).not.toHaveTextContent("not known");
      expect(
        screen.queryByRole("button", { name: "Refresh run state" }),
      ).not.toBeInTheDocument();
    },
  );
});
