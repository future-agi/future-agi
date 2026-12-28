// A test that outlasts its call: the page keeps it, asks for it by its id
// until it has ended, and never starts a second run by itself or by a slip.
import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetAllStores } from "src/utils/zustand";

import DeploymentDetailPage from "../DeploymentDetailPage";
import { useTestRuns } from "../lib/testRuns";
// What a real server answered; the later answers have the same shape.
import answers from "./fixtures/engineAnswers.json";
import calls from "./fixtures/engineCalls.json";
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

const { live } = answers;
const { runId } = calls.running;
const RUNNING = { ...calls.running, ms: 20_012 };
const STORED = "omega-deployment-tests";
const withTest = (test) => ({
  ...live,
  test: { available: true, needsToken: false, followsRuns: true, ...test },
});
/** One call of the page's own client, answered with `status` and `body`. */
const answering =
  (name, status, body) =>
  (...args) =>
    realApi(() => [status, body]).api[name](...args);
const gatewayTimeout = (name) =>
  answering(name, 504, { error: "omega_remote_timeout" });
const refusal = (name, status, code, message) =>
  answering(name, status, { error: { code, message }, code, message });

let user;
async function openPage(detail, api) {
  const view = renderDeployments(<DeploymentDetailPage />, {
    api: fakeApi({
      get: vi.fn(async () => detail),
      health: vi.fn(async () => answers.health),
      ...api,
    }),
    route: `/dashboard/deployments/${detail.id}`,
  });
  await screen.findByTestId("deployment-live-status");
  return view;
}
const openTest = async () => {
  await user.click(screen.getByTestId("deployment-test-endpoint-btn"));
  return within(await screen.findByRole("dialog"));
};
const closeTest = async () => {
  const dialog = within(screen.getByRole("dialog"));
  await user.click(dialog.getByText("Close"));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
};
const runButton = (dialog) => dialog.getByTestId("deployment-invoke-submit");
const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
/** The same tab after a reload: only what the session storage kept. */
const reload = async (view) => {
  const kept = sessionStorage.getItem(STORED);
  view.unmount();
  useTestRuns.setState(useTestRuns.getInitialState(), true);
  sessionStorage.setItem(STORED, kept);
  await useTestRuns.persist.rehydrate();
  return kept;
};

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  Object.assign(session, { state: "ready", code: null, message: null });
  person.role = "Owner";
  resetAllStores();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("One test, one run", () => {
  it("starts one run for two clicks at the same moment", async () => {
    const invokeEndpoint = vi.fn(() => new Promise(() => {}));
    await openPage(withTest(), { invokeEndpoint });
    const button = runButton(await openTest());
    act(() => {
      button.click();
      button.click();
    });
    expect(invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("keeps a test that has no answer yet when the window is closed", async () => {
    const invokeEndpoint = vi.fn(() => new Promise(() => {}));
    await openPage(withTest(), { invokeEndpoint });
    await user.click(runButton(await openTest()));
    await closeTest();
    expect(
      screen.getByTestId("deployment-test-endpoint-btn"),
    ).toHaveTextContent("Test running");
    const again = await openTest();
    expect(runButton(again)).toBeDisabled();
    expect(again.getByTestId("test-open")).toHaveTextContent(
      "The test is running.",
    );
    expect(invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("lets a refused test be started again: nothing ran", async () => {
    const invokeEndpoint = vi
      .fn(async () => calls.succeeded)
      .mockImplementationOnce(
        refusal(
          "invokeEndpoint",
          409,
          "deployment_busy",
          "A change is running.",
        ),
      );
    await openPage(withTest(), { invokeEndpoint });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    expect(await dialog.findByTestId("test-error")).toHaveTextContent(
      "A change is running.",
    );
    await user.click(runButton(dialog));
    expect(await dialog.findByTestId("test-result")).toHaveTextContent(
      "Succeeded",
    );
  });

  it("says that an agent that did not wake was not asked", async () => {
    const message = "The agent was asleep and did not start within 20 seconds.";
    await openPage(withTest(), {
      invokeEndpoint: vi.fn(async () => ({
        status: "timeout",
        ms: 20_000,
        runId: null,
        output: null,
        error: { code: "agent_not_awake", message },
      })),
    });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    expect(await dialog.findByTestId("test-result")).toHaveTextContent(message);
    expect(runButton(dialog)).toBeEnabled();
  });
});

describe("A test that goes on after its call", () => {
  it("is asked for by its id until it has ended", async () => {
    const invokeEndpoint = vi.fn(async () => RUNNING);
    const testRun = vi
      .fn()
      .mockResolvedValueOnce({ ...RUNNING, ms: 31 })
      // The agent, then the server, cannot be reached: no word about the run.
      .mockResolvedValueOnce({
        ...RUNNING,
        status: "unreachable",
        error: { code: "agent_unreachable", message: "The agent is busy." },
      })
      .mockImplementationOnce(gatewayTimeout("testRun"))
      .mockResolvedValue({ ...calls.succeeded, runId, ms: 28 });
    await openPage(withTest(), { invokeEndpoint, testRun });
    let dialog = await openTest();
    await user.click(runButton(dialog));

    const open = await dialog.findByTestId("test-open");
    expect(open).toHaveTextContent("Still running");
    expect(open).toHaveTextContent(runId);
    expect(runButton(dialog)).toBeDisabled();
    expect(testRun).not.toHaveBeenCalled();

    await pass(2_100);
    expect(testRun).toHaveBeenCalledTimes(1);
    expect(testRun).toHaveBeenLastCalledWith(live.id, { runId });

    // Closed and opened again: the same run, and still no second one.
    await closeTest();
    dialog = await openTest();
    expect(dialog.getByTestId("test-open")).toHaveTextContent(runId);
    expect(runButton(dialog)).toBeDisabled();

    await pass(5_100);
    expect(dialog.getByTestId("test-open")).toHaveTextContent(
      "The agent is busy.",
    );
    // No word from the agent: neither an end nor a run that surely goes on.
    expect(dialog.getByTestId("test-open")).toHaveTextContent(
      "The test may still be running",
    );
    expect(dialog.getByTestId("test-open")).not.toHaveTextContent(
      "Still running",
    );
    await pass(5_100);
    expect(testRun).toHaveBeenCalledTimes(3);
    expect(dialog.getByTestId("test-open")).toHaveTextContent(
      "This page asks again.",
    );
    expect(dialog.getByTestId("test-open")).not.toHaveTextContent("Try again");
    expect(runButton(dialog)).toBeDisabled();

    await pass(5_100);
    const result = await dialog.findByTestId("test-result");
    expect(result).toHaveTextContent("Succeeded");
    expect(result).toHaveTextContent(runId);
    // 28 ms is how long the question took, not the run.
    expect(result).not.toHaveTextContent("28 ms");
    expect(dialog.queryByTestId("test-open")).toBeNull();
    expect(runButton(dialog)).toBeEnabled();
    expect(sessionStorage.getItem(STORED)).not.toContain(runId);

    await pass(30_000);
    expect(testRun).toHaveBeenCalledTimes(4);
    expect(invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("is found again after a reload, from its id alone", async () => {
    const testRun = vi.fn(async () => RUNNING);
    const api = { invokeEndpoint: vi.fn(async () => RUNNING), testRun };
    const view = await openPage(withTest(), api);
    const dialog = await openTest();
    await user.click(dialog.getByLabelText("Input"));
    await user.paste("a private question");
    await user.click(runButton(dialog));
    await dialog.findByTestId("test-open");

    const kept = await reload(view);
    expect(kept).toContain(runId);
    expect(kept).not.toContain("a private question");
    testRun.mockClear();
    await openPage(withTest(), api);
    const panel = within(screen.getByTestId("deployment-test-endpoint-panel"));
    expect(panel.getByTestId("test-open")).toHaveTextContent(runId);
    expect(runButton(panel)).toBeDisabled();
    await pass(2_100);
    expect(testRun).toHaveBeenCalledWith(live.id, { runId });
    expect(api.invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("may still be running when the page was loaded again before its answer", async () => {
    const view = await openPage(withTest(), {
      invokeEndpoint: vi.fn(() => new Promise(() => {})),
    });
    await user.click(runButton(await openTest()));
    await reload(view);
    await openPage(withTest(), {});
    const panel = within(screen.getByTestId("deployment-test-endpoint-panel"));
    expect(panel.getByTestId("test-open")).toHaveTextContent(
      "The test may still be running",
    );
    expect(runButton(panel)).toBeDisabled();
  });

  it("is asked with the token it was started with, which is stored nowhere", async () => {
    const testRun = vi.fn(async () => RUNNING);
    const api = { invokeEndpoint: vi.fn(async () => RUNNING), testRun };
    const detail = withTest({ needsToken: true });
    const view = await openPage(detail, api);
    const dialog = await openTest();
    await user.type(dialog.getByLabelText("Access token"), "example-token");
    await user.click(runButton(dialog));
    await dialog.findByTestId("test-open");
    await waitFor(() =>
      expect(dialog.getByLabelText("Access token")).toHaveValue(""),
    );
    await pass(2_100);
    const question = { runId, accessToken: "example-token" };
    expect(testRun).toHaveBeenLastCalledWith(live.id, question);
    expect(
      JSON.stringify([
        { ...localStorage, ...sessionStorage },
        useTestRuns.getState(),
      ]),
    ).not.toContain("example-token");

    // After a reload nothing holds it, so the page asks for it again.
    await reload(view);
    testRun.mockClear();
    await openPage(detail, api);
    const open = within(screen.getByTestId("test-open"));
    await pass(10_000);
    expect(testRun).not.toHaveBeenCalled();
    await user.type(open.getByLabelText("Access token"), "example-token");
    await user.click(open.getByRole("button", { name: "Watch" }));
    await pass(2_100);
    expect(testRun).toHaveBeenLastCalledWith(live.id, question);
  });

  it("is no longer followed when the agent does not know it any more", async () => {
    await openPage(withTest(), {
      invokeEndpoint: vi.fn(async () => RUNNING),
      testRun: vi.fn(refusal("testRun", 404, "run_not_found", "No such run.")),
    });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    await dialog.findByTestId("test-open");
    await pass(2_100);
    expect(await dialog.findByTestId("test-result")).toHaveTextContent(
      "Result not known",
    );
    expect(runButton(dialog)).toBeEnabled();
  });

  it("can be let go, so that one that never ends does not block the next", async () => {
    const testRun = vi.fn(async () => ({ ...RUNNING, status: "waiting" }));
    await openPage(withTest(), {
      invokeEndpoint: vi.fn(async () => RUNNING),
      testRun,
    });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    await dialog.findByTestId("test-open");
    await pass(2_100);
    expect(dialog.getByTestId("test-open")).toHaveTextContent(
      "Waiting for an answer",
    );
    await user.click(
      dialog.getByRole("button", { name: "Allow another test" }),
    );
    expect(runButton(dialog)).toBeEnabled();
    testRun.mockClear();
    await pass(20_000);
    expect(testRun).not.toHaveBeenCalled();
  });

  it("is forgotten at sign-out, also when its answer comes later", async () => {
    let answer;
    const invokeEndpoint = vi.fn(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const view = await openPage(withTest(), { invokeEndpoint });
    await user.click(runButton(await openTest()));
    view.unmount();
    resetAllStores();
    await act(async () => answer(RUNNING));
    expect(useTestRuns.getState().tests).toEqual({});
    expect(sessionStorage.getItem(STORED) ?? "").not.toContain(runId);
  });
});

describe("A server that cannot tell how the test stands", () => {
  it.each([
    ["timeout", "agent_timeout", "The agent gave no answer within 20 seconds."],
    ["unreachable", "agent_unreachable", "The connection broke off."],
  ])(
    "keeps the button off after a %s without a run id",
    async (status, code, message) => {
      const view = await openPage(withTest(), {
        invokeEndpoint: vi.fn(async () => ({
          status,
          runId: null,
          output: null,
          error: { code, message },
          ms: 20_004,
        })),
      });
      const dialog = await openTest();
      await user.click(runButton(dialog));
      const open = await dialog.findByTestId("test-open");
      expect(open).toHaveTextContent("The test may still be running");
      expect(open).toHaveTextContent(message);
      expect(runButton(dialog)).toBeDisabled();

      await reload(view);
      await openPage(withTest(), {});
      const panel = within(
        screen.getByTestId("deployment-test-endpoint-panel"),
      );
      expect(runButton(panel)).toBeDisabled();
    },
  );

  it("does not invite to press again when no answer arrives", async () => {
    const invokeEndpoint = vi.fn(gatewayTimeout("invokeEndpoint"));
    await openPage(withTest({ followsRuns: undefined }), { invokeEndpoint });
    let dialog = await openTest();
    await user.click(runButton(dialog));
    let open = await dialog.findByTestId("test-open");
    expect(open).toHaveTextContent("The test may still be running");
    expect(open).toHaveTextContent("a second test does the work again");
    expect(dialog.queryByText(/try again/i)).toBeNull();
    expect(runButton(dialog)).toBeDisabled();

    await closeTest();
    dialog = await openTest();
    expect(runButton(dialog)).toBeDisabled();
    open = within(dialog.getByTestId("test-open"));
    await user.click(open.getByRole("button", { name: "Allow another test" }));
    expect(runButton(dialog)).toBeEnabled();
    expect(invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("shows the id of a run it cannot follow, and does not ask", async () => {
    const testRun = vi.fn();
    await openPage(withTest({ followsRuns: undefined }), {
      invokeEndpoint: vi.fn(async () => calls.running),
      testRun,
    });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    const open = await dialog.findByTestId("test-open");
    expect(open).toHaveTextContent("Still running");
    expect(open).toHaveTextContent(runId);
    // This server sends no traces, so only the log has it.
    expect(live.observe.link).toBe("off");
    expect(open).toHaveTextContent("Logs shows what it does.");
    expect(runButton(dialog)).toBeDisabled();
    await pass(30_000);
    expect(testRun).not.toHaveBeenCalled();
  });

  it.each([
    ["a member asks", answering("testRun", 403, { error: "forbidden" })],
    [
      "the deployment is gone",
      refusal("testRun", 404, "not_found", "Not found."),
    ],
    [
      "the agent refuses the question",
      async () => ({
        ...RUNNING,
        status: "refused",
        error: { code: "agent_refused", message: "It may ask for a sign-in." },
      }),
    ],
  ])(
    "stops asking, and says that the run may go on, when %s",
    async (_, answer) => {
      const testRun = vi.fn(answer);
      await openPage(withTest(), {
        invokeEndpoint: vi.fn(async () => RUNNING),
        testRun,
      });
      const dialog = await openTest();
      await user.click(runButton(dialog));
      await dialog.findByTestId("test-open");
      await pass(2_100);
      const open = dialog.getByTestId("test-open");
      expect(open).toHaveTextContent("The test may still be running");
      expect(open).toHaveTextContent(runId);
      await pass(30_000);
      expect(testRun).toHaveBeenCalledTimes(1);
    },
  );
});

describe("The words while the page asks by itself", () => {
  it("leave out the server's advice to ask again", async () => {
    const message =
      "The agent did not answer, so how the run stands is not known. Ask again.";
    await openPage(withTest(), {
      invokeEndpoint: vi.fn(async () => RUNNING),
      testRun: vi.fn(async () => ({
        ...RUNNING,
        status: "unreachable",
        error: { code: "agent_unreachable", message },
      })),
    });
    const dialog = await openTest();
    await user.click(runButton(dialog));
    await dialog.findByTestId("test-open");
    await pass(2_100);
    const open = dialog.getByTestId("test-open");
    expect(open).toHaveTextContent("The test may still be running");
    expect(open).toHaveTextContent("how the run stands is not known.");
    expect(open).toHaveTextContent("This page asks how it stands");
    expect(open).not.toHaveTextContent("Ask again");
  });
});

describe("A test whose agent is held meanwhile", () => {
  const goingOn = { available: true, needsToken: false, followsRuns: true };
  it.each([
    ["deployment_suspended", "The agent is paused."],
    ["deployment_stopped", "The agent is stopped."],
    ["deployment_busy", "The agent is being changed."],
  ])(
    "%s: is asked for once a minute, and at once when it runs",
    async (code, words) => {
      let answer = refusal("testRun", 409, code, "Start it again first.");
      const testRun = vi.fn((...args) => answer(...args));
      let test = goingOn;
      const { queryClient } = await openPage(withTest(), {
        get: vi.fn(async () => withTest(test)),
        invokeEndpoint: vi.fn(async () => RUNNING),
        testRun,
      });
      await user.click(runButton(await openTest()));
      test = { ...goingOn, available: false };
      await act(() => queryClient.invalidateQueries());
      // The page learns that the agent is held, and then asks.
      await pass(100);
      await pass(2_100);
      const open = () => screen.getAllByTestId("test-open").at(-1);
      await waitFor(() =>
        expect(open()).toHaveTextContent(
          `${words} This page asks for the result again once it runs.`,
        ),
      );
      expect(open()).toHaveTextContent("The test may still be running");
      expect(open()).not.toHaveTextContent("Still running");
      const asked = testRun.mock.calls.length;
      await pass(50_000);
      expect(testRun).toHaveBeenCalledTimes(asked);
      await pass(15_000);
      expect(testRun).toHaveBeenCalledTimes(asked + 1);

      answer = async () => ({ ...calls.succeeded, runId });
      test = goingOn;
      await act(() => queryClient.invalidateQueries());
      await pass(100);
      await pass(2_100);
      expect(
        (await screen.findAllByTestId("test-result")).at(-1),
      ).toHaveTextContent("Succeeded");
    },
  );
});

describe("The test form", () => {
  it("is not offered to a member, whom the server refuses", async () => {
    person.role = "Member";
    await openPage(withTest(), {});
    expect(screen.queryByTestId("deployment-test-endpoint-btn")).toBeNull();
    expect(
      screen.getByTestId("deployment-test-endpoint-panel"),
    ).toHaveTextContent(
      "Only owners and admins of the organization can run a test.",
    );
  });

  it("sends text that only looks like JSON as plain text when asked", async () => {
    const invokeEndpoint = vi.fn(async () => calls.succeeded);
    await openPage(withTest(), { invokeEndpoint });
    const dialog = await openTest();
    await user.click(dialog.getByLabelText("Input"));
    await user.paste("[urgent] where is my order");
    expect(runButton(dialog)).toBeDisabled();
    await user.click(
      dialog.getByRole("button", { name: "Send it as plain text" }),
    );
    await user.click(runButton(dialog));
    expect(invokeEndpoint.mock.calls[0][1].input).toBe(
      "[urgent] where is my order",
    );
  });
});
