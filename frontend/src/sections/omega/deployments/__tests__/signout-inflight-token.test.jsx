// OME-1847: a deployment reply that left before sign-out and arrives after it
// must not hold its access token for the next session. Driven through the
// real hooks (useDeployment, useDeploymentMutation) and the real logout reset.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { resetAllUserStores } from "src/utils/auth/clearStores";

import { DeploymentsApiProvider } from "../api/DeploymentsApiContext";
import { useDeployment, useDeploymentMutation } from "../api/queries";
import {
  accessTokenSession,
  forgetAllAccessTokens,
  heldAccessToken,
  keepAccessToken,
  resetAccessTokensForTests,
} from "../lib/accessTokens";
import { TOKEN_OWNER, clearSignIn, signInAs } from "./helpers";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "user-1" }, authenticated: true }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1847" }),
}));

const ID = "dep-1847-inflight";
const TOKEN = "test-deploy-token-after-signout";

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function wrapperFor(api) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>
        <DeploymentsApiProvider api={api}>{children}</DeploymentsApiProvider>
      </QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, Wrapper };
}

beforeEach(() => signInAs());
afterEach(() => {
  resetAccessTokensForTests();
  clearSignIn();
});

describe("deployment access tokens and sign-out (OME-1847)", () => {
  it("a detail read in flight at sign-out keeps no token", async () => {
    const reply = deferred();
    const api = { get: vi.fn(() => reply.promise) };
    const { Wrapper } = wrapperFor(api);
    const { result } = renderHook(() => useDeployment(ID), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(1));

    // Sign out while the read is still on the wire.
    resetAllUserStores();
    await act(async () => {
      reply.resolve({ id: ID, schemaVersion: 1, accessToken: TOKEN });
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    expect(result.current.data).not.toHaveProperty("accessToken");
    expect(result.current.data.id).toBe(ID);
  });

  it("a deploy or rotation in flight at sign-out keeps no token", async () => {
    const reply = deferred();
    const run = vi.fn(() => reply.promise);
    const { client, Wrapper } = wrapperFor({});
    const { result } = renderHook(() => useDeploymentMutation(run), {
      wrapper: Wrapper,
    });

    let pending;
    act(() => {
      pending = result.current.mutateAsync({ id: ID });
    });
    await waitFor(() => expect(run).toHaveBeenCalledTimes(1));

    resetAllUserStores();
    await act(async () => {
      reply.resolve({ id: ID, schemaVersion: 1, accessToken: TOKEN });
      await pending;
    });

    expect(heldAccessToken(ID, TOKEN_OWNER)).toBeNull();
    const data = await pending;
    expect(data).not.toHaveProperty("accessToken");
    // What onSuccess wrote to the query cache carries no token either.
    const cached = client.getQueryData([
      "omega-deployments",
      "ws-1847",
      "deployment",
      ID,
    ]);
    expect(cached).not.toHaveProperty("accessToken");
  });

  it("a reply in the same session still holds its token", async () => {
    const reply = deferred();
    const run = vi.fn(() => reply.promise);
    const { Wrapper } = wrapperFor({});
    const { result } = renderHook(() => useDeploymentMutation(run), {
      wrapper: Wrapper,
    });

    let pending;
    act(() => {
      pending = result.current.mutateAsync({ id: ID });
    });
    await act(async () => {
      reply.resolve({ id: ID, schemaVersion: 1, accessToken: TOKEN });
      await pending;
    });

    expect(heldAccessToken(ID, TOKEN_OWNER)).toBe(TOKEN);
  });

  it("sign-out with nothing held still ends the session", () => {
    // The in-flight case is the empty-map case: nothing is held yet when the
    // request starts, so the reset must not skip the session change.
    const session = accessTokenSession();
    forgetAllAccessTokens();
    const detail = keepAccessToken(
      { id: "dep-empty", accessToken: "test-late-token" },
      TOKEN_OWNER,
      session,
    );
    expect(detail).toEqual({ id: "dep-empty" });
    expect(heldAccessToken("dep-empty", TOKEN_OWNER)).toBeNull();
  });
});
