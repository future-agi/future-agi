import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";
import {
  REPLAY_BLOCK_ATTRIBUTE,
  REPLAY_BLOCK_SELECTOR,
} from "src/utils/replay-block";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
import AccessTokenNotice from "../components/AccessTokenNotice";
import RevisionsTab from "../detail/RevisionsTab";
import { headerOf } from "../detail/actions/__tests__/actionFixtures";
import {
  forgetAllAccessTokens,
  heldAccessToken,
  keepAccessToken,
  markAccessTokenSaved,
  resetAccessTokensForTests,
} from "../lib/accessTokens";
import { DeployTracker } from "../new/DeployStep";
import {
  ID,
  TOKEN_OWNER,
  clearSignIn,
  detailView,
  fakeApi,
  realApi,
  renderDeployments,
  revisionView,
  signInAs,
  summaryOf,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({
  role: "Owner",
  user: { id: "user-1" },
  authenticated: true,
}));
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

const DETAIL = `/dashboard/deployments/${ID}`;
const PUBLIC = {
  url: "https://greeter.agents.example.com",
  urlReach: "network",
  urlNote: null,
};
const minutesAgo = (n) => new Date(Date.now() - n * 60_000).toISOString();
const paused = (overrides = {}) =>
  detailView({ suspended: { at: minutesAgo(5) }, ...overrides });

/**
 * EE as this page meets it: one deployment whose detail is `state.detail`, and
 * every write it was sent, with the body and the Idempotency-Key.
 */
function engine(detail, answers = {}) {
  const state = { detail, writes: [], listReads: 0 };
  const { api } = realApi((route, init = {}) => {
    const method = String(init.method || "GET").toUpperCase();
    const path = route.split("?")[0];
    if (path === "/workspace/credentials") return [200, { credentials: [] }];
    if (method === "GET" && path === "/workspace/deployments") {
      state.listReads += 1;
      const { stopped, suspended, deletion, scale, replicas } =
        state.detail || {};
      const row = { stopped, suspended, deletion, scale, replicas };
      return [
        200,
        {
          deployments: state.detail
            ? [{ ...summaryOf(state.detail), ...row }]
            : [],
        },
      ];
    }
    if (method === "GET" && path === `/workspace/deployments/${ID}`)
      return state.detail
        ? [200, state.detail]
        : [404, state.gone ?? { error: { code: "not_found" } }];
    if (method === "GET" && path.endsWith("/health"))
      return [200, { health: state.detail.health, liveRevision: 2 }];
    const verb =
      method === "DELETE" ? "delete" : path.slice(path.lastIndexOf("/") + 1);
    if (method !== "GET" && answers[verb]) {
      state.writes.push({
        verb,
        path,
        body: init.body ? JSON.parse(init.body) : undefined,
        key: headerOf(init, "Idempotency-Key"),
      });
      return answers[verb](state);
    }
    return [404, { error: { code: "not_found", message: "No route." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, state };
}

const openDetail = (api, tab = "") =>
  renderDeployments(<DeploymentDetailPage />, {
    api,
    route: `${DETAIL}${tab && `/${tab}`}`,
  });

const SLOW = { timeout: 5000 };

/** The confirm button, once the dialog has read the deployment. */
async function ready(dialog) {
  const button = within(dialog).getByTestId("confirm-token");
  await waitFor(() => expect(button).toBeEnabled());
  return button;
}

async function choose(kind) {
  await userEvent.click(await screen.findByTestId("manage-menu"));
  await userEvent.click(await screen.findByTestId(`manage-${kind}`));
  return screen.findByRole("dialog");
}

const leaving = () => {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};

beforeEach(() => {
  auth.role = "Owner";
  signInAs();
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  resetAccessTokensForTests();
  clearSignIn();
  vi.unstubAllGlobals();
});

describe("Pause and start again", () => {
  it.each(["", "logs", "revisions", "runs", "settings"])(
    "offers pause, restart, a new token and delete on the tab '%s'",
    async (tab) => {
      const { api } = engine(detailView());
      openDetail(api, tab);
      await userEvent.click(await screen.findByTestId("manage-menu"));
      const menu = await screen.findByRole("menu");
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((item) => item.textContent),
      ).toEqual(["Pause", "Restart", "New access token", "Delete"]);
      expect(within(menu).getByTestId("manage-pause")).not.toHaveAttribute(
        "aria-disabled",
      );
    },
  );

  it("pauses the live revision, then says it is paused and starts it again", async () => {
    const { api, state } = engine(detailView(), {
      suspend: (s) => {
        s.detail = paused();
        return [202, s.detail];
      },
      unsuspend: (s) => {
        s.detail = detailView({
          suspended: { at: minutesAgo(5) },
          status: "deploying",
          operation: { action: "unsuspend", status: "deploying", revision: 2 },
        });
        return [202, s.detail];
      },
    });
    openDetail(api);

    const dialog = await choose("pause");
    expect(dialog).toHaveTextContent("Pause greeter?");
    expect(dialog).toHaveTextContent("answers no calls until you start it");
    expect(dialog).toHaveTextContent(
      "Its settings, revisions, address and stored runs are kept.",
    );
    await userEvent.click(within(dialog).getByTestId("confirm-pause"));

    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter is paused");
    expect(notice).toHaveTextContent("shut down 5 min ago");
    expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
      /^Paused$/,
    );
    expect(state.writes).toEqual([
      {
        verb: "suspend",
        path: `/workspace/deployments/${ID}/suspend`,
        body: { expectedRevision: 2 },
        key: expect.stringMatching(/^fa-dep-pause-/),
      },
    ]);

    await userEvent.click(within(notice).getByTestId("notice-start"));
    await userEvent.click(await screen.findByTestId("confirm-start"));
    await waitFor(() =>
      expect(screen.getByTestId("hold-notice")).toHaveTextContent(
        "greeter is starting again",
      ),
    );
    expect(state.writes[1]).toMatchObject({
      verb: "unsuspend",
      body: { expectedRevision: 2 },
    });
    expect(screen.queryByTestId("notice-start")).toBeNull();
  });

  it("says why an agent did not start again, and lets the person try once more", async () => {
    const failed = (action, message) => ({
      status: "failed",
      operation: { action, status: "failed", revision: 2, message },
    });
    const { api, state } = engine(
      paused(failed("unsuspend", "Revision 2 could not start.")),
      {
        unsuspend: (s) => {
          s.detail = detailView();
          return [202, s.detail];
        },
      },
    );
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter could not be started again");
    expect(notice).toHaveTextContent("Revision 2 could not start.");
    expect(notice).toHaveTextContent("still paused and answers no calls");
    await userEvent.click(within(notice).getByTestId("notice-start"));
    await userEvent.click(await screen.findByTestId("confirm-start"));
    await waitFor(() => expect(screen.queryByTestId("hold-notice")).toBeNull());
    expect(state.writes).toHaveLength(1);
  });

  it("says why an agent could not be paused", async () => {
    const reason = "Revision 2 could not be paused; it is still running.";
    const { api } = engine(
      detailView({
        status: "failed",
        operation: {
          action: "suspend",
          status: "failed",
          revision: 2,
          message: reason,
        },
      }),
    );
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter could not be paused");
    expect(notice).toHaveTextContent(reason);
    expect(within(notice).getByTestId("notice-pause")).toBeEnabled();
  });

  it("resumes an agent somebody stopped through the API", async () => {
    const { api, state } = engine(
      detailView({
        url: "https://greeter.example.com",
        urlReach: "network",
        stopped: { at: minutesAgo(3), reason: "Wrong answers" },
      }),
      {
        resume: (s) => {
          s.detail = detailView();
          return [200, s.detail];
        },
      },
    );
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter is stopped");
    expect(notice).toHaveTextContent("answers no calls");
    expect(notice).toHaveTextContent("Reason: Wrong answers");
    await userEvent.click(within(notice).getByTestId("notice-resume"));
    await userEvent.click(await screen.findByTestId("confirm-resume"));
    await waitFor(() => expect(screen.queryByTestId("hold-notice")).toBeNull());
    expect(state.writes).toEqual([
      expect.objectContaining({ verb: "resume", body: {} }),
    ]);
  });

  it("says that a stopped agent without a public address can still be called", async () => {
    const stopped = { at: minutesAgo(3), reason: null };
    const local = {
      url: "http://127.0.0.1:4111",
      urlReach: "deployment-host",
      stopped,
    };
    const { api } = engine(detailView(local));
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("can still call it");
    expect(notice).toHaveTextContent("To shut it down, pause it.");
    expect(notice).not.toHaveTextContent("answers no calls");
    await userEvent.click(within(notice).getByTestId("notice-resume"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("it can be changed");
    expect(dialog).not.toHaveTextContent("answers calls again");
  });

  // Without a public address a newer server also shuts the agent down.
  it.each([
    ["always runs", {}],
    [
      "may rest at zero",
      {
        scale: { min: 0, max: 2 },
        replicas: [{ index: 0, state: "stopped" }],
      },
    ],
  ])(
    "says that a stopped agent that %s answers no calls once nothing of it runs",
    async (_, over) => {
      const { api } = engine(
        detailView({
          url: "http://127.0.0.1:4111",
          urlReach: "deployment-host",
          stopped: { at: minutesAgo(3), reason: null },
          health: { status: "unreachable", httpStatus: null },
          ...over,
        }),
      );
      openDetail(api);
      const notice = await screen.findByTestId("hold-notice");
      expect(notice).toHaveTextContent("it answers no calls");
      expect(notice).not.toHaveTextContent("can still call it");
      await userEvent.click(within(notice).getByTestId("notice-resume"));
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("answers calls again");
    },
  );

  it("does not call an agent stopped that is still stopping, as its chip says", async () => {
    const stopped = { at: minutesAgo(0), reason: null, closing: true };
    const { api } = engine(detailView({ ...PUBLIC, stopped }));
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter is being stopped");
    expect(notice).toHaveTextContent("may still answer for a moment");
    expect(notice).not.toHaveTextContent("answers no calls");
    expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
      /^Stopping$/,
    );
  });

  it("says that a stopped agent that is also paused answers no calls", async () => {
    const { api } = engine(
      detailView({
        url: "http://127.0.0.1:4111",
        urlReach: "deployment-host",
        stopped: { at: minutesAgo(3), reason: null },
        suspended: { at: minutesAgo(5) },
      }),
    );
    openDetail(api);
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(
      "answers no calls",
    );
  });

  it("shuts down a stopped agent without starting it first", async () => {
    const stopped = { at: minutesAgo(3), reason: null };
    const { api, state } = engine(detailView({ stopped }), {
      suspend: (s) => {
        s.detail = paused({ stopped });
        return [202, s.detail];
      },
    });
    openDetail(api);
    const dialog = await choose("pause");
    expect(dialog).toHaveTextContent(
      "answers no calls until you resume it and start it again",
    );
    await userEvent.click(within(dialog).getByTestId("confirm-pause"));
    await waitFor(() =>
      expect(screen.getByTestId("hold-notice")).toHaveTextContent(
        "answers no calls",
      ),
    );
    expect(state.writes.map(({ verb }) => verb)).toEqual(["suspend"]);
    await userEvent.click(screen.getByTestId("manage-menu"));
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByTestId("manage-resume")).toBeInTheDocument();
    expect(within(menu).queryByTestId("manage-pause")).toBeNull();
  });

  it("offers no rollback of a paused agent", async () => {
    const { api, state } = engine(detailView());
    const { queryClient } = openDetail(api);
    expect(
      await screen.findByTestId("deployment-rollback-btn"),
    ).toBeInTheDocument();
    state.detail = paused();
    await act(() => queryClient.refetchQueries());
    await screen.findByTestId("hold-notice");
    expect(screen.queryByTestId("deployment-rollback-btn")).toBeNull();
  });

  it.each([
    ["is live", {}, 1],
    ["is paused", { suspended: { at: minutesAgo(5) } }, 0],
    ["is stopped", { stopped: { at: minutesAgo(5) } }, 0],
  ])(
    "offers an earlier revision in the list of revisions when the agent %s",
    (_, state, offered) => {
      renderDeployments(<RevisionsTab deployment={detailView(state)} />, {
        api: engine(detailView(state)).api,
      });
      expect(screen.getAllByTestId("revision-row")).toHaveLength(2);
      expect(screen.queryAllByTestId("rollback")).toHaveLength(offered);
    },
  );

  it("sends one request for a double click", async () => {
    const { api, state } = engine(detailView(), {
      suspend: (s) => {
        s.detail = paused();
        return [202, s.detail];
      },
    });
    openDetail(api);
    const dialog = await choose("pause");
    const button = within(dialog).getByTestId("confirm-pause");
    act(() => {
      button.click();
      button.click();
    });
    await screen.findByTestId("hold-notice");
    expect(state.writes).toHaveLength(1);
  });

  it("does not show a technical reason of a failed start", async () => {
    const { api } = engine(
      paused({
        status: "failed",
        operation: {
          action: "unsuspend",
          status: "failed",
          revision: 2,
          message: "connect ECONNREFUSED 127.0.0.1:2375",
        },
      }),
    );
    openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter could not be started again");
    expect(notice).not.toHaveTextContent("ECONNREFUSED");
  });

  it("does not offer a redeploy of a paused agent, and says what to do first", async () => {
    const { api } = engine(paused());
    openDetail(api, "settings");
    expect(await screen.findByTestId("deployment-redeploy-btn")).toBeDisabled();
    expect(screen.getByTestId("action-start")).toBeEnabled();
    const restart = screen.getByTestId("action-restart");
    expect(restart).toBeDisabled();
    expect(restart).toHaveAccessibleDescription("Start it again first.");
    expect(screen.getByTestId("action-delete")).toBeEnabled();
  });

  it("shows the server's own reason for a refusal, not 'This deployment changed'", async () => {
    const reason = "Revision 3 is still building; try again when it is live.";
    const { api } = engine(detailView(), {
      restart: () => [
        409,
        { error: { code: "deployment_busy", message: reason } },
      ],
    });
    openDetail(api);
    const dialog = await choose("restart");
    await userEvent.click(within(dialog).getByTestId("confirm-restart"));
    expect(await within(dialog).findByTestId("action-error")).toHaveTextContent(
      reason,
    );
  });

  it("disables what a running change blocks and says so", async () => {
    const { api } = engine(
      detailView({ status: "building", liveRevision: null, url: null }),
    );
    openDetail(api, "settings");
    for (const kind of ["pause", "restart", "token", "delete"]) {
      const button = await screen.findByTestId(`action-${kind}`);
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(
        "Wait for the current change to finish.",
      );
    }
  });

  it.each(["scaling", "general", "access"])(
    "has one place for each action in the settings, section %s",
    async (section) => {
      const later = new Date(Date.now() + 3_600_000).toISOString();
      const { api } = engine(
        detailView({ ...PUBLIC, previousTokenExpiresAt: later }),
      );
      openDetail(api, `settings?section=${section}`);
      await screen.findByTestId(`settings-subpanel-${section}`);
      await screen.findByTestId("action-pause");
      const page = within(screen.getByTestId("omega-tab-deployment-detail"));
      for (const name of [/pause/i, /delete/i, /access token|rotate/i]) {
        const found = page
          .getAllByRole("button", { name })
          .map((button) => button.textContent);
        expect(found).toHaveLength(1);
      }
    },
  );

  it("offers a member nothing the server would refuse, and names whom to ask", async () => {
    auth.role = "Member";
    const { api } = engine(paused());
    openDetail(api, "settings");
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(
      "Ask an owner or admin of the organization to start it again.",
    );
    expect(screen.queryByTestId("manage-menu")).toBeNull();
    expect(screen.queryByTestId("notice-start")).toBeNull();
    expect(screen.getByTestId("manage-role-note")).toBeInTheDocument();
    expect(screen.getByTestId("action-delete")).toBeDisabled();
  });
});

describe("Deployments list", () => {
  it("says Paused for a paused agent, counts it and filters by it", async () => {
    const { api } = engine(paused());
    renderDeployments(<DeploymentsListPage />, { api });
    expect(await screen.findByTestId("deployment-status")).toHaveTextContent(
      /^Paused$/,
    );
    expect(screen.getByTestId("deploy-instrument-strip")).toHaveTextContent(
      "0 live · 0 rolling · 0 stopped · 1 paused",
    );
    fireEvent.change(screen.getByTestId("deployments-status-filter"), {
      target: { value: "live" },
    });
    expect(screen.queryByTestId("deployment-row")).toBeNull();
    fireEvent.change(screen.getByTestId("deployments-status-filter"), {
      target: { value: "paused" },
    });
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
  });

  it("counts an agent once while it is being paused or started again", async () => {
    const { api } = engine(paused({ status: "deploying" }));
    renderDeployments(<DeploymentsListPage />, { api });
    expect(await screen.findByTestId("deployment-status")).toHaveTextContent(
      /^Updating$/,
    );
    expect(screen.getByTestId("deploy-instrument-strip")).toHaveTextContent(
      /0 live · 1 rolling · 0 stopped(?! · 1 paused)/,
    );
  });

  it("deletes from the row's menu without opening the deployment", async () => {
    const { api, state } = engine(detailView(), {
      delete: (s) => {
        s.detail = null;
        return [200, { deleted: { id: ID, name: "greeter" } }];
      },
    });
    renderDeployments(<DeploymentsListPage />, { api });
    await screen.findByTestId("deployment-row");
    const dialog = await choose("delete");
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/dashboard\/deployments$/,
    );
    await userEvent.type(
      within(dialog).getByTestId("delete-confirm-name"),
      "greeter",
    );
    await userEvent.click(within(dialog).getByTestId("confirm-delete"));
    expect(await screen.findByText("greeter is deleted")).toBeInTheDocument();
    await screen.findByTestId("deployments-empty");
    expect(state.writes).toHaveLength(1);
  });

  it("reads no single deployment for a list without a failed delete", async () => {
    const { api } = engine(detailView());
    const get = vi.spyOn(api, "get");
    renderDeployments(<DeploymentsListPage />, { api });
    await screen.findByTestId("deployment-row");
    expect(get).not.toHaveBeenCalled();
  });

  it("says of a paused agent which change failed last", async () => {
    const { api, state } = engine(paused());
    const { queryClient } = renderDeployments(<DeploymentsListPage />, { api });
    await screen.findByTestId("deployment-row");
    expect(screen.queryByTestId("last-change-failed")).toBeNull();
    state.detail = paused({
      status: "failed",
      operation: { action: "unsuspend", status: "failed" },
    });
    await act(() => queryClient.refetchQueries());
    await waitFor(() =>
      expect(screen.getByTestId("last-change-failed")).toHaveTextContent(
        /^Last start again failed$/,
      ),
    );
    expect(screen.getByTestId("deployment-status")).toHaveTextContent(
      /^Paused$/,
    );
  });

  it("reads the list again when a person presses Refresh in a dialog", async () => {
    const { api, state } = engine(detailView(), {
      suspend: () => [409, { error: { code: "revision_conflict" } }],
    });
    renderDeployments(<DeploymentsListPage />, { api });
    await screen.findByTestId("deployment-row");
    const dialog = await choose("pause");
    await userEvent.click(within(dialog).getByTestId("confirm-pause"));
    const refresh = await within(dialog).findByRole("button", {
      name: "Refresh",
    });
    const before = state.listReads;
    await userEvent.click(refresh);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.listReads).toBe(before + 1);
  });
});

describe("Delete", () => {
  it("says what is lost, wants the name, and accepts a delete that is still running", async () => {
    const { api, state } = engine(detailView(), {
      delete: (s) => {
        s.detail = null;
        // EE's answer after its wait, while it is still removing things.
        return [
          202,
          {
            deployment: { id: ID, name: "greeter" },
            operation: { kind: "delete", status: "deleting" },
          },
        ];
      },
    });
    openDetail(api);
    const dialog = await choose("delete");
    expect(dialog).toHaveTextContent(
      "deletes its revisions, settings, logs, stored runs and files for good, and the preview deployments, hosted databases, custom domains and access keys that belong to it",
    );
    const confirm = within(dialog).getByTestId("confirm-delete");
    expect(confirm).toBeDisabled();
    await userEvent.type(
      within(dialog).getByTestId("delete-confirm-name"),
      "greeter",
    );
    await userEvent.click(confirm);
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/dashboard\/deployments$/,
      ),
    );
    expect(screen.getByText("greeter is being deleted")).toBeInTheDocument();
    expect(state.writes[0].key).toMatch(/^fa-dep-delete-/);
  });

  it("shows why a delete failed and tries again as a new request", async () => {
    const reason = "A data volume could not be removed. Try deleting again.";
    const { api, state } = engine(detailView(), {
      delete: () => [
        503,
        { error: { code: "delete_failed", message: reason } },
      ],
    });
    openDetail(api);
    const dialog = await choose("delete");
    await userEvent.type(
      within(dialog).getByTestId("delete-confirm-name"),
      "greeter",
    );
    await userEvent.click(within(dialog).getByTestId("confirm-delete"));
    expect(await within(dialog).findByTestId("delete-error")).toHaveTextContent(
      reason,
    );
    await userEvent.click(within(dialog).getByTestId("confirm-delete"));
    await waitFor(() => expect(state.writes).toHaveLength(2));
    expect(state.writes[1].key).not.toBe(state.writes[0].key);
  });

  /** Opens the detail, types the name and presses Delete. */
  async function remove(answer) {
    const { api, state } = engine(detailView(), { delete: answer });
    openDetail(api);
    const dialog = await choose("delete");
    await userEvent.type(
      within(dialog).getByTestId("delete-confirm-name"),
      "greeter",
    );
    const button = within(dialog).getByTestId("confirm-delete");
    act(() => {
      button.click();
      button.click();
    });
    return { dialog, state };
  }
  const onTheList = () =>
    waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/dashboard\/deployments$/,
      ),
    );

  it("is done when somebody else deleted it a moment ago", async () => {
    const { state } = await remove(() => [
      404,
      { error: { code: "not_found", message: "Not found." } },
    ]);
    await onTheList();
    expect(screen.getByText("greeter is deleted")).toBeInTheDocument();
    expect(state.writes).toHaveLength(1);
  });

  it("claims nothing for a 404 that is not about the deployment", async () => {
    const { dialog } = await remove(() => [404, { error: "no route" }]);
    expect(await within(dialog).findByTestId("delete-error")).toBeVisible();
    expect(screen.queryByText("greeter is deleted")).toBeNull();
  });

  it("joins a delete that somebody else has started", async () => {
    await remove(() => [
      409,
      {
        error: {
          code: "deployment_busy",
          message: "greeter is being deleted; deploy it again afterwards.",
          detail: { operationId: "del-1", lifecycle: "deleting" },
        },
      },
    ]);
    await onTheList();
    expect(screen.getByText("greeter is being deleted")).toBeInTheDocument();
  });

  it("says why it cannot be deleted while another change runs", async () => {
    const reason = "Revision 3 is still building.";
    const { dialog } = await remove(() => [
      409,
      {
        error: {
          code: "deployment_busy",
          message: reason,
          detail: { revision: 3, status: "building" },
        },
      },
    ]);
    expect(await within(dialog).findByTestId("delete-error")).toHaveTextContent(
      reason,
    );
  });

  it("does not claim a delete when an open page loses a deployment", async () => {
    // The server answers the same when only the person's access has changed.
    const { api, state } = engine(detailView());
    const { queryClient } = openDetail(api);
    await screen.findByTestId("manage-menu");
    state.detail = null;
    await act(() => queryClient.refetchQueries());
    const gone = await screen.findByTestId("deployment-gone");
    expect(gone).toHaveTextContent("greeter is no longer available");
    expect(gone).toHaveTextContent(
      "It was deleted, or your access to it changed.",
    );
    expect(gone).not.toHaveTextContent("is deleted");
  });

  it("says that it is being deleted, and then that it is deleted", async () => {
    const { api, state } = engine(
      detailView({
        deletion: { status: "deleting", acceptedAt: minutesAgo(1) },
      }),
    );
    const { queryClient } = openDetail(api);
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(
      "greeter is being deleted",
    );
    keepAccessToken({ id: ID, accessToken: "unread" }, TOKEN_OWNER);
    // No answer about the deployment: what is on screen stays.
    state.detail = null;
    state.gone = { error: "no route" };
    await act(() => queryClient.refetchQueries());
    expect(screen.getByTestId("hold-notice")).toBeInTheDocument();

    state.gone = undefined;
    await act(() => queryClient.refetchQueries());
    const gone = await screen.findByTestId("deployment-gone");
    expect(gone).toHaveTextContent("greeter is deleted");
    expect(screen.queryByTestId("hold-notice")).toBeNull();
    expect(screen.queryByTestId("manage-menu")).toBeNull();
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    await userEvent.click(
      within(gone).getByRole("button", { name: "All deployments" }),
    );
    await onTheList();
  });
});

/**
 * What EE answers after a delete that failed, as its own code gave it. It takes
 * the previews and domains away first and then the agent, keeps the failed
 * delete on the record until the next one, and still accepts other changes.
 */
describe("A delete that failed", () => {
  const deletion = {
    id: "del-1",
    status: "failed",
    completedAt: minutesAgo(10),
    error: "A data volume is in use.",
  };
  const DOWN = { status: "unreachable", httpStatus: null, revision: null };
  const LEFT = "delete-failed-notice";
  const deploy = (revision, overrides) => ({
    status: "failed",
    revision,
    operation: { action: "deploy", revision, status: "failed", message: "No." },
    ...overrides,
  });
  // Revision 3 went live after the failed delete.
  const deployedAgain = {
    liveRevision: 3,
    revisions: [
      revisionView(3, {
        status: "live",
        createdAt: minutesAgo(6),
        liveAt: minutesAgo(5),
      }),
      revisionView(2),
    ],
  };
  const runs = { deletion };
  const down = { deletion, health: DOWN };
  const sleeps = {
    ...down,
    scale: { min: 0, max: 1 },
    replicas: [{ state: "stopped" }],
  };
  const pausedToo = { ...down, suspended: { at: minutesAgo(5) } };
  const failedToo = { status: "failed", revision: 3 };

  const strip = () => screen.getByTestId("deploy-instrument-strip");
  const openList = (detail) => {
    const { api, state } = engine(detail);
    const view = renderDeployments(<DeploymentsListPage />, { api });
    return { ...view, api, state };
  };

  // state, the word for it, what the notice adds, what can still be done, strip
  it.each([
    [
      "before it touched the agent",
      runs,
      /^Live · Healthy$/,
      "The agent still runs, but part of what belongs to it may be gone",
      ["pause", "restart", "token", "delete"],
      /1 live · 0 rolling · 0 stopped(?! ·)/,
    ],
    [
      "with the agent paused",
      pausedToo,
      /^Paused$/,
      "so it may not start again",
      ["start", "delete"],
      "0 live · 0 rolling · 0 stopped · 1 paused",
    ],
    [
      "with the agent stopped",
      { deletion, stopped: { at: minutesAgo(5) } },
      /^Stopped$/,
      "Part of it may be gone already.",
      ["resume", "pause", "delete"],
      /0 live · 0 rolling · 1 stopped(?! ·)/,
    ],
    [
      "while the agent was asleep",
      sleeps,
      /^Asleep, may not start$/,
      "so the next call may not start it. A restart shows",
      ["pause", "restart", "token", "delete"],
      "0 live · 0 rolling · 0 stopped · 1 not fully deleted",
    ],
    [
      "with the agent gone",
      down,
      /^Not fully deleted$/,
      "part of it may be gone already. A restart shows whether it can still run.",
      ["pause", "restart", "delete"],
      "0 live · 0 rolling · 0 stopped · 1 not fully deleted",
    ],
    [
      "with the agent gone, and a restart that failed too",
      { ...failedToo, deletion, liveRevision: null, health: undefined },
      /^Not fully deleted$/,
      /part of it may be gone already\.(?! A restart)/,
      ["delete"],
      "0 live · 0 rolling · 0 stopped · 1 not fully deleted",
    ],
  ])(
    "%s: the page and the list say what is left",
    async (_, state, word, left, can, counts) => {
      const page = openDetail(engine(detailView(state)).api);
      const label = await screen.findByTestId("deployment-live-status");
      expect(label).toHaveTextContent(word);
      const notice = screen.getByTestId(LEFT);
      expect(notice).toHaveTextContent("greeter was not fully deleted");
      expect(notice).toHaveTextContent("A data volume is in use.");
      expect(notice).toHaveTextContent(left);
      expect(document.body).not.toHaveTextContent("stored runs are kept");
      await userEvent.click(screen.getByTestId("manage-menu"));
      const items = within(await screen.findByRole("menu")).getAllByRole(
        "menuitem",
      );
      expect(
        items
          .filter((item) => !item.hasAttribute("aria-disabled"))
          .map((item) => item.dataset.testid.replace("manage-", "")),
      ).toEqual(can);
      page.unmount();

      openList(detailView(state));
      await waitFor(() => expect(strip()).toHaveTextContent(counts));
      const mark = screen.getByTestId("delete-failed");
      expect(mark).toHaveTextContent("Not fully deleted");
      expect(mark).toHaveAttribute("title", "A data volume is in use.");
    },
  );

  it.each([
    ["went live", { status: "live" }, /^Live · Healthy$/],
    [
      "went live, and a later deploy failed",
      deploy(4),
      /^Live, last deploy failed$/,
    ],
    [
      "went live, and a later deploy was cancelled",
      deploy(4, { latestOutcome: "cancelled" }),
      /^Live, last deploy cancelled$/,
    ],
  ])("is over once a new deploy %s", async (_, last, word) => {
    const state = { deletion, ...deployedAgain, ...last };
    const page = openDetail(engine(detailView(state)).api);
    const label = await screen.findByTestId("deployment-live-status");
    await waitFor(() => expect(label).toHaveTextContent(word));
    expect(screen.queryByTestId(LEFT)).toBeNull();
    expect(screen.getByTestId("live-revision")).toHaveTextContent("Revision 3");
    if (last.operation)
      expect(screen.getByTestId("deployment-last-failure")).toHaveTextContent(
        "Revision 3 keeps serving.",
      );
    await userEvent.click(screen.getByTestId("manage-menu"));
    for (const kind of ["pause", "restart", "token", "delete"])
      expect(await screen.findByTestId(`manage-${kind}`)).not.toHaveAttribute(
        "aria-disabled",
      );
    page.unmount();

    openList(detailView(state));
    await screen.findByTestId("deployment-row");
    await waitFor(() =>
      expect(screen.queryByTestId("delete-failed")).toBeNull(),
    );
    expect(strip()).toHaveTextContent(/1 live · 0 rolling · 0 stopped(?! ·)/);
  });

  it.each([
    ["with the agent gone", down],
    ["while the agent was asleep", sleeps],
  ])(
    "%s: is not over while a new deploy runs, and nothing is live then",
    async (_, left) => {
      const state = {
        ...left,
        status: "building",
        operation: { action: "deploy", revision: 3, status: "building" },
      };
      const page = openDetail(engine(detailView(state)).api);
      expect(await screen.findByTestId(LEFT)).toBeInTheDocument();
      expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
        /^Building$/,
      );
      expect(screen.getByTestId("live-revision")).toHaveTextContent(
        "No live revision",
      );
      expect(screen.queryByTestId("deployment-replicas")).toBeNull();
      await userEvent.click(screen.getByRole("tab", { name: "Revisions" }));
      const rows = await screen.findAllByTestId("revision-status");
      expect(rows.map((row) => row.textContent)).toContain("Not fully deleted");
      expect(screen.queryByTestId("rollback")).toBeNull();
      page.unmount();

      openList(detailView(state));
      await waitFor(() =>
        expect(strip()).toHaveTextContent(
          /0 live · 1 rolling · 0 stopped(?! ·)/,
        ),
      );
      expect(strip()).toHaveTextContent("1 deployment in workspace");
      expect(screen.getByTestId("deployment-status")).toHaveTextContent(
        /^Building$/,
      );
    },
  );

  it("still calls an agent live that answers while a new deploy runs", async () => {
    const operation = { action: "deploy", revision: 3, status: "building" };
    openDetail(
      engine(detailView({ ...runs, status: "building", operation })).api,
    );
    expect(
      await screen.findByTestId("deployment-live-status"),
    ).toHaveTextContent("Live · Update building");
    expect(screen.getByTestId("live-revision")).toHaveTextContent("Revision 2");
  });

  it("keeps the note after a restart, which brings back nothing that is gone", async () => {
    const restarted = [
      revisionView(2, { status: "live", liveAt: minutesAgo(5) }),
      revisionView(1),
    ];
    openDetail(engine(detailView({ ...runs, revisions: restarted })).api);
    expect(await screen.findByTestId(LEFT)).toHaveTextContent(
      "The agent still runs, but part of what belongs to it may be gone",
    );
    expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
      /^Live · Healthy$/,
    );
  });

  it("does not promise before a pause that everything is kept", async () => {
    const page = openDetail(engine(detailView(runs)).api);
    const ask = async () => {
      await userEvent.click(await screen.findByTestId("manage-menu"));
      await userEvent.click(await screen.findByTestId("manage-pause"));
      return screen.findByRole("dialog");
    };
    expect(await ask()).not.toHaveTextContent("are kept");
    page.unmount();
    openDetail(engine(detailView()).api);
    expect(await ask()).toHaveTextContent(
      "Its settings, revisions, address and stored runs are kept.",
    );
  });

  it("does not call an agent down that runs, when its last deploy failed too", async () => {
    openDetail(engine(detailView({ ...runs, ...deploy(3) })).api);
    expect(
      await screen.findByTestId("deployment-last-failure"),
    ).toHaveTextContent("Revision 2 keeps serving.");
  });

  it("says in words that nothing serves, when its last deploy failed too", async () => {
    openDetail(engine(detailView({ ...down, ...deploy(3) })).api);
    expect(
      await screen.findByTestId("deployment-last-failure"),
    ).toHaveTextContent(
      "Nothing is serving: this deployment was not fully deleted.",
    );
  });

  it("offers for an agent that is down only what can work, and says why", async () => {
    const { api } = engine(detailView({ ...down, test: { available: true } }));
    openDetail(api, "settings");
    const token = await screen.findByTestId("action-token");
    expect(token).toBeDisabled();
    expect(token).toHaveAccessibleDescription(
      "It does not answer. Restart it first.",
    );
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeDisabled();
    // The server tries these, and a check can fail while the agent runs.
    for (const testId of ["action-pause", "action-restart"])
      expect(screen.getByTestId(testId)).toBeEnabled();
    expect(screen.getByTestId("deployment-redeploy-btn")).toBeEnabled();
    expect(screen.queryByTestId("deployment-rollback-btn")).toBeNull();
  });

  it("calls no revision live, and offers none to roll back to", async () => {
    openDetail(engine(detailView(down)).api);
    await userEvent.click(
      await screen.findByRole("tab", { name: "Revisions" }),
    );
    const rows = await screen.findAllByTestId("revision-status");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Not fully deleted",
      "Superseded",
    ]);
    expect(screen.queryByTestId("rollback")).toBeNull();
  });

  it("does not say of a stopped agent that others can call it, when it is down", async () => {
    const stopped = { at: minutesAgo(5) };
    const { api, state } = engine(detailView({ deletion, stopped }));
    const { queryClient } = openDetail(api);
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("can still call it");
    state.detail = detailView({ ...down, stopped });
    await act(() => queryClient.refetchQueries());
    await waitFor(() =>
      expect(notice).toHaveTextContent("it answers no calls"),
    );
    expect(notice).not.toHaveTextContent("can still call it");
  });

  it("does not show a technical reason", async () => {
    const error = "docker volume rm failed: connect EACCES";
    openDetail(
      engine(detailView({ ...down, deletion: { ...deletion, error } })).api,
    );
    const notice = await screen.findByTestId(LEFT);
    expect(notice).toHaveTextContent("Something could not be removed.");
    expect(notice).not.toHaveTextContent("EACCES");
  });

  it("can be filtered for, and is live only when the agent runs", async () => {
    const { queryClient, state } = openList(detailView(down));
    await waitFor(() =>
      expect(strip()).toHaveTextContent("1 not fully deleted"),
    );
    const show = (value) =>
      fireEvent.change(screen.getByTestId("deployments-status-filter"), {
        target: { value },
      });
    show("live");
    expect(screen.queryByTestId("deployment-row")).toBeNull();
    show("undeleted");
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
    state.detail = detailView({ ...runs, updatedAt: minutesAgo(1) });
    await act(() => queryClient.refetchQueries());
    await waitFor(() => expect(strip()).toHaveTextContent("1 live"));
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
    show("live");
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
  });

  it("is read once for the list, and again when the row changes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { api, state } = engine(detailView(down));
      const get = vi.spyOn(api, "get");
      renderDeployments(<DeploymentsListPage />, { api });
      await screen.findByTestId("delete-failed");
      const polls = state.listReads;
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(state.listReads).toBeGreaterThan(polls + 2);
      expect(get).toHaveBeenCalledTimes(1);
      state.detail = detailView({
        deletion,
        ...deployedAgain,
        updatedAt: minutesAgo(0),
      });
      await act(() => vi.advanceTimersByTimeAsync(15_000));
      // The list is there now; the row's own answer comes after it.
      await waitFor(() =>
        expect(screen.queryByTestId("delete-failed")).toBeNull(),
      );
      expect(get).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Access token", () => {
  const minted = (s) => [202, { ...s.detail, accessToken: "new-token" }];

  it("reads the deployment again and closes on Refresh, when another change still runs", async () => {
    const { api, state } = engine(detailView(), {
      "access-token": (s) => {
        s.detail = detailView({ status: "deploying" });
        return [409, { error: { code: "deployment_busy" } }];
      },
    });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    const error = await within(dialog).findByTestId("action-error");
    await userEvent.click(
      within(error).getByRole("button", { name: "Refresh" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(state.writes).toHaveLength(1);
    await userEvent.click(screen.getByTestId("manage-menu"));
    expect(await screen.findByTestId("manage-token")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("makes a new one, says the old one stops at once, and shows it", async () => {
    keepAccessToken({ id: ID, accessToken: "old-token" }, TOKEN_OWNER);
    const { api, state } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    expect(dialog).toHaveTextContent("The current token stops working at once");
    expect(within(dialog).queryByTestId("keep-old-token")).toBeNull();
    await userEvent.click(await ready(dialog));
    const field = await within(dialog).findByTestId("access-token");
    await userEvent.click(within(field).getByRole("button", { name: "Show" }));
    expect(field).toHaveTextContent("new-token");
    expect(state.writes[0]).toMatchObject({
      verb: "access-token",
      body: { overlapSeconds: 0 },
    });
    // Not copied yet, so it stays on the page when the dialog closes.
    await userEvent.click(within(dialog).getByTestId("token-done"));
    expect(await screen.findByTestId("access-token-notice")).toBeVisible();
  });

  it("shows one token in the settings after a new one was made: the new one", async () => {
    keepAccessToken({ id: ID, accessToken: "old-token" }, TOKEN_OWNER);
    const { api } = engine(detailView(PUBLIC), { "access-token": minted });
    openDetail(api, "settings?section=access");
    await userEvent.click(await screen.findByTestId("action-token"));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(await ready(dialog));
    await userEvent.click(await within(dialog).findByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const field = screen.getByTestId("access-token");
    await userEvent.click(within(field).getByRole("button", { name: "Show" }));
    expect(field).toHaveTextContent("new-token");
    expect(screen.queryByText("old-token")).toBeNull();
  });

  it("does not ask again for a token that was copied in the dialog", async () => {
    const { api } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("access-token");
    markAccessTokenSaved(ID);
    await userEvent.click(within(dialog).getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("new-token");
  });

  it("can keep the old one for a day at a public address", async () => {
    const { api, state } = engine(detailView(PUBLIC), {
      "access-token": minted,
    });
    openDetail(api);
    const dialog = await choose("token");
    expect(dialog).toHaveTextContent("keeps working for 24 hours");
    await userEvent.click(within(dialog).getByTestId("keep-old-token"));
    expect(dialog).toHaveTextContent("The current token stops working at once");
    await userEvent.click(within(dialog).getByTestId("keep-old-token"));
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("access-token");
    expect(state.writes[0].body).toEqual({ overlapSeconds: 86400 });
  });

  it("never shows the replaced token when the new one got lost on the way", async () => {
    keepAccessToken({ id: ID, accessToken: "old-token" }, TOKEN_OWNER);
    const { api } = engine(detailView(), {
      "access-token": (s) => [200, s.detail],
    });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    expect(await within(dialog).findByTestId("token-lost")).toHaveTextContent(
      "Make another one",
    );
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("is on every tab of the deployment until the person has put it away", async () => {
    keepAccessToken({ id: ID, accessToken: "first-token" }, TOKEN_OWNER);
    const { api } = engine(detailView());
    openDetail(api, "logs");
    await screen.findByTestId("access-token-notice");
    await userEvent.click(screen.getByTestId("access-token-hide"));
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
  });

  it("is on screen while the first revision still builds", async () => {
    keepAccessToken({ id: ID, accessToken: "first-token" }, TOKEN_OWNER);
    const building = detailView({
      status: "building",
      revision: 1,
      liveRevision: null,
      url: null,
      operation: { action: "deploy", status: "building", revision: 1 },
      revisions: [],
    });
    renderDeployments(
      <DeployTracker id={ID} revision={1} onEdit={() => {}} />,
      { api: fakeApi({ get: vi.fn(async () => building) }) },
    );
    await waitFor(() =>
      expect(screen.getByTestId("deploy-tracker")).toHaveAttribute(
        "data-status",
        "building",
      ),
    );
    expect(screen.getByTestId("access-token-notice")).toBeInTheDocument();
  });

  it("asks before the page goes away until the token is copied", async () => {
    expect(leaving()).toBe(false);
    keepAccessToken({ id: ID, accessToken: "first-token" }, TOKEN_OWNER);
    expect(leaving()).toBe(true);

    vi.stubGlobal("isSecureContext", true);
    const user = userEvent.setup();
    renderDeployments(<AccessTokenNotice id={ID} />);
    await user.click(screen.getByRole("button", { name: "Copy access token" }));
    await waitFor(() => expect(leaving()).toBe(false));
    expect(screen.getByTestId("access-token-notice")).toBeInTheDocument();

    act(() => {
      keepAccessToken({ id: ID, accessToken: "second-token" }, TOKEN_OWNER);
    });
    expect(leaving()).toBe(true);
    act(() => forgetAllAccessTokens());
    expect(leaving()).toBe(false);
  });

  /** The server's rules at a public address: one current token, one from before. */
  function publicTokens({ lose = 0, ...overrides } = {}) {
    let current = "token-0";
    let previous = null;
    let until = null;
    let lost = lose;
    const seen = new Map();
    const show = (s) => {
      const { previousTokenExpiresAt, ...rest } = s.detail;
      s.detail = until ? { ...rest, previousTokenExpiresAt: until } : rest;
      return s.detail;
    };
    const made = engine(detailView({ ...PUBLIC, ...overrides }), {
      "access-token": (s) => {
        const { key, body } = s.writes.at(-1);
        const asked = JSON.stringify(body);
        if (seen.has(key))
          return seen.get(key) === asked
            ? [200, show(s)]
            : [409, { error: { code: "idempotency_conflict", message: "x" } }];
        seen.set(key, asked);
        const kept = body.overlapSeconds > 0;
        previous = kept ? current : null;
        until = kept
          ? new Date(Date.now() + body.overlapSeconds * 1000).toISOString()
          : null;
        current = `token-${seen.size}`;
        show(s);
        if (lost > 0) {
          lost -= 1;
          throw new TypeError("Failed to fetch");
        }
        return [202, { ...s.detail, accessToken: current }];
      },
    });
    return { ...made, accepts: (t) => t === current || t === previous };
  }
  const bodies = (state) => state.writes.map((write) => write.body);
  const CUT_OFF = /The access token from before, which .+, stops at once/;

  it("says that a second new token within a day cuts off programs on the first", async () => {
    const { api, state, accepts } = publicTokens();
    openDetail(api);
    let dialog = await choose("token");
    expect(dialog).not.toHaveTextContent(CUT_OFF);
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("access-token");
    await userEvent.click(within(dialog).getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(accepts("token-0")).toBe(true);

    dialog = await choose("token");
    const confirm = await ready(dialog);
    // Two tokens stop, and the text tells which is which.
    expect(dialog).toHaveTextContent("The current token stops working at once");
    expect(dialog).toHaveTextContent(
      "The access token from before, which the current one replaced, stops at once too.",
    );
    expect(dialog).not.toHaveTextContent("24 hours");
    expect(within(dialog).queryByTestId("keep-old-token")).toBeNull();
    await userEvent.click(confirm);
    await within(dialog).findByTestId("access-token");
    expect(bodies(state)).toEqual([
      { overlapSeconds: 86400 },
      { overlapSeconds: 0 },
    ]);
    expect(accepts("token-0")).toBe(false);
    expect(accepts("token-1")).toBe(false);
  });

  it("promises nothing for a day after a new token got lost on the way", async () => {
    const { api, state, accepts } = publicTokens({ lose: 1 });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("token-lost", undefined, SLOW);
    expect(accepts("token-0")).toBe(true);
    expect(dialog).toHaveTextContent(
      "The access token from before, which your programs use now, stops at once. If you do not make another token now, that one works until",
    );
    expect(dialog).not.toHaveTextContent("24 hours");
    expect(within(dialog).queryByTestId("keep-old-token")).toBeNull();
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("access-token");
    expect(state.writes.at(-1).body).toEqual({ overlapSeconds: 0 });
    expect(accepts("token-0")).toBe(false);
  });

  it("asks the server from the list too whether an earlier token still works", async () => {
    // A row does not carry it; only the deployment's own answer does.
    const { api } = publicTokens({
      previousTokenExpiresAt: new Date(Date.now() + 3600_000).toISOString(),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    const dialog = await choose("token");
    await ready(dialog);
    expect(dialog).toHaveTextContent(CUT_OFF);
    expect(within(dialog).queryByTestId("keep-old-token")).toBeNull();
  });

  it("makes one token for a double click", async () => {
    const { api, state } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    const confirm = await ready(dialog);
    act(() => {
      confirm.click();
      confirm.click();
    });
    await within(dialog).findByTestId("access-token");
    expect(state.writes).toHaveLength(1);
  });

  it("repeats exactly what was asked for when no answer comes", async () => {
    const { api, state } = publicTokens();
    let refuse;
    const send = api.rotateToken;
    api.rotateToken = vi.fn(send).mockImplementationOnce(async (...args) => {
      await send(...args);
      await new Promise((resolve) => {
        refuse = resolve;
      });
      throw new OmegaError({ state: OMEGA_STATE.UNAVAILABLE });
    });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    await waitFor(() => expect(state.writes).toHaveLength(1));
    expect(within(dialog).getByTestId("keep-old-token")).toBeDisabled();
    expect(dialog).toHaveTextContent("keeps working for 24 hours");
    await act(async () => refuse());
    await within(dialog).findByTestId("token-lost", undefined, SLOW);
    expect(state.writes).toHaveLength(2);
    expect(state.writes[1]).toEqual(state.writes[0]);
  });

  it("says that the token may have changed when no answer comes at all", async () => {
    keepAccessToken({ id: ID, accessToken: "token-0" }, TOKEN_OWNER);
    const { api, state } = publicTokens({ lose: 1 });
    const send = api.rotateToken;
    let silent = true;
    api.rotateToken = async (...args) => {
      const answer = await send(...args);
      if (silent) throw new OmegaError({ state: OMEGA_STATE.UNAVAILABLE });
      return answer;
    };
    openDetail(api);
    let dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    expect(
      await within(dialog).findByTestId("action-error", undefined, SLOW),
    ).toHaveTextContent("may have a new token all the same");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("access-token-notice")).toHaveTextContent(
      "this one may no longer work",
    );
    expect(screen.getByTestId("access-token-notice")).not.toHaveTextContent(
      "Copy it now",
    );

    // Trying again asks for the same token, and settles what happened.
    dialog = await choose("token");
    await ready(dialog);
    expect(dialog).toHaveTextContent(CUT_OFF);
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("action-error", undefined, SLOW);
    const tries = state.writes.length;
    silent = false;
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Try again" }),
    );
    await within(dialog).findByTestId("token-lost", undefined, SLOW);
    expect(state.writes[tries]).toEqual(state.writes[tries - 1]);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("says that a new token does not work when the restart with it failed", async () => {
    const { api, state } = publicTokens();
    const operation = { seq: 3, action: "token_rotation", revision: 2 };
    const send = api.rotateToken;
    api.rotateToken = async (...args) => ({
      ...(await send(...args)),
      operation: { ...operation, status: "deploying" },
    });
    const { queryClient } = openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    await within(dialog).findByTestId("access-token");
    markAccessTokenSaved(ID);
    await userEvent.click(within(dialog).getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("access-token-unused")).toBeNull();

    // Also when the next change has already begun by the time the page looks.
    state.detail = {
      ...state.detail,
      operation: { seq: 4, action: "deploy", revision: 3, status: "building" },
      history: [{ ...operation, outcome: "failed" }],
    };
    await act(() => queryClient.refetchQueries());
    const notice = await screen.findByTestId("access-token-unused");
    expect(notice).toHaveTextContent("The new access token does not work");
    expect(notice).toHaveTextContent("The token from before still works");
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    expect(leaving()).toBe(false);
  });

  it("stays on screen when its row leaves the filtered list", async () => {
    // "Live" would keep the row: the revision serves while the change runs.
    const { api } = engine(detailView({ status: "failed" }), {
      "access-token": (s) => {
        s.detail = { ...s.detail, status: "deploying" };
        return minted(s);
      },
    });
    renderDeployments(<DeploymentsListPage />, { api });
    fireEvent.change(await screen.findByTestId("deployments-status-filter"), {
      target: { value: "failed" },
    });
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    // Behind the dialog, not one row is left that this filter shows.
    await screen.findByTestId("deployments-no-results");
    const field = within(screen.getByRole("dialog")).getByTestId(
      "access-token",
    );
    await userEvent.click(within(field).getByRole("button", { name: "Show" }));
    expect(field).toHaveTextContent("new-token");

    // Closed without copying, it is above the list, with its agent's name.
    await userEvent.click(screen.getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("access-token-notice")).toHaveTextContent(
      "Access token of greeter",
    );
  });

  it("is never in a session recording: not masked, shown or after a failed copy", async () => {
    vi.stubGlobal("isSecureContext", false);
    const { api } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(await ready(dialog));
    const field = await within(dialog).findByTestId("access-token");
    const blocked = [
      dialog,
      field,
      screen.getAllByTestId("access-token-notice"),
    ];
    for (const element of blocked.flat()) {
      expect(element).toHaveClass(REPLAY_BLOCK_CLASS);
      expect(element).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE);
    }
    await userEvent.click(
      within(field).getByRole("button", { name: "Copy access token" }),
    );
    expect(field).toHaveTextContent("new-token");
    expect(field).toHaveClass(REPLAY_BLOCK_CLASS);
    for (const node of screen.getAllByText("new-token"))
      expect(node.closest(REPLAY_BLOCK_SELECTOR)).not.toBeNull();
  });
});

describe("Actions from a filtered list", () => {
  it.each([
    ["pause", "live", { suspended: { at: minutesAgo(0) } }],
    // "Live" would keep the row: the revision serves until the restart is over.
    ["restart", "failed", { status: "deploying" }],
  ])(
    "shows how a %s ends although the row is gone",
    async (kind, status, to) => {
      const { api, state } = engine(detailView({ status }));
      let end;
      api[kind] = vi.fn(async () => {
        state.detail = { ...state.detail, ...to };
        await new Promise((resolve) => {
          end = resolve;
        });
        throw new OmegaError({
          state: OMEGA_STATE.ERROR,
          status: 500,
          message: "It did not finish.",
        });
      });
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      fireEvent.change(await screen.findByTestId("deployments-status-filter"), {
        target: { value: status },
      });
      const dialog = await choose(kind);
      await userEvent.click(within(dialog).getByTestId(`confirm-${kind}`));
      await act(() => queryClient.refetchQueries());
      await screen.findByTestId("deployments-no-results");
      await act(async () => end());
      expect(
        await within(screen.getByRole("dialog")).findByTestId("action-error"),
      ).toHaveTextContent("It did not finish.");
    },
  );
});
