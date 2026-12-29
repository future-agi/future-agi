import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { deploymentKeys } from "../api/queries";
import { pill } from "../components/StatusChip";
import {
  ID,
  LAST_RESORT,
  detailView,
  fakeApi,
  realApi,
  renderDeployments,
  summaryOf,
} from "./helpers";
import { failRefetch, refetchErrors } from "./refetchFailure";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: DeploymentsListPage } = await import("../DeploymentsListPage");
const { errorCopy } = await import("../components/DeploymentErrorState");

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("Deployments list", () => {
  it("links the deployment name without a second row tab stop (FA-DEP-UX-06)", async () => {
    renderDeployments(<DeploymentsListPage />);
    const [row] = await screen.findAllByTestId("deployment-row");
    const link = within(row).getByRole("link", { name: "greeter" });
    expect(link).toHaveAttribute("href", `/dashboard/deployments/${ID}`);
    expect(link.tabIndex).toBe(0);
    expect(row.tabIndex).toBe(-1);
    await userEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/deployments/${ID}`,
    );
  });

  it("keeps one card tab stop and a non-shrinking status on narrow screens (FA-DEP-UX-06/07)", async () => {
    const original = window.matchMedia;
    window.matchMedia = (query) => ({
      matches: /max-width/.test(query),
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    });
    try {
      renderDeployments(<DeploymentsListPage />);
      const [card] = await screen.findAllByTestId("deployment-row");
      const link = within(card).getByRole("link", { name: "greeter" });
      expect(link).toHaveAttribute("href", `/dashboard/deployments/${ID}`);
      expect(link.tabIndex).toBe(-1);
      expect(card.tabIndex).toBe(0);
      // A name too long for the card goes on in a second line.
      expect(link).not.toHaveStyle({ whiteSpace: "nowrap" });
      expect(within(card).getByTestId("deployment-status")).toHaveStyle({
        flexShrink: "0",
      });
    } finally {
      window.matchMedia = original;
    }
  });

  it("bounds only status pills and gives their ellipsized labels a title (FA-DEP-UX-07)", async () => {
    renderDeployments(<DeploymentsListPage />);
    const [row] = await screen.findAllByTestId("deployment-row");
    // HealthChip and QuietTag share pill, but must not inherit clipping.
    expect(pill).not.toHaveProperty("maxWidth");
    expect(pill).not.toHaveProperty("overflow");
    expect(within(row).getByTestId("deployment-status")).toHaveStyle({
      maxWidth: "100%",
      overflow: "hidden",
    });
    const label = within(row).getByText("Running on this host");
    expect(label).toHaveStyle({ overflow: "hidden", textOverflow: "ellipsis" });
    expect(label).toHaveAttribute("title", "Running on this host");
  });

  it("shows name, status, live revision, URL and update time for each deployment", async () => {
    const building = summaryOf(
      detailView({
        id: "dep-ffffffffffffffff",
        name: "triage",
        status: "building",
        revision: 1,
        liveRevision: null,
        url: null,
        studioUrl: null,
      }),
    );
    const api = fakeApi({
      list: vi.fn(async () => [summaryOf(detailView()), building]),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    const rows = await screen.findAllByTestId("deployment-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("greeter")).toBeInTheDocument();
    // Only this host can reach it (EE urlReach "deployment-host"): "Running
    // on this host", and its address as text, never a link (DEMO-FIX-2 item 1).
    expect(within(rows[0]).getByTestId("deployment-status")).toHaveTextContent(
      "Running on this host",
    );
    expect(within(rows[0]).getByText("Revision 2")).toBeInTheDocument();
    const url = within(rows[0]).getByTestId("deployment-url");
    expect(url).toHaveTextContent("127.0.0.1:55408");
    expect(url.tagName).not.toBe("A");
    expect(url).not.toHaveAttribute("href");
    expect(url).toHaveAttribute(
      "title",
      "Reachable from the deployment host only.",
    );
    expect(within(rows[0]).getByText("2 min ago")).toBeInTheDocument();
    expect(within(rows[1]).getByTestId("deployment-status")).toHaveTextContent(
      "Building",
    );
    expect(within(rows[1]).queryByTestId("deployment-url")).toBeNull();
  });

  it("has no link to a host-only deployment's address anywhere in the list, at either width (0 Live links that open a key page)", async () => {
    const original = window.matchMedia;
    for (const width of [1280, 390]) {
      window.matchMedia = (query) => ({
        matches: width < 900 && /max-width/.test(query),
        media: query,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
      });
      const { unmount } = renderDeployments(<DeploymentsListPage />);
      await screen.findAllByTestId("deployment-row");
      const links = [...document.querySelectorAll("a[href]")].map((a) =>
        a.getAttribute("href"),
      );
      expect(
        links.filter((href) => /127\.0\.0\.1|localhost/.test(href)),
      ).toEqual([]);
      expect(screen.queryByText("Live", { exact: true })).toBeNull();
      unmount();
    }
    window.matchMedia = original;
  });

  it("still says Live and links the address of a deployment with a network address", async () => {
    const remote = summaryOf(
      detailView({
        url: "https://greeter.agents.example.com",
        studioUrl: "https://greeter.agents.example.com/",
        urlReach: "network",
        urlNote: null,
      }),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({ list: vi.fn(async () => [remote]) }),
    });
    const [row] = await screen.findAllByTestId("deployment-row");
    expect(within(row).getByTestId("deployment-status")).toHaveTextContent(
      "Live",
    );
    expect(within(row).getByTestId("deployment-url")).toHaveAttribute(
      "href",
      "https://greeter.agents.example.com",
    );
  });

  it("judges a reply without urlReach (an older EE) by its address: loopback is host-only", async () => {
    const {
      urlReach: _reach,
      urlNote: _note,
      ...older
    } = summaryOf(detailView());
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({ list: vi.fn(async () => [older]) }),
    });
    const [row] = await screen.findAllByTestId("deployment-row");
    expect(within(row).getByTestId("deployment-status")).toHaveTextContent(
      "Running on this host",
    );
    expect(within(row).getByTestId("deployment-url")).not.toHaveAttribute(
      "href",
    );
  });

  it("opens a deployment's page from its row", async () => {
    renderDeployments(<DeploymentsListPage />);
    await userEvent.click((await screen.findAllByTestId("deployment-row"))[0]);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/deployments/${ID}`,
    );
  });

  it("is empty with one way forward when nothing is deployed", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({ list: vi.fn(async () => []) }),
    });
    const empty = await screen.findByTestId("deployments-empty");
    expect(empty).toHaveTextContent("No deployments yet");
    await userEvent.click(within(empty).getByTestId("new-deployment"));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/deployments/new",
    );
  });

  it("shows a malformed deployment list as an error, never No deployments yet", async () => {
    const api = fakeApi({
      list: vi.fn().mockRejectedValue(
        new OmegaError({
          state: "error",
          status: 200,
          code: "malformed_response",
        }),
      ),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    const error = await screen.findByTestId("deployment-error-state");
    expect(error).toHaveTextContent(LAST_RESORT);
    expect(screen.queryByText("No deployments yet")).not.toBeInTheDocument();
    expect(screen.queryByTestId("deployments-empty")).not.toBeInTheDocument();
    expect(api.list).toHaveBeenCalledTimes(1);
    api.list.mockResolvedValue([]);
    await userEvent.click(
      within(error).getByRole("button", { name: "Try again" }),
    );
    expect(await screen.findByTestId("deployments-empty")).toBeInTheDocument();
  });

  it("does not offer New deployment when the first list read fails", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({
        list: vi.fn().mockRejectedValue(refetchErrors[0]),
      }),
    });
    expect(
      await screen.findByTestId("deployment-error-state"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("deployments-empty")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "New deployment" }),
    ).not.toBeInTheDocument();
  });

  it("says when the rows are old because the list cannot be read again", async () => {
    const api = fakeApi();
    const { queryClient } = renderDeployments(<DeploymentsListPage />, { api });
    expect(await screen.findByTestId("deployment-row")).toBeInTheDocument();
    expect(screen.queryByTestId("deployments-stale")).toBeNull();
    const rows = await api.list.mock.results[0].value;
    await failRefetch(
      queryClient,
      deploymentKeys.list(workspace.currentWorkspaceId),
      api.list,
      refetchErrors[1],
    );
    const stale = await screen.findByTestId("deployments-stale");
    expect(stale).toHaveTextContent(
      /^Could not refresh the deployments\. This is the list as it was at .*\d.*\./,
    );
    // The rows stay, and one press reads them again. The button keeps the
    // keyboard's place meanwhile, and a second press asks for nothing more.
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
    const asked = api.list.mock.calls.length;
    let answer;
    api.list.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = () => resolve(rows);
        }),
    );
    const again = within(stale).getByRole("button");
    await userEvent.click(again);
    await userEvent.click(again);
    expect(api.list).toHaveBeenCalledTimes(asked + 1);
    expect(again).toHaveFocus();
    answer();
    await waitFor(() =>
      expect(screen.queryByTestId("deployments-stale")).toBeNull(),
    );
  });

  it("shows the expired sign-in banner with Reload page when refresh fails on an open list", async () => {
    const api = fakeApi();
    const { queryClient } = renderDeployments(<DeploymentsListPage />, { api });
    expect(await screen.findByTestId("deployment-row")).toBeInTheDocument();
    await failRefetch(
      queryClient,
      deploymentKeys.list(workspace.currentWorkspaceId),
      api.list,
      new OmegaError({
        state: "unavailable",
        status: null,
        code: "network_error",
        signInExpired: true,
      }),
    );
    const banner = await screen.findByTestId("deployments-stale");
    expect(banner).toHaveTextContent("Your sign-in to this site has expired");
    expect(banner).toHaveTextContent("Reload the page to sign in again");
    expect(
      within(banner).getByRole("button", { name: "Reload page" }),
    ).toBeInTheDocument();
    expect(
      within(banner).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
    expect(screen.getByTestId("deployment-row")).toBeInTheDocument();
  });

  it.each(refetchErrors)(
    "keeps New deployment available after an empty list's $code refetch failure",
    async (error) => {
      const api = fakeApi({ list: vi.fn().mockResolvedValue([]) });
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      expect(
        await screen.findByTestId("deployments-empty"),
      ).toBeInTheDocument();
      await failRefetch(
        queryClient,
        deploymentKeys.list(workspace.currentWorkspaceId),
        api.list,
        error,
      );
      expect(
        await screen.findByTestId("deployment-error-state"),
      ).toHaveTextContent(errorCopy(error).description);
      expect(screen.queryByTestId("deployments-empty")).not.toBeInTheDocument();
      await userEvent.click(
        screen.getByRole("button", { name: "New deployment" }),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/deployments/new",
      );
    },
  );

  it("shows a credentials error instead of silently omitting Secrets and can retry", async () => {
    const api = fakeApi({
      credentials: vi.fn().mockRejectedValue(
        new OmegaError({
          state: "error",
          status: null,
          code: "malformed_response",
        }),
      ),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    const error = await screen.findByTestId("deployment-error-state");
    expect(error).toHaveTextContent(LAST_RESORT);
    expect(await screen.findAllByTestId("deployment-row")).toHaveLength(1);
    expect(screen.queryByText("No deployments yet")).not.toBeInTheDocument();
    expect(api.credentials).toHaveBeenCalledTimes(1);
    api.credentials.mockResolvedValue([]);
    await userEvent.click(
      within(error).getByRole("button", { name: "Try again" }),
    );
    expect(await screen.findByTestId("open-secrets")).toBeInTheDocument();
    expect(
      screen.queryByTestId("deployment-error-state"),
    ).not.toBeInTheDocument();
  });

  it.each(refetchErrors)(
    "replaces a successful empty deployment list with the error after a $code refetch failure",
    async (error) => {
      const api = fakeApi({ list: vi.fn().mockResolvedValue([]) });
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      expect(await screen.findByTestId("deployments-empty")).toHaveTextContent(
        "No deployments yet",
      );
      await failRefetch(
        queryClient,
        deploymentKeys.list(workspace.currentWorkspaceId),
        api.list,
        error,
      );
      expect(
        await screen.findByTestId("deployment-error-state"),
      ).toHaveTextContent(errorCopy(error).description);
      expect(screen.queryByTestId("deployments-empty")).not.toBeInTheDocument();
      expect(screen.queryByText("No deployments yet")).not.toBeInTheDocument();
    },
  );

  it.each(refetchErrors)(
    "keeps cached deployment rows after a $code refetch failure",
    async (error) => {
      const api = fakeApi();
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      expect(await screen.findAllByTestId("deployment-row")).toHaveLength(1);
      await failRefetch(
        queryClient,
        deploymentKeys.list(workspace.currentWorkspaceId),
        api.list,
        error,
      );
      await waitFor(() => {
        expect(screen.getByTestId("deployment-row")).toHaveTextContent(
          "greeter",
        );
        expect(
          screen.queryByTestId("deployment-error-state"),
        ).not.toBeInTheDocument();
        expect(
          screen.queryByTestId("deployments-empty"),
        ).not.toBeInTheDocument();
      });
    },
  );

  it.each(refetchErrors)(
    "shows the credentials error after an empty vault's $code refetch failure",
    async (error) => {
      const api = fakeApi();
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      expect(await screen.findByTestId("open-secrets")).toBeInTheDocument();
      expect(await screen.findAllByTestId("deployment-row")).toHaveLength(1);
      await failRefetch(
        queryClient,
        deploymentKeys.credentials(workspace.currentWorkspaceId),
        api.credentials,
        error,
      );
      expect(
        await screen.findByTestId("deployment-error-state"),
      ).toHaveTextContent(errorCopy(error).description);
      expect(screen.queryByText("No secrets yet")).not.toBeInTheDocument();
      expect(screen.queryByTestId("deployments-empty")).not.toBeInTheDocument();
      expect(screen.getByTestId("deployment-row")).toHaveTextContent("greeter");
    },
  );

  it.each(refetchErrors)(
    "keeps Secrets available without an error tile after a populated vault's $code refetch failure",
    async (error) => {
      const api = fakeApi({
        credentials: vi.fn().mockResolvedValue([
          {
            credentialId: "cred_existing",
            name: "EXISTING_KEY",
            status: "active",
          },
        ]),
      });
      const { queryClient } = renderDeployments(<DeploymentsListPage />, {
        api,
      });
      expect(await screen.findByTestId("open-secrets")).toBeInTheDocument();
      await failRefetch(
        queryClient,
        deploymentKeys.credentials(workspace.currentWorkspaceId),
        api.credentials,
        error,
      );
      await waitFor(() => {
        expect(screen.getByTestId("open-secrets")).toBeInTheDocument();
        expect(
          screen.queryByTestId("deployment-error-state"),
        ).not.toBeInTheDocument();
      });
      await userEvent.click(screen.getByTestId("open-secrets"));
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/deployments/secrets",
      );
    },
  );

  it("names EE's refusal of delegated sessions instead of blaming the role", async () => {
    const api = fakeApi({
      list: vi.fn(async () => {
        throw new OmegaError({
          state: "refused",
          status: 403,
          code: "host_delegation_scope_denied",
        });
      }),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    expect(
      await screen.findByText("Deployments can't be opened in this workspace"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("deployment-row")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "New deployment" }),
    ).not.toBeInTheDocument();
  });

  it("says when deployments are switched off, in EE's words", async () => {
    const api = fakeApi({
      list: vi.fn(async () => {
        throw new OmegaError({
          state: "unavailable",
          status: 503,
          code: "deployments_unavailable",
          message: "Project deployments are off on this control plane.",
        });
      }),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    expect(
      await screen.findByText("Deployments aren't enabled here"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Project deployments are off on this control plane."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "New deployment" }),
    ).not.toBeInTheDocument();
  });

  it("says the account is throttled at once, without retrying first", async () => {
    const api = fakeApi({
      list: vi.fn(async () => {
        throw new OmegaError({
          state: "unavailable",
          status: null,
          code: "session_exchange_throttled",
          message:
            "Your account opened Omega too many times in the last minute. Try again in a few seconds.",
        });
      }),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    expect(
      await screen.findByText(
        "Your account opened Omega too many times in the last minute. Try again in a few seconds.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Omega isn't responding")).toBeInTheDocument();
    expect(api.list).toHaveBeenCalledTimes(1);
  });

  it("waits for the Omega session and shows its refusal", async () => {
    Object.assign(session, {
      state: "refused",
      code: "viewer",
      message: "Viewers cannot use Omega.",
    });
    const api = fakeApi();
    renderDeployments(<DeploymentsListPage />, { api });
    expect(
      await screen.findByText("Viewers cannot use Omega."),
    ).toBeInTheDocument();
    expect(api.list).not.toHaveBeenCalled();
  });

  it("filters deployments by search and status and clears filters back to the full list", async () => {
    const building = summaryOf(
      detailView({
        id: "dep-ffffffffffffffff",
        name: "triage-bot",
        status: "building",
        revision: 1,
        liveRevision: null,
        url: null,
        studioUrl: null,
      }),
    );
    const stopped = summaryOf(
      detailView({
        id: "dep-eeeeeeeeeeeeeeee",
        name: "nightly-indexer",
        status: "stopped",
      }),
    );
    const api = fakeApi({
      list: vi.fn(async () => [summaryOf(detailView()), building, stopped]),
    });
    renderDeployments(<DeploymentsListPage />, { api });
    expect(await screen.findAllByTestId("deployment-row")).toHaveLength(3);

    const search = screen.getByTestId("deployments-search");
    await userEvent.type(search, "triage");
    expect(screen.getAllByTestId("deployment-row")).toHaveLength(1);
    expect(screen.getByTestId("deployment-row")).toHaveTextContent(
      "triage-bot",
    );

    await userEvent.type(search, "-missing");
    expect(screen.getByTestId("deployments-no-results")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("deployments-clear-filters"));
    expect(screen.getAllByTestId("deployment-row")).toHaveLength(3);

    const statusSelect = screen.getByRole("combobox", {
      name: "Filter by status",
    });
    await userEvent.click(statusSelect);
    await userEvent.click(screen.getByRole("option", { name: "Stopped" }));
    expect(screen.getAllByTestId("deployment-row")).toHaveLength(1);
    expect(screen.getByTestId("deployment-row")).toHaveTextContent(
      "nightly-indexer",
    );
  });

  it.each(["loading", "error", "empty"])(
    "shows the real list whatever ?state=%s in the address says",
    async (state) => {
      renderDeployments(<DeploymentsListPage />, {
        api: fakeApi(),
        route: `/dashboard/deployments?state=${state}`,
      });
      expect(await screen.findByTestId("deployment-row")).toBeInTheDocument();
      expect(screen.queryByTestId("deployments-empty")).toBeNull();
    },
  );
});

// Each answer goes through the real client (fetch, the shared Omega client,
// OmegaError), so the page shows what a customer reads for that answer.
describe("Deployments list errors read from Omega's answers", () => {
  const SIGN_IN =
    "Future AGI couldn't confirm your sign-in with Omega. Try again in a moment. If it keeps happening, contact Future AGI support.";
  const NO_SECRETS = [200, { credentials: [] }];

  // The vault has no secrets. The list route gives `list.answer`, which a
  // test may change, and counts its reads.
  function answering(status, body) {
    const list = { answer: [status, body], reads: 0 };
    list.api = realApi((route) => {
      if (route === "/workspace/credentials") return NO_SECRETS;
      list.reads += 1;
      return list.answer;
    }).api;
    return list;
  }

  it("says what to do next when Omega's answer brings no words of its own, and Try again asks again", async () => {
    const list = answering(500, {});
    renderDeployments(<DeploymentsListPage />, { api: list.api });
    const error = await screen.findByTestId("deployment-error-state");
    expect(error).toHaveTextContent(
      "Deployments couldn't complete this request",
    );
    expect(error).toHaveTextContent(LAST_RESORT);
    expect(error).not.toHaveTextContent(
      "Omega could not complete the request.",
    );
    list.answer = [200, { deployments: [] }];
    await userEvent.click(
      within(error).getByRole("button", { name: "Try again" }),
    );
    expect(await screen.findByTestId("deployments-empty")).toBeInTheDocument();
  });

  it("shows Omega's own words when its answer brings them", async () => {
    const list = answering(500, {
      error: {
        code: "request_failed",
        message: "The build queue is full. Try again in a minute.",
      },
    });
    renderDeployments(<DeploymentsListPage />, { api: list.api });
    const error = await screen.findByTestId("deployment-error-state");
    expect(error).toHaveTextContent(
      "Deployments couldn't complete this request",
    );
    expect(error).toHaveTextContent(
      "The build queue is full. Try again in a minute.",
    );
    expect(error).not.toHaveTextContent("contact Future AGI support");
  });

  // The sign-in copy says to try again in a moment, so its action asks Omega
  // again.
  async function expectSignInCopy(list) {
    renderDeployments(<DeploymentsListPage />, { api: list.api });
    const error = await screen.findByTestId("deployment-error-state");
    expect(error).toHaveTextContent("Omega couldn't confirm your sign-in");
    expect(error).toHaveTextContent(SIGN_IN);
    expect(
      within(error).queryByRole("button", { name: "Reload" }),
    ).not.toBeInTheDocument();
    const before = list.reads;
    await userEvent.click(
      within(error).getByRole("button", { name: "Try again" }),
    );
    await waitFor(() => expect(list.reads).toBeGreaterThan(before));
  }

  it("keeps the sign-in copy and Try again for EE's 403 unauthenticated", async () => {
    const list = answering(403, {
      schemaVersion: "omega-workspace-deployments/v1",
      error: {
        code: "unauthenticated",
        message: "A current signed-in workspace is required.",
      },
    });
    await expectSignInCopy(list);
  });

  it("keeps the sign-in copy and Try again for the gateway's 401 omega_assertion_rejected", async () => {
    const list = answering(401, { error: "omega_assertion_rejected" });
    await expectSignInCopy(list);
  });
});
