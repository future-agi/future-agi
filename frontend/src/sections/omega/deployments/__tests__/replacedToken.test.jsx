// A person keeps the token they made on the page while somebody else, or they
// themselves in another tab, make a newer one: the page must not go on offering
// a token that no call is answered with.
import React from "react";
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import AccessTokenNotice from "../components/AccessTokenNotice";
import {
  accessTokenEntry,
  hideAccessToken,
  heldAccessToken,
  keepAccessToken,
  markAccessTokenSaved,
  resetAccessTokensForTests,
} from "../lib/accessTokens";
import { absoluteTime } from "../lib/format";
import {
  ID,
  TOKEN_OWNER,
  clearSignIn,
  detailView,
  fakeApi,
  renderDeployments,
  signInAs,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner", authenticated: true }));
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

const UNTIL = new Date(Date.now() + 20 * 3600_000).toISOString();
const operation = (seq, action, status) => ({
  seq,
  action,
  status,
  revision: 2,
});
const past = (...list) =>
  list.map(([seq, action, outcome]) => ({ seq, action, outcome, revision: 2 }));
/** The person's own token: made in change 4, which is live. */
const mint = () =>
  keepAccessToken(
    {
      id: ID,
      accessToken: "their-token",
      operation: operation(4, "token_rotation", "deploying"),
    },
    TOKEN_OWNER,
  );
/** What the server says of the deployment later, without a token. */
const read = (detail) => keepAccessToken({ id: ID, ...detail }, TOKEN_OWNER);
const entry = () => accessTokenEntry(ID, TOKEN_OWNER);

const show = () =>
  renderDeployments(<AccessTokenNotice id={ID} name="greeter" />);

const leavingIsAsked = () => {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  Object.assign(auth, { role: "Owner", user: { id: TOKEN_OWNER.userId } });
  signInAs(TOKEN_OWNER);
  mint();
});

afterEach(() => {
  resetAccessTokensForTests();
  clearSignIn();
});

const OWN = [4, "token_rotation", "live"];
const NEWER = [5, "token_rotation", "live"];
const FAILED = [5, "token_rotation", "failed"];

describe("A token that was made on this page", () => {
  it.each([
    ["its own change ended", { history: past(OWN) }],
    [
      "the agent was deployed and restarted since",
      { history: past(OWN, [5, "deploy", "live"], [6, "restart", "failed"]) },
    ],
    [
      "a newer one waits for its restart, and the old one works until then",
      {
        operation: operation(5, "token_rotation", "deploying"),
        history: past(OWN),
        previousTokenExpiresAt: UNTIL,
      },
    ],
    [
      "an answer is older than the token",
      { history: past([3, "token_rotation", "live"]) },
    ],
  ])("is offered as before when %s", (_, detail) => {
    read(detail);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("their-token");
    show();
    expect(screen.getByTestId("access-token-notice")).toHaveTextContent(
      "Copy it now and keep it safe",
    );
  });

  it.each([
    ["a newer one went live", { history: past(OWN, NEWER) }],
    [
      "a newer one was made that ends the old one at once",
      {
        operation: operation(5, "token_rotation", "deploying"),
        history: past(OWN),
      },
    ],
    [
      "two newer ones were made: only the last but one still works",
      {
        history: past(OWN, NEWER, [6, "token_rotation", "live"]),
        previousTokenExpiresAt: UNTIL,
      },
    ],
    [
      "a second newer one is on its way",
      {
        operation: operation(6, "token_rotation", "deploying"),
        history: past(OWN, NEWER),
        previousTokenExpiresAt: UNTIL,
      },
    ],
  ])("is not offered any more when %s", (_, detail) => {
    expect(leavingIsAsked()).toBe(true);
    read(detail);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    // It is of no use, so leaving the page loses nothing.
    expect(leavingIsAsked()).toBe(false);
    // An answer that was on its way before does not bring it back.
    read({ history: past(OWN) });
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("is offered with a warning when a newer one failed: it may have ended this one", () => {
    read({ history: past(OWN, FAILED) });
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("their-token");
    show();
    expect(screen.getByTestId("access-token-notice")).toHaveTextContent(
      "this one may no longer work",
    );
  });

  it("gives way to the next one the person makes here", () => {
    read({ operation: operation(5, "token_rotation", "deploying") });
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    // The answer to their own click comes after a read that knew of it.
    keepAccessToken(
      {
        id: ID,
        accessToken: "their-next-token",
        operation: operation(5, "token_rotation", "deploying"),
      },
      TOKEN_OWNER,
    );
    read({ history: past(OWN, NEWER) });
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("their-next-token");
  });
});

describe("What the page says", () => {
  it("says until when it works, and still shows it", () => {
    read({ history: past(OWN, NEWER), previousTokenExpiresAt: UNTIL });
    show();
    const notice = screen.getByTestId("access-token-notice");
    expect(notice).toHaveTextContent(
      `This one works until ${absoluteTime(UNTIL)}.`,
    );
    expect(within(notice).getByTestId("access-token")).toBeInTheDocument();
    // The time is over, or somebody ended it: the server names none any more.
    act(() => {
      read({ history: past(OWN, NEWER) });
    });
    expect(screen.queryByTestId("access-token")).toBeNull();
    expect(screen.getByTestId("access-token-replaced")).toBeInTheDocument();
  });

  it("says so too after it was copied and put away: programs may send it", async () => {
    markAccessTokenSaved(ID);
    hideAccessToken(ID);
    show();
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
    act(() => {
      read({ history: past(OWN, NEWER) });
    });
    const notice = screen.getByTestId("access-token-replaced");
    expect(notice).toHaveTextContent(
      "The access token of greeter you got on this page no longer works",
    );
    await userEvent.click(
      within(notice).getByRole("button", { name: "Close" }),
    );
    expect(screen.queryByTestId("access-token-replaced")).toBeNull();
    expect(entry()).toBeNull();
  });

  it("notices it on the open page with the next reading of the deployment", async () => {
    const api = fakeApi(detailView({ history: past(OWN) }));
    const { queryClient } = renderDeployments(<DeploymentDetailPage />, {
      api,
      route: `/dashboard/deployments/${ID}`,
    });
    expect(await screen.findByTestId("access-token-notice")).toBeVisible();
    // A colleague makes a new token.
    api.get.mockImplementation(async () =>
      keepAccessToken(detailView({ history: past(OWN, NEWER) }), TOKEN_OWNER),
    );
    await act(() => queryClient.refetchQueries());
    expect(await screen.findByTestId("access-token-replaced")).toBeVisible();
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
  });
});
