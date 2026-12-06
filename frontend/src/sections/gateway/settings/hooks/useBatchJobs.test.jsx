import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { handleError } from "src/utils/queryErrorHandler";
import { useSubmitBatch } from "./useBatchJobs";
import { BATCH_OUTCOME_UNKNOWN_MESSAGE } from "./batchSubmitOutcome";
import {
  batchSubmissionScope,
  clearAllBatchSubmissions,
  forgetBatchSubmissionsInMemory,
  loadBatchSubmission,
  saveBatchSubmission,
} from "./batchSubmissionStore";

const ORG = "org-1";
const USER = "user-1";

const { post, enqueueSnackbar, owner } = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  // The organization and the signed-in user the page has; a test switches
  // them as an organization switch or a sign-in as another account does.
  owner: { organizationId: "org-1", userId: "user-1" },
}));
vi.mock("notistack", () => ({ enqueueSnackbar }));
// The two sources the hook reads its owner from, answering as the app's
// providers do.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: owner.organizationId }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => {
  const auth = () =>
    owner.userId
      ? { authenticated: true, user: { id: owner.userId } }
      : { authenticated: false, user: null };
  return { useAuthContext: auth, useSafeAuthContext: auth };
});
vi.mock("src/utils/axios", () => ({
  default: { post },
  endpoints: {
    gateway: {
      batch: {
        submit: (id) => `/agentcc/gateways/${id}/submit-batch/`,
        get: (id) => `/agentcc/gateways/${id}/get-batch/`,
        cancel: (id) => `/agentcc/gateways/${id}/cancel-batch/`,
      },
    },
  },
}));

const VARIABLES = {
  gatewayId: "gateway-1",
  requests: [{ model: "m" }],
  maxConcurrency: 2,
};
const ACCEPTED = {
  data: {
    status: true,
    result: { batch_id: "batch-1", status: "processing", total: 1 },
  },
};
const OUTCOME_UNKNOWN = {
  data: {
    status: true,
    result: {
      status: "outcome_unknown",
      idempotency_key: "server-echo",
      batch_id: "batch-2",
    },
  },
};

// Rendered for VARIABLES' gateway unless told otherwise; `rerender({
// gatewayId })` moves the hook to another gateway, as the page does.
function renderSubmit(gatewayId = VARIABLES.gatewayId) {
  // Same app-wide mutation error handler as src/app.jsx: it toasts any failed
  // mutation that carries a `result` unless the mutation sets
  // meta.errorHandled, so a raw error toast for an unknown outcome shows here.
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook((props) => useSubmitBatch(props.gatewayId), {
    wrapper,
    initialProps: { gatewayId },
  });
}

// The store's scope for a gateway, by default under the test's organization
// and user.
const scopeOf = (gatewayId, organizationId = ORG, userId = USER) =>
  batchSubmissionScope(organizationId, userId, gatewayId);

const storedSubmission = (gatewayId = "gateway-1", organizationId, userId) =>
  loadBatchSubmission(scopeOf(gatewayId, organizationId, userId));

// The names of the sessionStorage entries the store wrote.
const storedEntryNames = () =>
  Array.from({ length: sessionStorage.length }, (_, i) =>
    sessionStorage.key(i),
  ).filter((name) => name.startsWith("agentcc-batch-submission:"));

// Submit once, as the dialog does; a failed submission is not rethrown here.
async function submit(result, variables = VARIABLES) {
  await act(async () => {
    await result.current.mutateAsync(variables).catch(() => {});
  });
}

const sentKeys = () =>
  post.mock.calls.map(([, , config]) => config.headers["Idempotency-Key"]);

const sentUrls = () => post.mock.calls.map(([url]) => url);

// Stubs the object the submission store reads, globalThis.sessionStorage, with
// one that refuses every access, as blocked or full storage does. Restored by
// vi.unstubAllGlobals(). It reports one entry, so a walk over its entries
// (clearAllBatchSubmissions) does call key() and is refused too.
function refuseSessionStorage() {
  const refuse = () => {
    throw new Error("storage denied");
  };
  const denied = {
    getItem: vi.fn(refuse),
    setItem: vi.fn(refuse),
    removeItem: vi.fn(refuse),
    clear: vi.fn(refuse),
    key: vi.fn(refuse),
    length: 1,
  };
  vi.stubGlobal("sessionStorage", denied);
  return denied;
}

// The store did try to read and to write the stubbed storage, and every one
// of its calls was refused.
function expectStorageRefused(denied) {
  ["getItem", "setItem"].forEach((method) => {
    expect(denied[method]).toHaveBeenCalled();
    expect(
      denied[method].mock.results.every(({ type }) => type === "throw"),
    ).toBe(true);
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  owner.organizationId = ORG;
  owner.userId = USER;
  // Each test starts without a stored submission: none in sessionStorage and
  // none in the store's in-memory copy, which outlives sessionStorage.clear().
  sessionStorage.clear();
  forgetBatchSubmissionsInMemory();
});

describe("useSubmitBatch", () => {
  it("keeps the key after a 202 outcome_unknown and resends it on the retry", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);

    expect(post).toHaveBeenCalledWith(
      "/agentcc/gateways/gateway-1/submit-batch/",
      { requests: [{ model: "m" }], max_concurrency: 2 },
      { headers: { "Idempotency-Key": expect.any(String) } },
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      BATCH_OUTCOME_UNKNOWN_MESSAGE,
      { variant: "info" },
    );

    await submit(result);

    const [first, retry] = sentKeys();
    expect(first).toBeTruthy();
    expect(retry).toBe(first);
    expect(enqueueSnackbar).toHaveBeenLastCalledWith("Batch job submitted", {
      variant: "success",
    });
  });

  // The status cases carry a `result`, as the API client's errors do, so the
  // app-wide handler would add a raw error toast for them if the hook did not
  // set meta.errorHandled.
  it.each([
    ["no answer", { transportCode: "ECONNABORTED", message: "timeout" }],
    ["a network error", { transportCode: "ERR_NETWORK" }],
    ["a 408", { statusCode: 408, result: "Request timeout" }],
    ["a proxy 502", { statusCode: 502, result: "Bad gateway" }],
    ["a proxy 503", { statusCode: 503, result: "Service unavailable" }],
    ["a proxy 504", { statusCode: 504, result: "Gateway timeout" }],
  ])("keeps the key after %s and resends it on the retry", async (_, error) => {
    post.mockRejectedValueOnce(error).mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      BATCH_OUTCOME_UNKNOWN_MESSAGE,
      { variant: "info" },
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ variant: "error" }),
    );
    expect(result.current.hasUnknownOutcome()).toBe(true);

    await submit(result);

    const [first, retry] = sentKeys();
    expect(first).toBeTruthy();
    expect(retry).toBe(first);
  });

  it("keeps the key when a retry after an unknown outcome gets a definite error", async () => {
    post
      .mockRejectedValueOnce({ statusCode: 503, result: "Service unavailable" })
      .mockRejectedValueOnce({ statusCode: 422, result: "Key used" })
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);
    await submit(result);

    // The definite error is reported, once, by the hook itself.
    expect(enqueueSnackbar).toHaveBeenCalledTimes(2);
    expect(enqueueSnackbar).toHaveBeenLastCalledWith(expect.any(String), {
      variant: "error",
    });
    expect(result.current.hasUnknownOutcome()).toBe(true);

    await submit(result);

    const [first, second, third] = sentKeys();
    expect(first).toBeTruthy();
    expect(second).toBe(first);
    expect(third).toBe(first);
    expect(result.current.hasUnknownOutcome()).toBe(false);

    // The success ended the submission: the next one gets a new key.
    await submit(result);
    expect(sentKeys()[3]).not.toBe(first);
  });

  it("clears the key after a success, so the next submission gets a new one", async () => {
    post.mockResolvedValue(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);
    await submit(result);

    const [first, second] = sentKeys();
    expect(first).toBeTruthy();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Batch job submitted", {
      variant: "success",
    });
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      BATCH_OUTCOME_UNKNOWN_MESSAGE,
      expect.anything(),
    );
  });

  it("clears the key after a definite error", async () => {
    post
      .mockRejectedValueOnce({ statusCode: 400, result: "Gateway error" })
      .mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
      variant: "error",
    });
    expect(result.current.hasUnknownOutcome()).toBe(false);

    await submit(result);

    const [first, second] = sentKeys();
    expect(second).not.toBe(first);
  });

  it("starts a new key after an explicit reset", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit();

    await submit(result);
    expect(result.current.hasUnknownOutcome()).toBe(true);
    act(() => result.current.resetIdempotencyKey());
    expect(result.current.hasUnknownOutcome()).toBe(false);
    await submit(result);

    const [first, second] = sentKeys();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
  });
});

describe("useSubmitBatch across a remount", () => {
  it("keeps the key after an unknown outcome and a remount", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const first = renderSubmit("gateway-1");
    await submit(first.result);
    first.unmount();
    // As after a reload: only sessionStorage holds the submission.
    forgetBatchSubmissionsInMemory();

    const second = renderSubmit("gateway-1");
    expect(second.result.current.hasUnknownOutcome()).toBe(true);
    expect(second.result.current.pendingSubmission()).toMatchObject({
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    await submit(second.result);

    const [sent, retry] = sentKeys();
    expect(sent).toBeTruthy();
    expect(retry).toBe(sent);
    // The success ended the submission.
    expect(storedSubmission()).toBeNull();
  });

  it("resumes a submission stored while its request was in flight as an unknown outcome", async () => {
    // A reload while the request is in flight leaves the record as it was
    // written at send time.
    saveBatchSubmission(scopeOf("gateway-1"), {
      key: "stored-key",
      createdAt: Date.now(),
      hadUnknownOutcome: false,
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    post
      .mockRejectedValueOnce({ statusCode: 422, result: "Key used" })
      .mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit("gateway-1");
    expect(result.current.hasUnknownOutcome()).toBe(true);

    // A definite error does not end it: the first attempt may have run.
    await submit(result);
    expect(storedSubmission()).toMatchObject({
      key: "stored-key",
      hadUnknownOutcome: true,
    });
    await submit(result);

    expect(sentKeys()).toEqual(["stored-key", "stored-key"]);
    expect(storedSubmission()).toBeNull();
  });

  it("does not bring back a discarded submission when its answer comes late", async () => {
    let answer;
    post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const { result } = renderSubmit("gateway-1");
    let inFlight;
    act(() => {
      inFlight = result.current.mutateAsync(VARIABLES).catch(() => {});
    });
    expect(storedSubmission()).not.toBeNull();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    act(() => result.current.resetIdempotencyKey());
    expect(storedSubmission()).toBeNull();
    await act(async () => {
      answer(OUTCOME_UNKNOWN);
      await inFlight;
    });

    expect(storedSubmission()).toBeNull();
    expect(result.current.hasUnknownOutcome()).toBe(false);
  });

  it("keeps the key in memory when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      post
        .mockRejectedValueOnce({ statusCode: 503, result: "Unavailable" })
        .mockResolvedValueOnce(ACCEPTED);
      const { result } = renderSubmit("gateway-1");

      await submit(result);
      expect(result.current.hasUnknownOutcome()).toBe(true);
      await submit(result);

      const [sent, retry] = sentKeys();
      expect(sent).toBeTruthy();
      expect(retry).toBe(sent);
      expect(result.current.hasUnknownOutcome()).toBe(false);
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
    // Nothing reached the real storage.
    expect(sessionStorage.length).toBe(0);
  });

  it("restores the submission after a gateway switch when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      post
        .mockResolvedValueOnce(OUTCOME_UNKNOWN)
        .mockResolvedValueOnce(ACCEPTED);
      // The page remounts the tab for each gateway (key={gatewayId}).
      const onA = renderSubmit("gateway-1");
      await submit(onA.result);
      expect(onA.result.current.hasUnknownOutcome()).toBe(true);
      const keyOne = sentKeys()[0];
      onA.unmount();

      const onB = renderSubmit("gateway-2");
      expect(onB.result.current.hasUnknownOutcome()).toBe(false);
      expect(onB.result.current.pendingSubmission()).toBeNull();
      onB.unmount();

      const backOnA = renderSubmit("gateway-1");
      expect(backOnA.result.current.hasUnknownOutcome()).toBe(true);
      expect(backOnA.result.current.pendingSubmission()).toMatchObject({
        requests: VARIABLES.requests,
        maxConcurrency: VARIABLES.maxConcurrency,
        hadUnknownOutcome: true,
      });
      await submit(backOnA.result);

      expect(keyOne).toBeTruthy();
      expect(sentKeys()).toEqual([keyOne, keyOne]);
      expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-1/submit-batch/");
      // The success ended the submission.
      expect(backOnA.result.current.hasUnknownOutcome()).toBe(false);
      expect(storedSubmission("gateway-1")).toBeNull();
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
    expect(sessionStorage.length).toBe(0);
  });
});

describe("useSubmitBatch across a gateway change", () => {
  it("loads each gateway's own submission and never sends one gateway's key to another", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED);
    const { result, rerender } = renderSubmit("gateway-1");
    await submit(result);
    const keyOne = storedSubmission("gateway-1").key;

    // Another gateway: none of gateway-1's submission is carried over.
    rerender({ gatewayId: "gateway-2" });
    expect(result.current.hasUnknownOutcome()).toBe(false);
    expect(result.current.pendingSubmission()).toBeNull();
    await submit(result, { ...VARIABLES, gatewayId: "gateway-2" });
    const keyTwo = sentKeys()[1];
    expect(keyTwo).toBeTruthy();
    expect(keyTwo).not.toBe(keyOne);
    expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-2/submit-batch/");
    // gateway-1's record is left as it was, under its own key.
    expect(storedSubmission("gateway-1")).toMatchObject({
      key: keyOne,
      hadUnknownOutcome: true,
    });

    // Discarding gateway-2's submission clears only gateway-2's record.
    act(() => result.current.resetIdempotencyKey());
    expect(storedSubmission("gateway-2")).toBeNull();
    expect(storedSubmission("gateway-1")).toMatchObject({ key: keyOne });

    // Back on gateway-1, its submission is resumed and retried with its key.
    rerender({ gatewayId: "gateway-1" });
    expect(result.current.hasUnknownOutcome()).toBe(true);
    expect(result.current.pendingSubmission()).toMatchObject({
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    await submit(result);
    expect(sentKeys()[2]).toBe(keyOne);
    expect(sentUrls()[2]).toBe("/agentcc/gateways/gateway-1/submit-batch/");
    expect(storedSubmission("gateway-1")).toBeNull();
  });

  it("loads the stored submission once the gateway becomes known", async () => {
    saveBatchSubmission(scopeOf("gateway-1"), {
      key: "stored-key",
      createdAt: Date.now(),
      hadUnknownOutcome: true,
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    post.mockResolvedValueOnce(ACCEPTED);
    // Not known yet (the page's gateway context is still loading).
    const { result, rerender } = renderSubmit(null);
    expect(result.current.hasUnknownOutcome()).toBe(false);

    rerender({ gatewayId: "gateway-1" });
    expect(result.current.hasUnknownOutcome()).toBe(true);
    await submit(result);

    expect(sentKeys()).toEqual(["stored-key"]);
  });

  it("on reset clears only the stored submission with its own gateway and key", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const { result } = renderSubmit("gateway-1");
    await submit(result);
    // The gateway's record now holds another submission's key (written by
    // another mount of the dialog in this tab).
    saveBatchSubmission(scopeOf("gateway-1"), {
      key: "other-key",
      createdAt: Date.now(),
      hadUnknownOutcome: true,
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });

    act(() => result.current.resetIdempotencyKey());

    expect(result.current.hasUnknownOutcome()).toBe(false);
    expect(storedSubmission("gateway-1")).toMatchObject({ key: "other-key" });
  });

  it("does not resend a key made for another gateway", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit("gateway-1");
    await submit(result);
    const keyOne = sentKeys()[0];

    // A submit naming another gateway, without a gateway change: a new
    // submission with its own key; gateway-1's key and record are untouched.
    await submit(result, { ...VARIABLES, gatewayId: "gateway-2" });

    expect(sentKeys()[1]).toBeTruthy();
    expect(sentKeys()[1]).not.toBe(keyOne);
    expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-2/submit-batch/");
    expect(storedSubmission("gateway-1")).toMatchObject({
      key: keyOne,
      hadUnknownOutcome: true,
    });
    // gateway-2's success ended only gateway-2's submission.
    expect(storedSubmission("gateway-2")).toBeNull();
    // The hook's own submission is still gateway-1's, and its retry resends
    // gateway-1's key.
    expect(result.current.hasUnknownOutcome()).toBe(true);
    expect(result.current.pendingSubmission()).toMatchObject({
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    await submit(result);
    expect(sentKeys()[2]).toBe(keyOne);
    expect(sentUrls()[2]).toBe("/agentcc/gateways/gateway-1/submit-batch/");
  });

  it("resends another gateway's stored key and leaves its record as it was", async () => {
    const OTHER_REQUESTS = [{ model: "other" }];
    const stored = {
      key: "gateway-2-key",
      createdAt: Date.now() - 1000,
      hadUnknownOutcome: true,
      requests: OTHER_REQUESTS,
      maxConcurrency: 7,
    };
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const { result } = renderSubmit("gateway-1");
    await submit(result);
    const keyOne = sentKeys()[0];
    // gateway-2 has a submission of its own whose outcome is unknown.
    saveBatchSubmission(scopeOf("gateway-2"), stored);

    // A submit naming gateway-2 from gateway-1's hook, with other requests.
    await submit(result, {
      gatewayId: "gateway-2",
      requests: [{ model: "m-new" }],
      maxConcurrency: 3,
    });

    // gateway-2's own key is sent, never a new one, and its record keeps the
    // requests and concurrency of the attempt that may have been accepted.
    expect(sentKeys()[1]).toBe("gateway-2-key");
    expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-2/submit-batch/");
    expect(storedSubmission("gateway-2")).toEqual(stored);
    // gateway-1's submission is still the hook's own, untouched.
    expect(storedSubmission("gateway-1")).toMatchObject({
      key: keyOne,
      hadUnknownOutcome: true,
      requests: VARIABLES.requests,
    });
    expect(result.current.hasUnknownOutcome()).toBe(true);
    expect(result.current.pendingSubmission()).toMatchObject({
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
  });

  it("resends another gateway's stored in-flight key from memory when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      saveBatchSubmission(scopeOf("gateway-2"), {
        key: "gateway-2-key",
        createdAt: Date.now(),
        hadUnknownOutcome: false,
        requests: VARIABLES.requests,
        maxConcurrency: VARIABLES.maxConcurrency,
      });
      post.mockResolvedValueOnce(OUTCOME_UNKNOWN);
      const { result } = renderSubmit("gateway-1");
      expect(result.current.hasUnknownOutcome()).toBe(false);

      await submit(result, { ...VARIABLES, gatewayId: "gateway-2" });

      expect(sentKeys()).toEqual(["gateway-2-key"]);
      // A stored submission may have been accepted: it is resumed as unknown.
      expect(storedSubmission("gateway-2")).toMatchObject({
        key: "gateway-2-key",
        hadUnknownOutcome: true,
      });
      expect(result.current.hasUnknownOutcome()).toBe(false);
      expect(result.current.pendingSubmission()).toBeNull();
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

// The gateway id is the same in every organization (the control plane names
// its one gateway "default"), so a submission must be kept, and found, under
// its organization and user as well. These tests switch the owner without the
// sign-out or organization-switch clear, so they show the keying on its own.
describe("useSubmitBatch across an organization or account change", () => {
  it("does not resume or resend another organization's submission after an organization switch", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const onOrgOne = renderSubmit("gateway-1");
    await submit(onOrgOne.result);
    const keyOne = sentKeys()[0];
    onOrgOne.unmount();

    // Same tab, same gateway id, another organization. Both the
    // sessionStorage record and the in-memory copy of org-1 are still there.
    owner.organizationId = "org-2";
    const onOrgTwo = renderSubmit("gateway-1");
    expect(onOrgTwo.result.current.hasUnknownOutcome()).toBe(false);
    expect(onOrgTwo.result.current.pendingSubmission()).toBeNull();
    await submit(onOrgTwo.result);
    expect(sentKeys()[1]).toBeTruthy();
    expect(sentKeys()[1]).not.toBe(keyOne);
    // org-1's record is left as it was, and org-2's success removed its own.
    expect(storedSubmission("gateway-1", ORG)).toMatchObject({
      key: keyOne,
      hadUnknownOutcome: true,
    });
    expect(storedSubmission("gateway-1", "org-2")).toBeNull();
    onOrgTwo.unmount();

    // Back in org-1 with the same user: resumed and resent as before.
    owner.organizationId = ORG;
    const backOnOrgOne = renderSubmit("gateway-1");
    expect(backOnOrgOne.result.current.hasUnknownOutcome()).toBe(true);
    expect(backOnOrgOne.result.current.pendingSubmission()).toMatchObject({
      requests: VARIABLES.requests,
      maxConcurrency: VARIABLES.maxConcurrency,
    });
    await submit(backOnOrgOne.result);
    expect(sentKeys()[2]).toBe(keyOne);
    expect(storedSubmission("gateway-1", ORG)).toBeNull();
  });

  it("does not resume another account's submission after a sign-in as another user in the same tab", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const { result, rerender } = renderSubmit("gateway-1");
    await submit(result);
    const keyOne = sentKeys()[0];

    // The owner changes under the same mount: the hook loads the new scope.
    owner.userId = "user-2";
    rerender({ gatewayId: "gateway-1" });
    expect(result.current.hasUnknownOutcome()).toBe(false);
    expect(result.current.pendingSubmission()).toBeNull();
    await submit(result);
    expect(sentKeys()[1]).not.toBe(keyOne);
    expect(storedSubmission("gateway-1", ORG, USER)).toMatchObject({
      key: keyOne,
    });
  });

  it("does not resume another organization's submission from memory when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      post
        .mockResolvedValueOnce(OUTCOME_UNKNOWN)
        .mockResolvedValueOnce(ACCEPTED);
      const onOrgOne = renderSubmit("gateway-1");
      await submit(onOrgOne.result);
      const keyOne = sentKeys()[0];
      onOrgOne.unmount();

      owner.organizationId = "org-2";
      const onOrgTwo = renderSubmit("gateway-1");
      expect(onOrgTwo.result.current.hasUnknownOutcome()).toBe(false);
      expect(onOrgTwo.result.current.pendingSubmission()).toBeNull();
      await submit(onOrgTwo.result);
      expect(sentKeys()[1]).not.toBe(keyOne);
      expect(storedSubmission("gateway-1", ORG)).toMatchObject({
        key: keyOne,
      });
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("stores and resumes nothing while the organization or the user is not known", async () => {
    owner.userId = null;
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const first = renderSubmit("gateway-1");
    await submit(first.result);

    // Nothing was written, but the mount keeps the key for its retry.
    expect(storedEntryNames()).toEqual([]);
    expect(first.result.current.hasUnknownOutcome()).toBe(true);
    await submit(first.result);
    expect(sentKeys()[1]).toBe(sentKeys()[0]);
    first.unmount();

    owner.userId = USER;
    owner.organizationId = null;
    const second = renderSubmit("gateway-1");
    expect(second.result.current.hasUnknownOutcome()).toBe(false);
    await submit(second.result);
    expect(sentKeys()[2]).not.toBe(sentKeys()[0]);
    // An unknown outcome would keep a record, were the scope known: none is
    // written, while the mount keeps the key.
    expect(second.result.current.hasUnknownOutcome()).toBe(true);
    expect(storedEntryNames()).toEqual([]);
  });
});

// Sign-out and an organization switch call clearAllBatchSubmissions (their
// own tests cover those paths); this covers what it removes, and that a hook
// still mounted when it runs drops its submission too.
describe("clearAllBatchSubmissions", () => {
  const record = (key) => ({
    key,
    createdAt: Date.now(),
    hadUnknownOutcome: true,
    requests: VARIABLES.requests,
    maxConcurrency: VARIABLES.maxConcurrency,
  });

  it("removes every stored submission from sessionStorage and from memory", () => {
    saveBatchSubmission(scopeOf("gateway-1"), record("key-1"));
    saveBatchSubmission(scopeOf("gateway-1", "org-2", "user-2"), record("k2"));
    // Any other key in the store's family goes too.
    sessionStorage.setItem(
      "agentcc-batch-submission:v1:gateway-1",
      JSON.stringify(record("old-key")),
    );
    sessionStorage.setItem("unrelated", "kept");
    expect(storedEntryNames()).toHaveLength(3);

    clearAllBatchSubmissions();

    expect(storedEntryNames()).toEqual([]);
    expect(sessionStorage.getItem("unrelated")).toBe("kept");
    // sessionStorage is empty of them, so these loads would fall back to the
    // in-memory copy: it is gone too.
    expect(storedSubmission("gateway-1")).toBeNull();
    expect(storedSubmission("gateway-1", "org-2", "user-2")).toBeNull();
  });

  it("empties the in-memory copy when session storage throws", () => {
    const denied = refuseSessionStorage();
    try {
      saveBatchSubmission(scopeOf("gateway-1"), record("key-1"));
      // Kept in memory only.
      expect(storedSubmission("gateway-1")).toMatchObject({ key: "key-1" });

      expect(() => clearAllBatchSubmissions()).not.toThrow();

      // The walk over the storage's entries was tried and refused.
      expect(denied.key).toHaveBeenCalled();
      expect(
        denied.key.mock.results.every(({ type }) => type === "throw"),
      ).toBe(true);
      // The in-memory copy is emptied all the same.
      expect(storedSubmission("gateway-1")).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("is not undone by a late answer to a submission sent before it", async () => {
    let answer;
    post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    post.mockResolvedValueOnce(ACCEPTED);
    const { result } = renderSubmit("gateway-1");
    let inFlight;
    act(() => {
      inFlight = result.current.mutateAsync(VARIABLES).catch(() => {});
    });
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const oldKey = sentKeys()[0];
    expect(storedSubmission()).not.toBeNull();

    clearAllBatchSubmissions();
    await act(async () => {
      answer(OUTCOME_UNKNOWN);
      await inFlight;
    });

    expect(storedSubmission()).toBeNull();
    expect(storedEntryNames()).toEqual([]);
    // The still-mounted hook did not take the late answer as its own: it has
    // no unknown outcome, and its next submit is a new submission.
    expect(result.current.hasUnknownOutcome()).toBe(false);
    expect(result.current.pendingSubmission()).toBeNull();
    await submit(result);
    expect(sentKeys()[1]).toBeTruthy();
    expect(sentKeys()[1]).not.toBe(oldKey);
  });

  // An organization switch clears the store and moves the API client's
  // organization header, but the page keeps its organization, and so the
  // hook its scope, until the reload that follows (or for good, when the
  // switch fails after the clear). The hook is not rendered again in between.
  const storedKeys = () =>
    storedEntryNames().map(
      (name) => JSON.parse(sessionStorage.getItem(name)).key,
    );

  it("a mounted hook does not resend after clearAllBatchSubmissions with its scope unchanged", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const { result } = renderSubmit("gateway-1");
    await submit(result);
    const oldKey = sentKeys()[0];
    expect(oldKey).toBeTruthy();
    expect(storedKeys()).toEqual([oldKey]);

    clearAllBatchSubmissions();
    // A submit through the hook straight away, with the same requests (the
    // dialog itself sends nothing then; its own test covers that).
    await submit(result);

    expect(post).toHaveBeenCalledTimes(2);
    const retryKey = sentKeys()[1];
    expect(retryKey).toBeTruthy();
    expect(retryKey).not.toBe(oldKey);
    // The old record is not stored again, in sessionStorage or in memory:
    // only the new submission's is there.
    expect(storedKeys()).toEqual([retryKey]);
    sessionStorage.clear();
    expect(storedSubmission()).toMatchObject({ key: retryKey });
  });

  it("a mounted hook shows no pending submission after clearAllBatchSubmissions with its scope unchanged", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const { result } = renderSubmit("gateway-1");
    await submit(result);
    expect(result.current.hasUnknownOutcome()).toBe(true);
    expect(result.current.pendingSubmission()).not.toBeNull();

    clearAllBatchSubmissions();

    expect(result.current.pendingSubmission()).toBeNull();
    expect(result.current.hasUnknownOutcome()).toBe(false);
    expect(storedEntryNames()).toEqual([]);
    expect(storedSubmission()).toBeNull();
  });
});
