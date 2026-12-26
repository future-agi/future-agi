import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import { readInput } from "../detail/TestAgent";
import {
  TRACING,
  pendingTracingText,
  tracingStateOf,
} from "../lib/observeState";
// Answers recorded from a real server (see engineAnswers.test.jsx), and what
// it answered to test calls and to a change of the tracing setting.
import answers from "./fixtures/engineAnswers.json";
import calls from "./fixtures/engineCalls.json";
import { useTestRuns } from "../lib/testRuns";
import { fakeApi, realApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const person = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => person,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { live, updateFailed, firstDeployFailed, asleep } = answers;
const withTest = (needsToken = false) => ({
  ...live,
  test: { available: true, needsToken },
});

/** One call of the page's own client, answered with a recorded refusal. */
const refusing = (name, { status, error }) => ({
  [name]: vi.fn(
    realApi(() => [status, { error, code: error.code, message: error.message }])
      .api[name],
  ),
});

async function openPage(detail, tab, api = {}) {
  const client = fakeApi({
    get: vi.fn(async () => detail),
    health: vi.fn(async () => answers.health),
    ...api,
  });
  renderDeployments(<DeploymentDetailPage />, {
    api: client,
    route: `/dashboard/deployments/${detail.id}${tab ? `/${tab}` : ""}`,
  });
  await screen.findByTestId("deployment-live-status");
  return client;
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  person.role = "Owner";
  useTestRuns.setState(useTestRuns.getInitialState(), true);
});

/** A log endpoint that sends `lines`, then the server's `end`, or fails. */
const logsOf = ({ lines = [], end, failure }) =>
  vi.fn((id, { onEvent }) => ({
    close: vi.fn(),
    done: (async () => {
      await Promise.resolve();
      lines.forEach((json) => onEvent({ event: "log", json }));
      if (end) onEvent({ event: "end", json: { reason: end } });
      return failure ? { ok: false, ...failure } : { ended: true };
    })(),
  }));

describe("Logs", () => {
  it("follows what the live revision prints", async () => {
    const logs = logsOf({
      lines: [
        {
          at: "2026-12-23T13:12:40.000Z",
          line: "order looked up: 1042",
          revision: 1,
          source: "runtime",
        },
      ],
      end: "stopped",
    });
    await openPage(live, "logs", { logs });
    expect(await screen.findByText("order looked up: 1042")).toBeVisible();
    const [id, asked] = logs.mock.calls[0];
    expect(id).toBe(live.id);
    expect(asked).toMatchObject({ source: "runtime", tail: 200 });
  });

  it("opens the build log of any revision", async () => {
    const logs = logsOf({ end: "complete" });
    await openPage(updateFailed, "logs", { logs });
    await userEvent.click(screen.getByTestId("logs-build"));
    await waitFor(() =>
      expect(logs.mock.lastCall[1]).toMatchObject({
        source: "build",
        revision: 2,
      }),
    );
    await userEvent.click(screen.getByRole("combobox", { name: "Revision" }));
    await userEvent.click(screen.getByRole("option", { name: "Revision 1" }));
    await waitFor(() =>
      expect(logs.mock.lastCall[1]).toMatchObject({
        source: "build",
        revision: 1,
      }),
    );
  });

  it("starts with the build log while nothing has ever been live", async () => {
    const logs = logsOf({ end: "complete" });
    await openPage(firstDeployFailed, "logs", { logs });
    expect(await screen.findByTestId("build-log")).toBeInTheDocument();
    expect(logs.mock.calls[0][1]).toMatchObject({ source: "build" });
  });

  it("says a log could not be read, and why, instead of showing it as empty", async () => {
    const logs = logsOf({
      failure: { status: 404, code: "not_found", message: "Not found." },
    });
    await openPage(live, "logs", { logs });
    const viewer = await screen.findByTestId("runtime-log");
    await waitFor(() =>
      expect(viewer).toHaveTextContent("This log could not be read."),
    );
    expect(screen.getByTestId("runtime-log-status")).toHaveTextContent(
      "Not found.",
    );
  });

  it.each([
    ["asleep", asleep, "The agent is asleep."],
    ["not running", live, "Nothing is running"],
    [
      "paused",
      { ...live, suspended: { at: live.updatedAt } },
      "This deployment is paused, so there is no output to read.",
    ],
  ])("says why an agent that is %s has no output", async (_, detail, text) => {
    await openPage(detail, "logs", {
      logs: logsOf({ end: "nothing is running" }),
    });
    await waitFor(() =>
      expect(screen.getByTestId("runtime-log")).toHaveTextContent(text),
    );
  });
});

describe("Test", () => {
  const openTest = async (detail, invokeEndpoint) => {
    await openPage(detail, null, { invokeEndpoint });
    await userEvent.click(screen.getByTestId("deployment-test-endpoint-btn"));
    return within(await screen.findByRole("dialog"));
  };
  const run = (dialog) =>
    userEvent.click(dialog.getByRole("button", { name: "Run test" }));

  it("runs the chosen entry of the live revision with the input as JSON", async () => {
    const invokeEndpoint = vi.fn(async () => calls.succeeded);
    const dialog = await openTest(withTest(), invokeEndpoint);
    expect(dialog.queryByLabelText("Access token")).toBeNull();

    await userEvent.click(dialog.getByRole("combobox", { name: "Entry" }));
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["order", "batch"]);
    await userEvent.click(screen.getByRole("option", { name: "order" }));
    await userEvent.click(dialog.getByLabelText("Input"));
    await userEvent.paste('{"order": "1042"}');
    await run(dialog);

    expect(invokeEndpoint).toHaveBeenCalledWith(
      live.id,
      { entry: "order", input: { order: "1042" } },
      expect.anything(),
    );
    const result = await dialog.findByTestId("test-result");
    expect(result).toHaveTextContent("Succeeded");
    expect(result).toHaveTextContent(calls.succeeded.runId);
    expect(dialog.getByLabelText("Output")).toHaveTextContent("1042");
  });

  it("shows a run that failed as failed, with the agent's reason", async () => {
    const dialog = await openTest(
      withTest(),
      vi.fn(async () => calls.failed),
    );
    await run(dialog);
    const result = await dialog.findByTestId("test-result");
    expect(result).toHaveTextContent("Failed");
    expect(result).toHaveTextContent("input.order must be a string");
    expect(dialog.queryByLabelText("Output")).toBeNull();
  });

  it("asks for the access token when the server holds none, and sends it once", async () => {
    const invokeEndpoint = vi.fn(async () => calls.succeeded);
    const dialog = await openTest(withTest(true), invokeEndpoint);
    expect(dialog.getByRole("button", { name: "Run test" })).toBeDisabled();
    const field = dialog.getByLabelText("Access token");
    expect(field).toHaveAttribute("type", "password");
    await userEvent.type(field, "example-token");
    await run(dialog);
    expect(invokeEndpoint).toHaveBeenCalledWith(
      live.id,
      { entry: "order", input: {}, accessToken: "example-token" },
      expect.anything(),
    );
    // Nothing keeps it: the field is emptied, and a new dialog starts empty.
    await dialog.findByTestId("test-result");
    await waitFor(() => expect(field).toHaveValue(""));
    await userEvent.click(dialog.getByText("Close"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByTestId("deployment-test-endpoint-btn"));
    const again = within(await screen.findByRole("dialog"));
    expect(again.getByLabelText("Access token")).toHaveValue("");
    expect(
      JSON.stringify({ ...localStorage, ...sessionStorage }),
    ).not.toContain("example-token");
  });

  it("shows the token field and the server's reason when a call asks for one", async () => {
    const dialog = await openTest(
      withTest(false),
      refusing("invokeEndpoint", calls.tokenNeeded).invokeEndpoint,
    );
    expect(dialog.queryByLabelText("Access token")).toBeNull();
    await run(dialog);
    expect(await dialog.findByTestId("test-error")).toHaveTextContent(
      "Give the deployment's access token with the test",
    );
    expect(dialog.getByLabelText("Access token")).toBeInTheDocument();
  });

  it("reads what is typed as JSON only when it starts like JSON", () => {
    expect(readInput("  ")).toEqual({ value: {} });
    expect(readInput("Where is order 1042?")).toEqual({
      value: "Where is order 1042?",
    });
    expect(readInput("[1, 2]")).toEqual({ value: [1, 2] });
    expect(readInput('{"a": ').problem).toMatch(/^This is not valid JSON/);
    expect(readInput("[urgent] where is my order", true)).toEqual({
      value: "[urgent] where is my order",
    });
  });
});

describe("Tracing", () => {
  const change = (name) =>
    userEvent.click(screen.getByRole("checkbox", { name }));

  it("sends only what the server takes, and says from when the change counts", async () => {
    const client = await openPage(live, "settings", {
      updateTracing: vi.fn(async () => ({
        ...live,
        observe: calls.tracingOff,
      })),
    });
    const card = screen.getByTestId("tracing-card");
    expect(card).toHaveTextContent(
      "A change starts with the next revision you deploy.",
    );
    await change("Trace runs");
    await userEvent.click(screen.getByTestId("tracing-save"));
    expect(client.updateTracing).toHaveBeenCalledWith(live.id, {
      enabled: false,
      captureContent: false,
      expectedRevision: 1,
    });
  });

  it("does not store content because tracing was turned on", async () => {
    const client = await openPage(
      { ...live, liveRevision: 3, observe: calls.tracingOff },
      "settings",
      { updateTracing: vi.fn(async () => live) },
    );
    await change("Trace runs");
    await userEvent.click(screen.getByTestId("tracing-save"));
    expect(client.updateTracing).toHaveBeenCalledWith(live.id, {
      enabled: true,
      captureContent: false,
      expectedRevision: 3,
    });
  });

  it("does not call tracing off while the live revision still traces", () => {
    const changed = { ...live, liveRevision: 3, observe: calls.tracingOff };
    expect(calls.tracingOff.appliesFromRevision).toBe(4);
    expect(pendingTracingText(changed)).toMatch(/revision 4.*Revision 3/s);
    // Revision 4 came up: the change is the state now.
    const deployed = { ...changed, liveRevision: 4 };
    expect(tracingStateOf(deployed).state).toBe(TRACING.OFF);
    expect(pendingTracingText(deployed)).toBeNull();
  });

  it.each([
    ["off", null, "This server sends no traces to Observe"],
    ["pending", null, "is being linked to its own Observe project"],
    ["failing", { message: "The project was deleted." }, "The project was deleted."],
    ["linked", null, "every run sends a trace"],
  ])("says where the traces go when the link is %s", async (link, linkError, text) => {
    const projectId = link === "linked" ? "project-1" : null;
    const observe = { ...live.observe, link, linkError, projectId };
    await openPage({ ...live, observe }, "settings");
    expect(await screen.findByTestId("tracing-card")).toHaveTextContent(text);
  });

  const CONTENT = "Keep what was asked and answered in the traces";
  const ruled = (contentRule, observe = {}) => ({
    ...live,
    observe: { ...live.observe, ...observe, contentRule },
  });

  const ASK = "Whoever runs this server can change this for your workspace.";

  it("says that texts are kept out of the traces and whom to ask, and keeps the stored choice", async () => {
    const deployment = ruled({ content: false, masked: true, change: ASK });
    expect(deployment.observe.captureContent).toBe(true);
    const client = await openPage(deployment, "settings", {
      updateTracing: vi.fn(async () => deployment),
    });
    expect(screen.getByTestId("tracing-rule")).toHaveTextContent(
      `What was asked and answered is kept out of this workspace's traces, whatever you choose here. They show the steps, their names, times and token counts. ${ASK}`,
    );
    const content = screen.getByRole("checkbox", { name: CONTENT });
    expect(content).not.toBeChecked();
    expect(content).toBeDisabled();
    // Nothing was chosen, so there is nothing to save.
    expect(screen.getByTestId("tracing-save")).toBeDisabled();
    await change("Trace runs");
    await userEvent.click(screen.getByTestId("tracing-save"));
    expect(client.updateTracing).toHaveBeenCalledWith(live.id, {
      enabled: false,
      captureContent: false,
      expectedRevision: 1,
    });
  });

  it.each([
    [ASK, ASK],
    [
      "To change this for your workspace, contact Future AGI support.",
      "To change this for your workspace, contact Future AGI support.",
    ],
    // Words that are not for a customer are left out.
    ["Edit OMEGA_OBSERVE_TARGETS_FILE and restart the daemon.", ""],
  ])(
    "says that personal data in the traces is replaced, and whom to ask: %s",
    async (change, shown) => {
      const kinds = ["email", "phone", "card", "api-key"];
      await openPage(
        ruled({ content: true, masked: true, kinds, change }),
        "settings",
      );
      expect(screen.getByTestId("tracing-rule").textContent).toBe(
        `In traces, email addresses, phone numbers, card numbers and API keys are replaced before they are sent, for example with [email].${shown && ` ${shown}`}`,
      );
      expect(screen.getByRole("checkbox", { name: CONTENT })).toBeEnabled();
    },
  );

  it.each([
    [["card"], "In traces, card numbers are replaced", "with [card]."],
    [
      ["phone", "own"],
      "In traces, phone numbers and what this server's own rules find are replaced",
      "with [phone].",
    ],
    [["own"], "what this server's own rules find is replaced", "[masked]."],
    [undefined, "Personal data that the server finds in traces", "are sent."],
  ])("names only what is replaced: %s", async (kinds, begins, ends) => {
    await openPage(ruled({ content: true, masked: true, kinds }), "settings");
    const text = screen.getByTestId("tracing-rule").textContent;
    expect(text).toContain(begins);
    expect(text.endsWith(ends)).toBe(true);
  });

  it.each([
    [
      "the server leaves the texts as they are",
      { content: true, masked: false, change: null },
    ],
    ["nothing is sent anywhere", null],
    ["an older server does not say it", undefined],
  ])("names no rule when %s", async (_, contentRule) => {
    await openPage(ruled(contentRule), "settings");
    expect(screen.getByTestId("tracing-card")).toBeInTheDocument();
    expect(screen.queryByTestId("tracing-rule")).toBeNull();
    expect(screen.getByRole("checkbox", { name: CONTENT })).toBeChecked();
  });

  it("tells a member before the change that it is not theirs to make", async () => {
    person.role = "Member";
    await openPage(live, "settings");
    expect(screen.getByRole("checkbox", { name: "Trace runs" })).toBeDisabled();
    expect(screen.getByTestId("tracing-card")).toHaveTextContent(
      "Only owners and admins of the organization can change this.",
    );
  });

  it("shows the server's reason when a change is refused", async () => {
    await openPage(
      live,
      "settings",
      refusing("updateTracing", calls.tracingConflict),
    );
    await change("Keep what was asked and answered in the traces");
    await userEvent.click(screen.getByTestId("tracing-save"));
    expect(await screen.findByTestId("tracing-error")).toHaveTextContent(
      "Revision 3 is live, not 8",
    );
  });

  it.each([
    ["stopped", { stopped: { at: "2026-12-23T17:52:10.000Z" } }],
    ["paused", { suspended: { at: "2026-12-23T17:55:02.000Z" } }],
  ])("can be changed while the deployment is %s, as the server allows", async (_, held) => {
    const client = await openPage({ ...live, ...held }, "settings", {
      updateTracing: vi.fn(async () => live),
    });
    await change("Trace runs");
    await userEvent.click(screen.getByTestId("tracing-save"));
    expect(client.updateTracing).toHaveBeenCalledWith(live.id, {
      enabled: false,
      captureContent: false,
      expectedRevision: 1,
    });
  });

  it("cannot be changed while nothing is live, and says so", async () => {
    await openPage(firstDeployFailed, "settings");
    expect(screen.getByTestId("tracing-card")).toHaveTextContent(
      "Tracing can be changed once a revision is live.",
    );
    expect(screen.getByRole("checkbox", { name: "Trace runs" })).toBeDisabled();
  });

  it("offers nothing on a server that does not trace deployments", async () => {
    const { observe, ...older } = live;
    expect(observe).toBeDefined();
    await openPage(older, "runs");
    expect(screen.getByTestId("deployment-traces-pane")).toHaveTextContent(
      "This server does not trace deployments.",
    );
    expect(screen.queryByTestId("tracing-card")).toBeNull();
  });
});

describe("Settings", () => {
  it("lists the variables the live revision runs with", async () => {
    await openPage(live, "settings");
    expect(screen.queryByTestId("env-empty-state")).toBeNull();
    expect(screen.getByTestId("deployment-env-pane")).toHaveTextContent(
      "STORE_REGION",
    );
  });
});
