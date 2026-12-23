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

import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
import AccessTokenNotice from "../components/AccessTokenNotice";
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
  detailView,
  fakeApi,
  realApi,
  renderDeployments,
  summaryOf,
} from "./helpers";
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
  const state = { detail, writes: [] };
  const { api } = realApi((route, init = {}) => {
    const method = String(init.method || "GET").toUpperCase();
    const path = route.split("?")[0];
    if (path === "/workspace/credentials") return [200, { credentials: [] }];
    if (method === "GET" && path === "/workspace/deployments") {
      const { stopped, suspended, deletion } = state.detail || {};
      return [
        200,
        {
          deployments: state.detail
            ? [{ ...summaryOf(state.detail), stopped, suspended, deletion }]
            : [],
        },
      ];
    }
    if (method === "GET" && path === `/workspace/deployments/${ID}`)
      return state.detail
        ? [200, state.detail]
        : [404, { error: { code: "not_found", message: "Not found." } }];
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
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  resetAccessTokensForTests();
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
    expect(notice).toHaveTextContent("resume it and then pause it");
    expect(notice).not.toHaveTextContent("answers no calls");
    await userEvent.click(within(notice).getByTestId("notice-resume"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("it can be changed");
    expect(dialog).not.toHaveTextContent("answers calls again");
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

  it("offers a member nothing the server would refuse, and names whom to ask", async () => {
    auth.role = "Member";
    const { api } = engine(paused());
    openDetail(api, "settings");
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(
      "Ask a workspace owner or admin to start it again.",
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

  it("keeps a deployment whose delete failed, with the reason", async () => {
    const { api } = engine(
      detailView({
        deletion: { status: "failed", error: "A data volume is in use." },
      }),
    );
    renderDeployments(<DeploymentsListPage />, { api });
    const failed = await screen.findByTestId("delete-failed");
    expect(failed).toHaveTextContent("Not fully deleted");
    expect(failed).toHaveAttribute("title", "A data volume is in use.");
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
      "deletes its revisions, settings, stored runs and files for good",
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
});

describe("Access token", () => {
  const minted = (s) => [202, { ...s.detail, accessToken: "new-token" }];

  it("makes a new one, says the old one stops at once, and shows it", async () => {
    keepAccessToken({ id: ID, accessToken: "old-token" });
    const { api, state } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    expect(dialog).toHaveTextContent("The current token stops working at once");
    expect(within(dialog).queryByTestId("keep-old-token")).toBeNull();
    await userEvent.click(within(dialog).getByTestId("confirm-token"));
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

  it("does not ask again for a token that was copied in the dialog", async () => {
    const { api } = engine(detailView(), { "access-token": minted });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(within(dialog).getByTestId("confirm-token"));
    await within(dialog).findByTestId("access-token");
    markAccessTokenSaved(ID);
    await userEvent.click(within(dialog).getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
    expect(heldAccessToken(ID)).toBe("new-token");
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
    await userEvent.click(within(dialog).getByTestId("confirm-token"));
    await within(dialog).findByTestId("access-token");
    expect(state.writes[0].body).toEqual({ overlapSeconds: 86400 });
  });

  it("never shows the replaced token when the new one got lost on the way", async () => {
    keepAccessToken({ id: ID, accessToken: "old-token" });
    const { api } = engine(detailView(), {
      "access-token": (s) => [200, s.detail],
    });
    openDetail(api);
    const dialog = await choose("token");
    await userEvent.click(within(dialog).getByTestId("confirm-token"));
    expect(await within(dialog).findByTestId("token-lost")).toHaveTextContent(
      "Make another one",
    );
    expect(heldAccessToken(ID)).toBeNull();
  });

  it("is on every tab of the deployment until the person has put it away", async () => {
    keepAccessToken({ id: ID, accessToken: "first-token" });
    const { api } = engine(detailView());
    openDetail(api, "logs");
    await screen.findByTestId("access-token-notice");
    await userEvent.click(screen.getByTestId("access-token-hide"));
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
  });

  it("is on screen while the first revision still builds", async () => {
    keepAccessToken({ id: ID, accessToken: "first-token" });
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
    keepAccessToken({ id: ID, accessToken: "first-token" });
    expect(leaving()).toBe(true);

    vi.stubGlobal("isSecureContext", true);
    const user = userEvent.setup();
    renderDeployments(<AccessTokenNotice id={ID} />);
    await user.click(screen.getByRole("button", { name: "Copy access token" }));
    await waitFor(() => expect(leaving()).toBe(false));
    expect(screen.getByTestId("access-token-notice")).toBeInTheDocument();

    act(() => {
      keepAccessToken({ id: ID, accessToken: "second-token" });
    });
    expect(leaving()).toBe(true);
    act(() => forgetAllAccessTokens());
    expect(leaving()).toBe(false);
  });
});
