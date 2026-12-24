// An access token belongs to the person who made it: it is gone from the tab
// as soon as they are signed out or somebody else signs in, reload or not.
import React from "react";
import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AUTH_ACCOUNT_ID_KEY } from "src/auth/context/jwt/auth-provider";
import { setSession } from "src/auth/context/jwt/utils";
import { SAML_AUTH_GENERATION_KEY } from "src/auth/saml-bootstrap";

import DeploymentDetailPage from "../DeploymentDetailPage";
import OpenInStudio from "../components/OpenInStudio";
import {
  SIGNED_IN_KEYS,
  accessTokenEntry,
  forgetAccessTokensOfOthers,
  heldAccessToken,
  keepAccessToken,
  markAccessTokenSaved,
  resetAccessTokensForTests,
} from "../lib/accessTokens";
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

const COLLEAGUE = { userId: "user-2", organizationId: "org-1" };
const STRANGER = { userId: "user-3", organizationId: "org-2" };
const keep = () =>
  keepAccessToken({ id: ID, accessToken: "their-token" }, TOKEN_OWNER);

/** What the browser asks before it leaves the page; true when it asks. */
const asks = () => {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};

/** A change another tab made to the storage both share. */
const elsewhere = (key, newValue) => {
  if (newValue === null) localStorage.removeItem(key);
  else localStorage.setItem(key, newValue);
  window.dispatchEvent(new StorageEvent("storage", { key, newValue }));
};

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  Object.assign(auth, { role: "Owner", user: { id: TOKEN_OWNER.userId } });
  signInAs(TOKEN_OWNER);
});

afterEach(() => {
  resetAccessTokensForTests();
  clearSignIn();
  localStorage.removeItem(SIGNED_IN_KEYS.generation);
  vi.restoreAllMocks();
});

describe("Whose access token this tab holds", () => {
  it("gives it only to the person who made it, in their organization", () => {
    keep();
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("their-token");
    for (const other of [
      COLLEAGUE,
      STRANGER,
      { ...TOKEN_OWNER, organizationId: "org-2" },
      { ...TOKEN_OWNER, organizationId: null },
      { userId: null, organizationId: "org-1" },
      undefined,
    ]) {
      expect(heldAccessToken(ID, other)).toBeNull();
      expect(accessTokenEntry(ID, other)).toBeNull();
    }
  });

  it("holds none for an unknown person or one who is signed out", () => {
    const reply = { id: ID, accessToken: "their-token" };
    keepAccessToken(reply, undefined);
    keepAccessToken(reply, { userId: "user-1", organizationId: null });
    clearSignIn();
    keepAccessToken(reply, TOKEN_OWNER);
    signInAs(COLLEAGUE);
    keepAccessToken(reply, TOKEN_OWNER);
    signInAs(TOKEN_OWNER);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it.each([
    ["signs out", () => elsewhere(SIGNED_IN_KEYS.session, null)],
    [
      "signs in as somebody else",
      () => elsewhere(SIGNED_IN_KEYS.account, "user-2"),
    ],
    ["signs in with a company", () => elsewhere("fai_auth_generation", "g-2")],
    [
      "clears the storage",
      () => {
        localStorage.clear();
        window.dispatchEvent(new StorageEvent("storage", { key: null }));
      },
    ],
  ])("drops it when another tab %s", (_, change) => {
    // What sends this tab to the sign-in page listens from the start.
    let askedOnTheWay = null;
    const leave = () => {
      askedOnTheWay = asks();
    };
    window.addEventListener("storage", leave);
    keep();
    expect(asks()).toBe(true);
    change();
    window.removeEventListener("storage", leave);
    expect(askedOnTheWay).toBe(false);
    signInAs(TOKEN_OWNER);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("drops a copied one too, which the browser no longer asks about", () => {
    keep();
    markAccessTokenSaved(ID);
    expect(asks()).toBe(false);
    elsewhere(SIGNED_IN_KEYS.session, null);
    signInAs(TOKEN_OWNER);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("does not ask when the session of this tab ended, and drops it", () => {
    keep();
    setSession(null);
    expect(asks()).toBe(false);
    signInAs(TOKEN_OWNER);
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
  });

  it("keeps it, and asks, when another tab only renews the session", () => {
    keep();
    elsewhere(SIGNED_IN_KEYS.session, "session-of-user-1-renewed");
    elsewhere("theme", "dark");
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe("their-token");
    expect(asks()).toBe(true);
  });

  it("reads the keys the sign-in code writes", () => {
    setSession("a-session");
    expect(localStorage.getItem(SIGNED_IN_KEYS.session)).toBe("a-session");
    expect(SIGNED_IN_KEYS.account).toBe(AUTH_ACCOUNT_ID_KEY);
    expect(SIGNED_IN_KEYS.generation).toBe(SAML_AUTH_GENERATION_KEY);
  });

  it.each([
    ["a colleague", COLLEAGUE],
    ["somebody of another company", STRANGER],
  ])("shows nothing to %s who opens the deployment next", async (_, next) => {
    const detail = detailView();
    const api = fakeApi({ get: vi.fn(async () => detail) });
    const page = (
      <>
        <DeploymentDetailPage />
        <OpenInStudio deployment={detail} />
      </>
    );
    const route = `/dashboard/deployments/${ID}`;
    keep();
    const first = renderDeployments(page, { api, route });
    expect(await screen.findByTestId("access-token-notice")).toBeVisible();
    first.unmount();

    // No reload in between, and nothing told this page about the change.
    Object.assign(auth, { role: "Member", user: { id: next.userId } });
    sessionStorage.setItem("organizationId", next.organizationId);
    const second = renderDeployments(page, { api, route });
    await screen.findByTestId("deployment-redeploy-btn");
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
    expect(document.body).not.toHaveTextContent("their-token");
    await waitFor(() => expect(accessTokenEntry(ID, TOKEN_OWNER)).toBeNull());
    second.unmount();
  });

  it("goes from the open page the moment the person changes", async () => {
    keep();
    const api = fakeApi({ get: vi.fn(async () => detailView()) });
    const route = `/dashboard/deployments/${ID}`;
    renderDeployments(<DeploymentDetailPage />, { api, route });
    expect(await screen.findByTestId("access-token-notice")).toBeVisible();
    act(() => forgetAccessTokensOfOthers("user-2"));
    expect(screen.queryByTestId("access-token-notice")).toBeNull();
  });
});
