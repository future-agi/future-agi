import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import RunGuardControl from "./RunGuardControl";
import { RUN_GUARD_QUERY_KEY } from "./runGuard";

// A read of the run's guard that started before a Stop or Resume was
// confirmed may carry the state from before the change. When it answers
// after the confirmation it must not replace the confirmed state: the
// control ignores it and reads the state again.

const state = vi.hoisted(() => ({
  level: 8,
  get: vi.fn(),
  post: vi.fn(),
  server: null,
  held: [],
  hold: false,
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

const RUNNING = guard();
const STOPPED = guard({ stopped: true, stop_reason: "stopped_by_admin" });

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

// The gateway's guard: a read answers with the state at the moment it is
// served. A held read keeps that answer and delivers it when released.
function serveGuard() {
  state.get.mockImplementation(async (url) => {
    if (url !== GUARD_URL) throw new Error(`unexpected GET ${url}`);
    const body = { data: { status: true, result: state.server } };
    if (!state.hold) return body;
    state.hold = false;
    const gate = deferred();
    state.held.push(() => gate.resolve(body));
    return gate.promise;
  });
}

const guardReads = () =>
  state.get.mock.calls.filter(([url]) => url === GUARD_URL).length;

const button = (name) => screen.getByRole("button", { name });

async function confirmStop() {
  fireEvent.click(button("Stop run"));
  const dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
  fireEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
}

const releaseHeld = async () => {
  await act(async () => {
    state.held.splice(0).forEach((release) => release());
    await new Promise((done) => setTimeout(done, 0));
  });
};

beforeEach(() => {
  state.level = 8;
  state.get.mockReset();
  state.post.mockReset();
  state.held = [];
  state.hold = false;
  serveGuard();
});

describe("RunGuardControl with a read older than the change", () => {
  it("a read started before Stop that answers after it leaves Stopped shown", async () => {
    state.server = RUNNING;
    const { client } = renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    state.hold = true;
    act(() => {
      client.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY, RUN] });
    });
    await waitFor(() => expect(state.held).toHaveLength(1));
    state.post.mockImplementation(async () => {
      state.server = STOPPED;
      return { data: { status: true, result: STOPPED } };
    });
    await confirmStop();
    expect(await screen.findByRole("status")).toHaveTextContent("Run stopped.");
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    await releaseHeld();
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(screen.queryByText("Running")).not.toBeInTheDocument();
    expect(screen.getByText("Reason: stopped_by_admin")).toBeInTheDocument();
  });

  it("a read started while Stop is in flight that answers after it leaves Stopped shown and reads again", async () => {
    state.server = RUNNING;
    const { client } = renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Running");
    const answer = deferred();
    state.post.mockReturnValue(answer.promise);
    await confirmStop();
    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    state.hold = true;
    act(() => {
      client.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY, RUN] });
    });
    await waitFor(() => expect(state.held).toHaveLength(1));
    const readsBefore = guardReads();
    await act(async () => {
      state.server = STOPPED;
      answer.resolve({ data: { status: true, result: STOPPED } });
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Run stopped.");
    await releaseHeld();
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(screen.queryByText("Running")).not.toBeInTheDocument();
    await waitFor(() => expect(guardReads()).toBe(readsBefore + 1));
    expect(screen.getByText("Stopped")).toBeInTheDocument();
  });

  it("a read started before Resume that answers after it leaves Running shown", async () => {
    state.server = STOPPED;
    const { client } = renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Stopped");
    state.hold = true;
    act(() => {
      client.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY, RUN] });
    });
    await waitFor(() => expect(state.held).toHaveLength(1));
    const resumed = guard({ calls: 0 });
    state.post.mockImplementation(async () => {
      state.server = resumed;
      return { data: { status: true, result: resumed } };
    });
    fireEvent.click(button("Resume run"));
    expect(await screen.findByRole("status")).toHaveTextContent("Run resumed.");
    expect(screen.getByText("Running")).toBeInTheDocument();
    await releaseHeld();
    expect(screen.getByText("Running")).toBeInTheDocument();
    expect(screen.queryByText("Stopped")).not.toBeInTheDocument();
    expect(screen.getByText("0 of 10 tool calls used")).toBeInTheDocument();
  });

  it("a read started while Resume is in flight that answers after it leaves Running shown", async () => {
    state.server = STOPPED;
    const { client } = renderMcp(<RunGuardControl runId={RUN} />);
    await screen.findByText("Stopped");
    const answer = deferred();
    state.post.mockReturnValue(answer.promise);
    fireEvent.click(button("Resume run"));
    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    state.hold = true;
    act(() => {
      client.invalidateQueries({ queryKey: [RUN_GUARD_QUERY_KEY, RUN] });
    });
    await waitFor(() => expect(state.held).toHaveLength(1));
    const resumed = guard({ calls: 0 });
    await act(async () => {
      state.server = resumed;
      answer.resolve({ data: { status: true, result: resumed } });
    });
    expect(await screen.findByRole("status")).toHaveTextContent("Run resumed.");
    await releaseHeld();
    expect(screen.getByText("Running")).toBeInTheDocument();
    expect(screen.queryByText("Stopped")).not.toBeInTheDocument();
    expect(screen.getByText("0 of 10 tool calls used")).toBeInTheDocument();
  });

  it("a refused write sent while the first read is still in flight reads the state again", async () => {
    state.server = STOPPED;
    state.hold = true;
    renderMcp(<RunGuardControl runId={RUN} />);
    await waitFor(() => expect(state.held).toHaveLength(1));
    state.post.mockRejectedValue({
      status: false,
      result: "Run not found in this organization.",
      statusCode: 404,
      transportCode: "ERR_BAD_REQUEST",
      responseHeaders: {},
    });
    fireEvent.click(button("Resume run"));
    await waitFor(() => expect(state.post).toHaveBeenCalledTimes(1));
    await releaseHeld();
    expect(await screen.findByText("Stopped")).toBeInTheDocument();
    expect(guardReads()).toBe(2);
  });
});
