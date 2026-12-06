import React, { useContext } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { AuthProvider } from "../auth-provider";
import { AuthContext } from "../auth-context";
import { usePromptStore } from "src/sections/workbench-v2/store/usePromptStore";
import { useTraceDrawerStore } from "src/sections/projects/TracesDrawer/useTraceDrawerStore";
import {
  batchSubmissionScope,
  forgetBatchSubmissionsInMemory,
  loadBatchSubmission,
  saveBatchSubmission,
} from "src/sections/gateway/settings/hooks/batchSubmissionStore";

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post, get, defaults: { headers: { common: {} } } },
  endpoints: {
    auth: {
      me: "/accounts/user-info/",
      logout: "/accounts/logout/",
      register: "/accounts/register/",
    },
  },
}));

function renderProvider() {
  const queryClient = new QueryClient();
  let auth;
  const Capture = () => {
    auth = useContext(AuthContext);
    return null;
  };
  render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <Capture />
      </AuthProvider>
    </QueryClientProvider>,
  );
  return { queryClient, getAuth: () => auth };
}

function seedPreviousUser(queryClient) {
  queryClient.setQueryData(
    ["projects"],
    [{ id: "p-a", name: "user A project" }],
  );
  usePromptStore.setState({ searchQuery: "user A search" });
  useTraceDrawerStore.setState({ __previousUserSentinel: "user A trace" });
}

function expectPreviousUserGone(queryClient) {
  expect(queryClient.getQueryData(["projects"])).toBeUndefined();
  expect(usePromptStore.getState().searchQuery).toBe("");
  expect(useTraceDrawerStore.getState().__previousUserSentinel).toBeUndefined();
}

describe("AuthProvider logout", () => {
  beforeEach(() => {
    post.mockReset();
    get.mockReset();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("clears the previous user's cached queries and stores", async () => {
    post.mockResolvedValue({ status: 200, data: {} });
    const { queryClient, getAuth } = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));
    seedPreviousUser(queryClient);

    await act(() => getAuth().logout());

    expect(post).toHaveBeenCalledWith(
      "/accounts/logout/",
      {},
      expect.anything(),
    );
    expectPreviousUserGone(queryClient);
  });

  it("sends the session's refresh token so the server can retire it", async () => {
    post.mockResolvedValue({ status: 200, data: {} });
    const { getAuth } = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));
    localStorage.setItem("refreshToken", "session-refresh-token");

    await act(() => getAuth().logout());

    expect(post).toHaveBeenCalledWith(
      "/accounts/logout/",
      { refresh: "session-refresh-token" },
      expect.anything(),
    );
    expect(localStorage.getItem("refreshToken")).toBeNull();
  });

  // The gateway Batch Jobs dialog keeps a pending submission (its requests,
  // prompts included) in the tab's sessionStorage and in memory; neither may
  // outlast the sign-out, whether or not the logout request succeeds.
  it.each([
    ["succeeds", () => post.mockResolvedValue({ status: 200, data: {} })],
    [
      "fails",
      () => post.mockRejectedValue(new Error("401 Unauthorized")),
    ],
  ])(
    "removes the tab's pending batch submissions when the logout request %s",
    async (_outcome, answer) => {
      answer();
      forgetBatchSubmissionsInMemory();
      const scope = batchSubmissionScope("org-a", "user-a", "default");
      saveBatchSubmission(scope, {
        key: "user-a-key",
        createdAt: Date.now(),
        hadUnknownOutcome: true,
        requests: [{ model: "m", messages: [{ role: "user", content: "a" }] }],
        maxConcurrency: 5,
      });
      const storedNames = () =>
        Array.from({ length: sessionStorage.length }, (_, i) =>
          sessionStorage.key(i),
        ).filter((name) => name.startsWith("agentcc-batch-submission:"));
      expect(storedNames()).toHaveLength(1);
      const { getAuth } = renderProvider();
      await waitFor(() => expect(getAuth().loading).toBe(false));

      await act(async () => {
        await getAuth()
          .logout()
          .catch(() => {});
      });

      // Gone from sessionStorage; with it gone, a load falls back to the
      // in-memory copy, which is gone too.
      expect(storedNames()).toEqual([]);
      expect(loadBatchSubmission(scope)).toBeNull();
    },
  );

  // The session check when the page loads ends the session when the user is
  // gone or the token is refused; the pending submissions go with it. A
  // network or server error keeps the session, and them.
  const seedPendingSubmission = () => {
    forgetBatchSubmissionsInMemory();
    const scope = batchSubmissionScope("org-a", "user-a", "default");
    saveBatchSubmission(scope, {
      key: "user-a-key",
      createdAt: Date.now(),
      hadUnknownOutcome: true,
      requests: [{ model: "m", messages: [{ role: "user", content: "a" }] }],
      maxConcurrency: 5,
    });
    return scope;
  };

  it.each([
    ["the user is not found", { code: "user_not_found" }],
    ["the token is refused with 401", { statusCode: 401 }],
    [
      "the user-info route answers 403",
      { statusCode: 403, config: { url: "/accounts/user-info/" } },
    ],
  ])(
    "removes the tab's pending batch submissions when the session check at load ends the session because %s",
    async (_reason, error) => {
      localStorage.setItem("accessToken", "user-a-token");
      get.mockRejectedValue(error);
      const scope = seedPendingSubmission();

      const { getAuth } = renderProvider();
      await waitFor(() => expect(getAuth().loading).toBe(false));

      expect(localStorage.getItem("accessToken")).toBeNull();
      expect(
        sessionStorage.getItem(`agentcc-batch-submission:v2:${scope}`),
      ).toBeNull();
      expect(loadBatchSubmission(scope)).toBeNull();
    },
  );

  it.each([
    ["a network error", { transportCode: "ERR_NETWORK" }],
    ["a server error", { statusCode: 500 }],
  ])(
    "keeps them when the session check at load fails with %s",
    async (_reason, error) => {
      localStorage.setItem("accessToken", "user-a-token");
      get.mockRejectedValue(error);
      const scope = seedPendingSubmission();

      const { getAuth } = renderProvider();
      await waitFor(() => expect(getAuth().loading).toBe(false));

      expect(localStorage.getItem("accessToken")).toBe("user-a-token");
      expect(loadBatchSubmission(scope)).toMatchObject({ key: "user-a-key" });
    },
  );

  it("clears them even when the logout request fails", async () => {
    // An expired access token or a network error makes the server-side logout
    // fail; the tab still signs out and the next account can sign in on it.
    post.mockRejectedValue(new Error("401 Unauthorized"));
    const { queryClient, getAuth } = renderProvider();
    await waitFor(() => expect(getAuth().loading).toBe(false));
    seedPreviousUser(queryClient);

    await act(async () => {
      await getAuth()
        .logout()
        .catch(() => {});
    });

    expect(getAuth().authenticated).toBe(false);
    expectPreviousUserGone(queryClient);
  });
});
