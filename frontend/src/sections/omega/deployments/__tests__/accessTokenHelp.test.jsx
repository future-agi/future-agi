// A first deploy from the command line may end without showing the access
// token. The page then has to say how a person gets one, and what that does.
import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import CallExample from "../components/CallExample";
import {
  forgetAccessToken,
  hideAccessToken,
  keepAccessToken,
  resetAccessTokensForTests,
} from "../lib/accessTokens";
import {
  ID,
  TOKEN_OWNER,
  clearSignIn,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
  signInAs,
} from "./helpers";
import { workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner", authenticated: true }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const agent = (over) =>
  detailView({
    revisions: [
      revisionView(2, { status: "live", entries: [{ name: "triage" }] }),
    ],
    ...over,
  });
const open = (over, api = fakeApi()) =>
  renderDeployments(<CallExample deployment={agent(over)} />, { api });
const help = () => screen.queryByTestId("access-token-help");
const newToken = () => screen.getByTestId("access-token-help-new");
const hold = () =>
  keepAccessToken({ id: ID, accessToken: "their-token" }, TOKEN_OWNER);

beforeEach(() => {
  Object.assign(auth, { role: "Owner", user: { id: TOKEN_OWNER.userId } });
  signInAs(TOKEN_OWNER);
});
afterEach(() => {
  resetAccessTokensForTests();
  clearSignIn();
});

describe("Whoever has no access token", () => {
  it("reads beside the example call why, how to get one, and what that does", () => {
    open();
    const card = screen.getByTestId("deployment-call-example");
    expect(card).toContainElement(help());
    expect(help()).toHaveTextContent(
      "nobody can look it up later. A deploy from the command line may not have shown it.",
    );
    expect(help()).toHaveTextContent(
      "Make a new one here: greeter restarts with it and answers no calls for a short time, and programs that use the old one need the new one.",
    );
    // They open nothing at an address that only its own machine has.
    expect(help()).not.toHaveTextContent(/access key/i);
    expect(newToken()).toBeEnabled();
  });

  it("is told of access keys where they work", () => {
    open({ url: "https://greeter.example.com", urlReach: "network" });
    expect(help()).toHaveTextContent(
      "An access key works too: make one under Settings & Scaling.",
    );
  });

  it("makes one right there, and sees it until it is put away", async () => {
    const api = fakeApi({
      rotateToken: vi.fn(async () => agent({ accessToken: "the-new-one" })),
    });
    open({}, api);
    await userEvent.click(newToken());
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("greeter restarts with the new token");
    expect(api.rotateToken).not.toHaveBeenCalled();
    const confirm = within(dialog).getByTestId("confirm-token");
    await waitFor(() => expect(confirm).toBeEnabled());
    await userEvent.click(confirm);
    // The tab holds one now, so the help goes; the window with it must not.
    expect(await screen.findByTestId("access-token-notice")).toBeVisible();
    expect(api.rotateToken).toHaveBeenCalledTimes(1);
    expect(help()).toBeNull();
    await userEvent.click(screen.getByTestId("token-done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(help()).toBeNull();
  });

  it("cannot make one while the agent changes, and reads why", () => {
    open({ status: "building" });
    expect(newToken()).toBeDisabled();
    expect(help()).toHaveTextContent("Wait for the current change to finish.");
  });

  it("is sent to an owner or admin when they may not make one", () => {
    auth.role = "Member";
    open();
    expect(help()).toHaveTextContent(
      "Ask an owner or admin of the organization for it, or for a new one.",
    );
    expect(help()).not.toHaveTextContent("Make a new one here");
    expect(screen.queryByTestId("access-token-help-new")).toBeNull();
  });
});

describe("Whoever holds the token in this tab", () => {
  it("is not offered another one, also after it was put away", () => {
    hold();
    const { unmount } = open();
    expect(help()).toBeNull();
    unmount();
    act(() => hideAccessToken(ID));
    open();
    expect(help()).toBeNull();
  });

  it("is, once it is gone", () => {
    hold();
    forgetAccessToken(ID);
    open();
    expect(help()).toBeInTheDocument();
  });
});
