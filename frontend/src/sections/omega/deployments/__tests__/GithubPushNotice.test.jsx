import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { absoluteTime } from "../lib/format";
import { pushNoticeOf } from "../lib/githubPush";
import { ID, detailView, fakeApi, realApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const COMMIT = "abc1234".padEnd(40, "0");
const inMinutes = (minutes) =>
  new Date(Date.now() + minutes * 60_000).toISOString();
const connected = (unfinishedPush) => ({
  connected: true,
  repo: "acme/agent",
  branch: "main",
  ...(unfinishedPush ? { unfinishedPush } : {}),
});
const waiting = (more = {}) => ({
  state: "waiting",
  reason: "github_rate_limited",
  tries: 1,
  commit: COMMIT,
  nextTryAt: inMinutes(15),
  ...more,
});
const trying = waiting({ state: "trying", nextTryAt: undefined });
const givenUp = (reason = "failed") => ({
  state: "given_up",
  reason,
  tries: 7,
  commit: COMMIT,
});

/** The settings page over a server whose GitHub source answers `answers` in turn, then the last one. */
function open(answers, { deployment = detailView(), ...more } = {}) {
  let at = 0;
  const api = fakeApi({
    get: vi.fn(async () => deployment),
    getGithubSource: vi.fn(
      async () => answers[Math.min(at++, answers.length - 1)],
    ),
    retryGithubSource: vi.fn(async () => connected(trying)),
    ...more,
  });
  const view = renderDeployments(
    <DeploymentEnvSecretsPane deployment={deployment} />,
    { api, route: `/dashboard/deployments/${ID}/settings?section=general` },
  );
  return { ...view, api, deployment };
}
const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("The line about a pushed commit that is not live", () => {
  it("names the commit, the reason and the time of the next try", async () => {
    const push = waiting();
    open([connected(push)]);
    const line = await screen.findByTestId("github-push-notice");
    expect(line).toHaveTextContent(
      `Commit abc1234 is not live yet: GitHub is limiting requests. Next try at ${absoluteTime(push.nextTryAt)} (in 15 min).`,
    );
    expect(line).toHaveAttribute("role", "status");
  });

  it("is absent when every push went live, and with a server that does not report pushes", async () => {
    open([connected()]);
    await screen.findByTestId("github-disconnect-btn");
    expect(screen.queryByTestId("github-push-notice")).toBeNull();
  });

  it("tries the push at once and keeps the focus where the person was", async () => {
    const user = userEvent.setup();
    const { api } = open([connected(waiting())]);
    await user.click(await screen.findByTestId("github-push-try-now"));
    expect(api.retryGithubSource).toHaveBeenCalledWith(ID);
    const line = await screen.findByText(/It is being tried now/);
    expect(screen.queryByTestId("github-push-try-now")).toBeNull();
    expect(line.closest('[data-testid="github-push-notice"]')).toHaveFocus();
  });

  it("follows the push until it is live, then goes away and reads the deployment again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, queryClient } = open([
      connected(trying),
      connected(trying),
      connected(),
    ]);
    await screen.findByTestId("github-push-notice");
    const refresh = vi.spyOn(queryClient, "invalidateQueries");
    const reads = api.getGithubSource.mock.calls.length;
    await pass(5_100);
    await waitFor(() =>
      expect(api.getGithubSource).toHaveBeenCalledTimes(reads + 1),
    );
    await pass(5_100);
    await waitFor(() =>
      expect(screen.queryByTestId("github-push-notice")).toBeNull(),
    );
    expect(refresh).toHaveBeenCalled();
    const settled = api.getGithubSource.mock.calls.length;
    await pass(10 * 60_000);
    expect(api.getGithubSource).toHaveBeenCalledTimes(settled);
  });

  it("stops asking after a while and says so", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api } = open([connected(trying)]);
    await screen.findByTestId("github-push-notice");
    for (let i = 0; i < 125; i += 1) await pass(5_100);
    expect(screen.getByTestId("github-push-notice")).toHaveTextContent(
      "This line is no longer updated. Reload the page to see how it ended.",
    );
    const settled = api.getGithubSource.mock.calls.length;
    await pass(10 * 60_000);
    expect(api.getGithubSource).toHaveBeenCalledTimes(settled);
  }, 60_000);

  it("a failed read leaves the line, and the next read works again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api } = open([connected(trying)]);
    await screen.findByTestId("github-push-notice");
    api.getGithubSource.mockRejectedValueOnce(new Error("offline"));
    await pass(5_100);
    expect(screen.getByTestId("github-push-notice")).toBeInTheDocument();
    api.getGithubSource.mockResolvedValue(connected());
    await pass(5_100);
    await waitFor(() =>
      expect(screen.queryByTestId("github-push-notice")).toBeNull(),
    );
  });

  it("shows a member the line without the button", async () => {
    auth.role = "Member";
    open([connected(waiting())]);
    await screen.findByTestId("github-push-notice");
    expect(screen.queryByTestId("github-push-try-now")).toBeNull();
  });

  it.each([
    ["paused", { suspended: { at: "2026-01-01T00:00:00.000Z" } }],
    ["stopped", { stopped: { at: "2026-01-01T00:00:00.000Z", reason: null } }],
  ])(
    "a %s deployment: the push waits and there is no button",
    async (word, hold) => {
      open(
        [
          connected(
            waiting({ reason: "deployment_stopped", nextTryAt: undefined }),
          ),
        ],
        {
          deployment: detailView(hold),
        },
      );
      expect(await screen.findByTestId("github-push-notice")).toHaveTextContent(
        `the deployment is ${word}. It goes live by itself once the deployment runs again.`,
      );
      expect(screen.queryByTestId("github-push-try-now")).toBeNull();
    },
  );

  it("a push that was given up is not read again, and can be tried again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api } = open([connected(givenUp())]);
    const line = await screen.findByTestId("github-push-notice");
    expect(line).toHaveTextContent(
      "Commit abc1234 did not go live: the last try failed. It is not tried again by itself.",
    );
    expect(within(line).getByRole("button", { name: "Try now" })).toBeEnabled();
    const settled = api.getGithubSource.mock.calls.length;
    await pass(10 * 60_000);
    expect(api.getGithubSource).toHaveBeenCalledTimes(settled);
  });

  it("says that the repository is no longer connected when somebody removed it meanwhile", async () => {
    const user = userEvent.setup();
    open([connected(givenUp()), { connected: false }], {
      retryGithubSource: vi.fn(async () => {
        throw Object.assign(new Error("Not found."), { status: 404 });
      }),
    });
    await user.click(await screen.findByTestId("github-push-try-now"));
    expect(await screen.findByTestId("github-push-error")).toHaveTextContent(
      "The repository is no longer connected.",
    );
    expect(screen.queryByTestId("github-push-notice")).toBeNull();
    expect(screen.getByTestId("github-connect-btn")).toHaveTextContent(
      "Connect GitHub source",
    );
  });

  it("sends one request without a body to the retry address", async () => {
    const { api, fetchImpl } = realApi(() => [200, connected(trying)]);
    await expect(api.retryGithubSource(ID)).resolves.toMatchObject({
      connected: true,
    });
    const [url, init] = fetchImpl.mock.calls[0];
    expect(String(url)).toMatch(new RegExp(`/${ID}/source/github/retry$`));
    expect(init).toMatchObject({ method: "POST" });
    expect(init.body).toBeUndefined();
  });
});

describe("pushNoticeOf", () => {
  const live = detailView();
  it("says that another version was kept", () => {
    expect(pushNoticeOf(givenUp("overtaken"), live)).toMatchObject({
      text: "Commit abc1234 was not put live: another version was put live while it waited, and that one was kept. Press Try now to put it live after all, or push again.",
      canTry: true,
    });
  });
  it("asks for the start first when a given-up push meets a paused deployment", () => {
    const notice = pushNoticeOf(
      givenUp(),
      detailView({ suspended: { at: null } }),
    );
    expect(notice.text).toContain(
      "The deployment is paused: once it runs again, press Try now.",
    );
    expect(notice.canTry).toBeUndefined();
  });
  it("names no time that is over or missing", () => {
    expect(
      pushNoticeOf(waiting({ nextTryAt: inMinutes(-1) }), live).text,
    ).toContain("The next try is due now.");
    expect(
      pushNoticeOf(waiting({ nextTryAt: undefined }), live).text,
    ).toContain("It is tried again by itself.");
    expect(pushNoticeOf(waiting({ commit: undefined }), live).text).toMatch(
      /^The newest push is not live yet/,
    );
  });
  it("says nothing about a state or reason it does not know", () => {
    expect(pushNoticeOf(undefined, live)).toBeNull();
    expect(pushNoticeOf(waiting({ state: "paused" }), live)).toBeNull();
    expect(pushNoticeOf(waiting({ reason: "constructor" }), live)).toBeNull();
    expect(pushNoticeOf(givenUp("new_reason"), live)).toBeNull();
  });
});
