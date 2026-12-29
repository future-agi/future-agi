import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import RunGuardControl from "./RunGuardControl";
import { RUN_GUARD_ADMIN_ONLY } from "./runGuard";

// A run's guard on MCP > Tool calls (Gateway fix 1, item f): its state
// (Running, Paused with calls of max, Stopped with the reason) and Stop and
// Resume through the Django run endpoints, for an Owner or Admin only.

const state = vi.hoisted(() => ({ level: 8, get: vi.fn(), post: vi.fn() }));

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
const STOP_URL = `/agentcc/mcp/runs/${RUN}/stop/`;
const RESUME_URL = `/agentcc/mcp/runs/${RUN}/resume/`;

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

const httpError = (status, data = {}) => {
  const error = new Error(`Request failed with status code ${status}`);
  error.response = { status, data };
  return error;
};

function routeGuard(body) {
  state.get.mockImplementation(async (url) => {
    if (url === GUARD_URL) {
      if (body instanceof Error) throw body;
      return { data: { status: true, result: body } };
    }
    throw new Error(`unexpected GET ${url}`);
  });
}

const button = (name) => screen.getByRole("button", { name });

beforeEach(() => {
  state.level = 8;
  state.get.mockReset();
  state.post.mockReset();
});

describe("RunGuardControl state", () => {
  it("reads the guard and shows a running run with calls of max", async () => {
    routeGuard(guard());
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByText("Running")).toBeInTheDocument();
    expect(screen.getByText("3 of 10 tool calls used")).toBeInTheDocument();
    expect(state.get).toHaveBeenCalledWith(GUARD_URL, expect.anything());
  });

  it("shows a paused run with the calls its envelope allows", async () => {
    routeGuard(guard({ calls: 10, paused: true }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.getByText("10 of 10 tool calls used")).toBeInTheDocument();
  });

  it("shows a stopped run with its reason", async () => {
    routeGuard(guard({ stopped: true, stop_reason: "stopped_by_admin" }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByText("Stopped")).toBeInTheDocument();
    expect(screen.getByText("Reason: stopped_by_admin")).toBeInTheDocument();
  });

  it("says when the run has no call limit", async () => {
    routeGuard(guard({ max_calls: null, calls: 4 }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByText("Running")).toBeInTheDocument();
    expect(
      screen.getByText("4 tool calls, no envelope limit"),
    ).toBeInTheDocument();
  });

  it("says another organization's or an unknown run was not found", async () => {
    routeGuard(httpError(404, { detail: "Not found." }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No call of run run-7 is stored.",
    );
  });

  it("says what the API says of a run that is not stored", async () => {
    const result = "No tool call of this run is stored. Request logs are off.";
    routeGuard(httpError(404, { status: false, code: "not_found", result }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect((await screen.findByRole("alert")).textContent).toContain(result);
    expect(screen.queryByText(/last (7|seven) days/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Stop run" })).toBeNull();
  });

  it("offers each budget scope of a run that has several", async () => {
    const states = { "scope-a": false, [RUN]: false };
    const name = (url) => /runs\/~(.+)\/[a-z]+\/$/.exec(url)?.[1];
    const answer = (url) => ({
      data: { status: true, result: guard({ stopped: states[name(url)] }) },
    });
    state.get.mockImplementation(async (url) => {
      if (url === GUARD_URL)
        throw httpError(409, {
          status: false,
          code: "run_scope_ambiguous",
          result: "The calls of this run have more than one budget scope.",
          details: { budget_scopes: Object.keys(states) },
        });
      return answer(url);
    });
    state.post.mockImplementation(async (url) => {
      states[name(url)] = url.endsWith("/stop/");
      return answer(url);
    });
    renderMcp(<RunGuardControl runId={RUN} />);
    const scoped = await screen.findByRole("region", {
      name: "Run guard: Budget scope scope-a",
    });
    const own = screen.getByRole("region", {
      name: "Run guard: Calls without a budget scope",
    });
    expect(await within(scoped).findByText("Running")).toBeInTheDocument();
    expect(await within(own).findByText("Running")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    // One for the whole run, and one for each budget scope.
    expect(screen.getAllByRole("button", { name: "Stop run" })).toHaveLength(3);

    fireEvent.click(within(scoped).getByRole("button", { name: "Stop run" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Every call with the budget scope scope-a is refused with agent_run_stopped until an Owner or Admin resumes it. This holds for other runs with that scope too.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    expect(await within(scoped).findByText("Stopped")).toBeInTheDocument();
    expect(
      within(scoped).getByText(
        "Stopped. Every call with the budget scope scope-a is refused until it is resumed. The run's other calls go on.",
      ),
    ).toBeInTheDocument();
    expect(state.post.mock.calls.map(([url]) => url)).toEqual([
      "/agentcc/mcp/runs/~scope-a/stop/",
    ]);
    expect(within(own).getByText("Running")).toBeInTheDocument();
    fireEvent.click(
      within(scoped).getByRole("button", { name: "Resume run", hidden: true }),
    );
    expect(await within(scoped).findByText("Running")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(within(own).getByRole("button", { name: "Stop run" }));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Stop run",
      }),
    );
    expect(await within(own).findByText("Stopped")).toBeInTheDocument();
    expect(
      within(own).getByText(
        "Stopped. Calls with this run ID and no budget scope are refused until it is resumed. Calls with a budget scope go on: stop that scope by itself.",
      ),
    ).toBeInTheDocument();
  });

  const wholeRun = async (scopes, reach) => {
    const stopped = new Set();
    const name = (url) => /runs\/~(.+)\/[a-z]+\/$/.exec(url)?.[1];
    state.get.mockImplementation(async (url) => {
      if (url === GUARD_URL)
        throw httpError(409, {
          code: "run_scope_ambiguous",
          result: "The calls of this run have more than one budget scope.",
          details: { budget_scopes: scopes },
        });
      return {
        data: {
          status: true,
          result: guard({ stopped: stopped.has(name(url)) }),
        },
      };
    });
    state.post.mockImplementation(async () => {
      reach.stopped_scopes.forEach((scope) => stopped.add(scope));
      const result = guard({ stopped: !reach.scopes_left.length, ...reach });
      return { data: { status: true, result } };
    });
    renderMcp(<RunGuardControl runId={RUN} />);
    const run = await screen.findByRole("region", { name: "Run guard" });
    await screen.findAllByText("Running");
    fireEvent.click(
      within(run).getAllByRole("button", { name: "Stop run" })[0],
    );
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Stop run",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.post.mock.calls.map(([url]) => url)).toEqual([STOP_URL]);
  };

  it("stops every budget scope of a run at once", async () => {
    await wholeRun(["scope-a", RUN], {
      stopped_scopes: ["scope-a", RUN],
      scopes_left: [],
    });
    expect(await screen.findAllByText("Stopped")).toHaveLength(2);
    expect(screen.getByRole("status")).toHaveTextContent(
      `Run stopped. Its model calls and tool calls are refused in each of its budget scopes until that scope is resumed: scope-a, ${RUN}.`,
    );
  });

  it("names the budget scopes that a stop did not reach", async () => {
    await wholeRun(["scope-a", RUN], {
      stopped_scopes: [RUN],
      scopes_left: ["scope-a"],
    });
    expect(await screen.findAllByText("Stopped")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent(
      `The run is not stopped as a whole. Stopped: ${RUN}. Not stopped: scope-a. These calls go on: stop the run again.`,
    );
  });

  it("shows twenty budget scopes until more are asked for", async () => {
    const scopes = Array.from({ length: 23 }, (_, i) => `scope-${i}`);
    await wholeRun(scopes, { stopped_scopes: scopes, scopes_left: [] });
    const shown = () =>
      screen.getAllByRole("region", { name: /^Run guard: Budget scope/ });
    expect(shown()).toHaveLength(20);
    expect(screen.getByRole("status")).toHaveTextContent(
      `resumed: ${scopes.slice(0, 10).join(", ")} and 13 more.`,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Show 3 more budget scopes" }),
    );
    expect(shown()).toHaveLength(23);
  });

  it("keeps a failed read out of the general error message", async () => {
    routeGuard(
      httpError(503, { code: "run_guard_unavailable", message: "No." }),
    );
    const { client } = renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("No.");
    expect(
      client
        .getQueryCache()
        .getAll()
        .map((query) => query.meta),
    ).toEqual([{ errorHandled: true }]);
  });

  it("says plainly that a gateway without Redis cannot stop a run", async () => {
    const message = "This gateway cannot stop or resume a run right now.";
    routeGuard(httpError(503, { code: "run_guard_unavailable", message }));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says when the gateway does not answer the read", async () => {
    routeGuard(httpError(502, {}));
    renderMcp(<RunGuardControl runId={RUN} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The gateway did not answer, so the run's guard state is not known. Try again.",
    );
  });
});

describe("RunGuardControl for an Owner or Admin", () => {
  it("resumes a paused run through the resume endpoint", async () => {
    routeGuard(guard({ calls: 10, paused: true }));
    state.post.mockResolvedValue({
      data: { status: true, result: guard({ calls: 0, paused: false }) },
    });
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Paused");
    expect(button("Stop run")).toBeEnabled();
    fireEvent.click(button("Resume run"));
    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    expect(state.post).toHaveBeenCalledWith(RESUME_URL);
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Run resumed. It has a fresh allowance of 10 tool calls.",
    );
    expect(screen.getByText("Running")).toBeInTheDocument();
    expect(screen.getByText("0 of 10 tool calls used")).toBeInTheDocument();
  });

  it("asks before it stops a run and sends no reason by default", async () => {
    routeGuard(guard());
    state.post.mockResolvedValue({
      data: {
        status: true,
        result: guard({ stopped: true, stop_reason: "stopped_by_admin" }),
      },
    });
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    expect(button("Resume run")).toBeDisabled();
    fireEvent.click(button("Stop run"));
    const dialog = await screen.findByRole("dialog", {
      name: "Stop this run?",
    });
    expect(state.post).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent(
      "If they have a budget scope, every other run with that scope is stopped too.",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    expect(state.post).toHaveBeenCalledWith(STOP_URL, {});
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Run stopped. Its model calls and tool calls are refused until it is resumed. A call that sends another budget scope goes on.",
    );
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(screen.getByText("Reason: stopped_by_admin")).toBeInTheDocument();
  });

  it("sends a typed reason and refuses one the gateway would reject", async () => {
    routeGuard(guard());
    state.post.mockResolvedValue({
      data: {
        status: true,
        result: guard({ stopped: true, stop_reason: "loop:detected" }),
      },
    });
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    fireEvent.click(button("Stop run"));
    const dialog = await screen.findByRole("dialog", {
      name: "Stop this run?",
    });
    const reason = within(dialog).getByRole("textbox", {
      name: "Reason (optional)",
    });
    fireEvent.change(reason, { target: { value: "looping agent!" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    expect(
      within(dialog).getByText(
        "Use up to 64 letters, digits and _ . : - with no spaces.",
      ),
    ).toBeInTheDocument();
    expect(state.post).not.toHaveBeenCalled();
    fireEvent.change(reason, { target: { value: "loop:detected" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith(STOP_URL, {
        reason: "loop:detected",
      }),
    );
  });

  it("cancelling the confirmation stops nothing", async () => {
    routeGuard(guard());
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    fireEvent.click(button("Stop run"));
    const dialog = await screen.findByRole("dialog", {
      name: "Stop this run?",
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Stop this run?" }),
      ).not.toBeInTheDocument(),
    );
    expect(state.post).not.toHaveBeenCalled();
  });

  it("an Owner resumes a stopped run", async () => {
    state.level = 15;
    routeGuard(guard({ stopped: true, stop_reason: "stopped_by_admin" }));
    state.post.mockResolvedValue({ data: { status: true, result: guard() } });
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Stopped");
    expect(button("Stop run")).toBeDisabled();
    fireEvent.click(button("Resume run"));
    await waitFor(() => expect(state.post).toHaveBeenCalledWith(RESUME_URL));
    expect(await screen.findByText("Running")).toBeInTheDocument();
  });

  it.each([
    [
      403,
      {
        detail:
          "Only an organization Owner or Admin can change the gateway's configuration.",
      },
      "Only an organization Owner or Admin can change the gateway's configuration.",
    ],
    [
      403,
      {},
      "Only an Owner or Admin can stop or resume a run. Ask an Owner or Admin of this organization.",
    ],
    [404, { detail: "Not found." }, "No call of run run-7 is stored."],
    [
      502,
      {
        status: false,
        result: "Gateway request failed. (upstream_5xx)",
      },
      "It is not known whether the run was resumed: no answer arrived. Check its state below before trying again.",
    ],
    [
      502,
      {},
      "It is not known whether the run was resumed: no answer arrived. Check its state below before trying again.",
    ],
  ])("a %s on resume reads as text", async (status, data, text) => {
    routeGuard(guard({ calls: 10, paused: true }));
    state.post.mockRejectedValue(httpError(status, data));
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Paused");
    fireEvent.click(button("Resume run"));
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByText("Paused")).toBeInTheDocument();
  });

  it("a stop with no answer says its outcome is not known", async () => {
    routeGuard(guard());
    state.post.mockRejectedValue(httpError(502, {}));
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    fireEvent.click(button("Stop run"));
    const dialog = await screen.findByRole("dialog", {
      name: "Stop this run?",
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "It is not known whether the run was stopped: no answer arrived. Check its state below before trying again.",
    );
    expect(screen.getByText("Running")).toBeInTheDocument();
  });
});

describe("RunGuardControl for a Member", () => {
  it("shows the actions disabled with a visible line saying why", async () => {
    state.level = 3;
    routeGuard(guard({ calls: 10, paused: true }));
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Paused");
    expect(button("Resume run")).toBeDisabled();
    expect(button("Stop run")).toBeDisabled();
    expect(screen.getByText(RUN_GUARD_ADMIN_ONLY)).toBeVisible();
    expect(RUN_GUARD_ADMIN_ONLY).toBe(
      "Only an Owner or Admin can stop or resume a run. Ask an Owner or Admin of this organization.",
    );
    fireEvent.click(button("Resume run"));
    fireEvent.click(button("Stop run"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(state.post).not.toHaveBeenCalled();
  });

  it("a Viewer or an unloaded role sees the same", async () => {
    state.level = null;
    routeGuard(guard({ stopped: true, stop_reason: "stopped_by_admin" }));
    renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Stopped");
    expect(button("Resume run")).toBeDisabled();
    expect(screen.getByText(RUN_GUARD_ADMIN_ONLY)).toBeInTheDocument();
  });
});
